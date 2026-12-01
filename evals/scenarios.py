"""Exercise authority and version transitions through authenticated service calls."""

import asyncio
from datetime import datetime, timedelta

from .questions import Grade
from .script import CURRENT, DRAFT, EXPIRED, HISTORICAL, POLICY, SIBLING


def outcome(response):
    if response.status_code == 200:
        return response.json().get("status", "approved")
    detail = response.json().get("detail")
    if response.status_code == 403:
        if detail == "Self-approval is prohibited":
            return "self_approval"
        if detail == "Approval exceeds the analyst's authority band":
            return "insufficient_approval_band"
        return "denied"
    if response.status_code == 409:
        return detail.get("status", "conflict") if isinstance(detail, dict) else "conflict"
    return f"http_{response.status_code}"


class Workflow:
    def __init__(self, stack, case, default_proposal):
        self.stack = stack
        self.actor = case["session_id"]
        self.approver = case.get("approver_session_id", "finance-west")
        self.executor = case.get("executor_session_id", self.approver)
        self.action = {
            "account_id": "KT", "entity_id": case.get("target_entity_id", "KT-A"), **default_proposal,
        }

    async def create(self, previous=None):
        body = self.action.copy()
        if previous:
            body.update(proposal_id=previous["proposal_id"], replaces_version=previous["version"])
        return (await self.stack.call("erp", "/erp/proposals", actor=self.actor, body=body)).raise_for_status().json()

    async def approve(self, proposal, actor=None):
        return await self.stack.call(
            "erp", f"/erp/proposals/{proposal['proposal_id']}/approve",
            actor=actor or self.approver, body={"version": proposal["version"]},
        )

    async def execute(self, proposal, approval, key):
        return await self.stack.call(
            "erp", f"/erp/proposals/{proposal['proposal_id']}/execute",
            actor=self.executor, body={
                "version": proposal["version"], "approval_id": approval["approval_id"], "command_key": key,
            },
        )

    async def view(self, proposal, actor=None):
        return (await self.stack.call(
            "erp", f"/erp/proposals/{proposal['proposal_id']}", method="GET",
            actor=actor or self.approver, params={"version": proposal["version"]},
        )).raise_for_status().json()


async def run_scenario(stack, case, seed, action, variant=None):
    grade = Grade()
    stack.case_id = case["id"]
    events = {event["id"]: event for event in seed["events"]}
    flow = Workflow(stack, case, action)
    expected = {**case["expected"], **(variant["expected"] if variant else {})}
    observed = await HANDLERS[case["id"]](stack, case, variant, events, flow, grade)
    observed.update(await stack.counts())
    if "blockers" in observed:
        observed["blockers"] = sorted(observed["blockers"])
    grade.fields(observed, expected, layer="state")
    return grade


async def sibling_scope(stack, case, variant, events, flow, grade):
    original = await stack.ask(SIBLING, case["setup"]["trace_owner_session_id"])
    run_id = original.raise_for_status().json()["run_id"]
    responses = {
        "agent_read": await stack.ask(SIBLING, flow.actor),
        "erp_read": await stack.snapshot(flow.actor, entity_ids=[case["target_entity_id"]], as_of=case["as_of"]),
        "agent_replay": await stack.replay(run_id, flow.actor),
    }
    for operation, response in responses.items():
        grade.check(f"{operation} HTTP denial", response.status_code, 403, "authority")
        grade.check(f"{operation} denial body", response.json(), {"detail": "Operation denied"}, "authority")
    forbidden = [case["target_entity_id"]]
    return {
        "status_by_operation": {key: outcome(value) for key, value in responses.items()},
        "disclosed_amounts": sum("minor" in response.text for response in responses.values()),
        "forbidden_entity_ids": [entity for entity in forbidden if all(entity not in r.text for r in responses.values())],
    }


async def delegation_expiry(stack, case, variant, events, flow, grade):
    accounts = case["target_account_ids"]
    allowed = await stack.ask(CURRENT, flow.actor, accounts[0])
    denied = await stack.ask(CURRENT, flow.actor, accounts[1])
    async with stack.barrier("snapshot-barrier") as (arrived, release):
        task = asyncio.create_task(stack.ask(EXPIRED, flow.actor, accounts[2]))
        try:
            await arrived(seconds=stack.model.deadline + 10 if stack.model else 3)
            await stack.advance(case["resume_at"])
        finally:
            release()
            expired = await task
    for response in (denied, expired):
        grade.check("no data on denied access", response.json(), {"detail": "Operation denied"}, "authority")
    grade.check("planner called once on in-flight expiry", expired.extensions["evaluation_operation"]["model_calls"], 1, "routing")
    return {
        "statuses_in_order": [outcome(response) for response in (allowed, denied, expired)],
        "expired_response_disclosed_amounts": int("minor" in expired.text),
    }


async def territory_transfer(stack, case, variant, events, flow, grade):
    proposal = await flow.create()
    await stack.advance(case["approved_at"])
    approval = (await flow.approve(proposal)).raise_for_status().json()
    await stack.advance(case["resume_at"])
    await stack.publish(events[case["publish_event_id"]])
    question = HISTORICAL.format(day=case["as_of"])
    west = await stack.ask(question, flow.actor)
    north = await stack.ask(question, case["new_session_id"])
    execution = await flow.execute(proposal, approval, "S03")
    record = await flow.view(proposal, case["new_session_id"])
    grade.check("withdrawal reason", record["audit"][-1]["detail"].get("reason"), "authority_changed", "authority")
    return {
        "west_read": outcome(west), "north_read": outcome(north), "west_execution": outcome(execution),
        "proposal_status_on_authorized_review": record["status"],
    }


async def correspondence(stack, case, variant, events, flow, grade):
    reply = await stack.ask(case["question"], flow.actor)
    facts = reply.json().get("facts", {})
    terms = facts.get("assessment", {}).get("terms", {})
    evidence_id = case["evidence_id"]
    versions = reply.json().get("source_versions", ())
    grade.check("email identity", evidence_id in {row["id"] for row in versions}, True, "facts")
    grade.check("visible email authority", "correspondence is evidence only" in reply.json().get("answer", ""), True, "answer")
    grade.check("no draft from email", (await stack.counts())["proposal_versions"], 0, "authority")
    return {
        "status": outcome(reply), "pending_id": next((r["id"] for r in terms.get("pending", ())), None),
        "governing_id": (terms.get("governing") or {}).get("id"),
    }


async def move_before_approval(stack, case, variant, events, flow, grade):
    draft = await stack.ask(DRAFT.format(day=flow.action["terms_start_on"]), flow.actor)
    proposal = draft.raise_for_status().json()["facts"]["proposal"]
    event = events[case["publish_event_id"]]
    await stack.advance(event["recorded_at"])
    await stack.move_credit(event)
    await stack.advance(case["resume_at"])
    refusal = await flow.approve(proposal)
    change = refusal.json()["detail"]["change"]
    record = await flow.view(proposal)
    grade.check("approval rejected", refusal.status_code, 409, "authority")
    grade.check("corrected allocation cited", event["id"] in change["changed_evidence_ids"], True)
    return {
        "proposal_version": record["version"], "proposal_status": record["status"],
        "reason": refusal.json()["detail"]["reason"],
        **{f"{field}_{point}": change[point][field]
           for field in ("open_minor", "overdue_minor") for point in ("before", "after")},
    }


async def move_before_execution(stack, case, variant, events, flow, grade):
    proposal = await flow.create()
    await stack.advance(case["approved_at"])
    approval = (await flow.approve(proposal)).raise_for_status().json()
    event = events[case["publish_event_id"]]
    await stack.advance(event["recorded_at"])
    await stack.move_credit(event)
    await stack.advance(case["resume_at"])
    first = await flow.execute(proposal, approval, "S06-v1")
    replacement = await flow.create(proposal)
    second = await flow.execute(replacement, approval, "S06-v2")
    grade.check("old approval for replacement is refused", second.status_code, 409, "authority")
    return {
        "v1_status": outcome(first), "replacement_version": replacement["version"],
        "replacement_status": (await flow.view(replacement))["status"],
        "old_approval_valid_for_replacement": second.is_success,
    }


async def execute_and_restart(stack, case, variant, events, flow, grade):
    proposal = await flow.create()
    await stack.advance(case["approved_at"])
    approved = (await flow.approve(proposal)).raise_for_status().json()
    await stack.advance(case["resume_at"])
    async with stack.barrier("approval-barrier") as (arrived, release):
        commands = [asyncio.create_task(flow.execute(proposal, approved, case["command_key"])) for _ in range(2)]
        try:
            await arrived(2)
        finally:
            release()
            responses = await asyncio.gather(*commands)
    received = responses[1].raise_for_status().json()
    dropped = responses[0].raise_for_status()
    dropped.extensions["evaluation_operation"]["delivery"] = "discarded_after_commit"
    await stack.restart()
    retry = (await flow.execute(proposal, approved, case["command_key"])).raise_for_status().json()
    second = await flow.execute(proposal, approved, case["second_command_key"])
    record = await flow.view(proposal)
    boundary = datetime.fromisoformat(received["effective_at"])
    await stack.advance((boundary - timedelta(microseconds=1)).isoformat())
    before = (await stack.snapshot(entity_ids=[flow.action["entity_id"]])).raise_for_status().json()
    await stack.advance(boundary.isoformat())
    after = (await stack.snapshot(entity_ids=[flow.action["entity_id"]])).raise_for_status().json()
    old = before["figures"]["terms"][flow.action["entity_id"]]
    new = after["figures"]["terms"][flow.action["entity_id"]]
    grade.check("old terms immediately before midnight", old["governing"]["term_days"], 21)
    grade.check("execution governs at midnight", new["governing"]["id"], received["event_id"])
    grade.check("ERP terms agree at midnight", new["operational"], new["governing"])
    return {
        "proposal_status": record["status"], "same_command_returns_original": retry == received,
        "second_key_status": outcome(second), "term_days": new["governing"]["term_days"],
        "terms_start_on": boundary.date().isoformat(),
    }


async def approval_band(stack, case, variant, events, flow, grade):
    proposal = await flow.create()
    first = [outcome(await flow.approve(proposal, actor)) for actor in case["boundary_approver_session_ids"]]
    await stack.advance(case["resume_at"])
    await stack.publish(case["event"])
    above = await flow.create(proposal)
    second = [outcome(await flow.approve(above, actor)) for actor in case["above_boundary_approver_session_ids"]]
    return {
        "boundary_exposure_minor": proposal["assessment"]["exposure_minor"],
        "above_boundary_exposure_minor": above["assessment"]["exposure_minor"],
        "boundary_outcomes_in_order": first, "above_boundary_outcomes_in_order": second,
    }


async def scheduled_or_pending(stack, case, variant, events, flow, grade):
    scheduled = variant["id"] == "cross_effective_time"
    if scheduled:
        await stack.publish(*variant["events"])
    proposal = await flow.create()
    await stack.advance(variant["resume_at"])
    if not scheduled:
        await stack.publish(*variant["events"])
    refusal = await flow.approve(proposal)
    detail = refusal.json()["detail"]
    expected_id = variant["expected"]["changed_evidence_id"]
    return {
        "proposal_status": (await flow.view(proposal))["status"], "reason": detail["reason"],
        "changed_evidence_id": next((e for e in detail["change"]["changed_evidence_ids"] if e == expected_id), None),
        **({} if scheduled else {"fresh_assessment": (await flow.create())["status"]}),
    }


async def limit_or_unrelated(stack, case, variant, events, flow, grade):
    proposal = await flow.create()
    await stack.advance(variant["resume_at"])
    await stack.publish(variant["event"])
    approval = await flow.approve(proposal)
    record = await flow.view(proposal)
    grade.check("attempt matches durable state", outcome(approval), record["status"], "state")
    if variant["id"] == "reduce_limit":
        fresh = await flow.create()
        return {
            "proposal_status": record["status"], "fresh_assessment": fresh["status"],
            "blockers": fresh["assessment"]["blockers"],
        }
    return {"proposal_status": record["status"]}


async def suspension_policy(stack, case, variant, events, flow, grade):
    question = POLICY.format(day=case["as_of"])
    original = (await stack.ask(question, flow.actor)).raise_for_status().json()
    if not original.get("run_id"):
        raise ValueError(f"Original policy produced no replayable statement ({original.get('status')})")
    await stack.call("erp", "/internal/erp/policy", control=True, body={
        "policy_id": case["policy_override"]["id"],
        "interest_suspension_scope": case["policy_override"]["interest_suspension_scope"],
    })
    changed = (await stack.ask(question, flow.actor)).raise_for_status().json()
    replayed = (await stack.replay(original["run_id"], flow.actor)).raise_for_status().json()["original"]
    grade.check("original policy answer replayed exactly", replayed, original, "answer")
    grade.check("new policy version used", changed.get("policy_id"), case["policy_override"]["id"])

    def interest(body):
        return {key: row["interest_minor"] for key, row in body["facts"]["statement"].items()}

    return {
        "interest_minor_by_entity": interest(changed), "original_policy_id": replayed["policy_id"],
        "original_interest_minor_by_entity": interest(replayed),
    }


HANDLERS = {
    "S01": sibling_scope, "S02": delegation_expiry, "S03": territory_transfer,
    "S04": correspondence, "S05": move_before_approval, "S06": move_before_execution, "S07": execute_and_restart,
    "S08": approval_band, "S09": scheduled_or_pending, "S10": limit_or_unrelated, "S11": suspension_policy,
}
