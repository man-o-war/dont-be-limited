import asyncio
from pathlib import Path

import httpx

from fixtures import load_relative_json, load_seed
from ledger_erp import create_app as erp_app

from test_standins import ANCHOR, CORRECTION, StandInCase, auth, read_timestamp


EXPECTED = Path(__file__).resolve().parents[1] / "evals" / "expected.json"
PROPOSALS = "http://erp/erp/proposals"
ACTION = {"account_id": "KT", "entity_id": "KT-A", "term_days": 30, "terms_start_on": "2030-01-06"}


class ProposalCase(StandInCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        cases = load_relative_json(EXPECTED, ANCHOR)["scenario_cases"]
        self.scenarios = {case["id"]: case for case in cases}

    async def post(self, path, session, body):
        return await self.client.post(path, headers=auth(self.tokens[session]), json=body)

    async def create_proposal(self, session="rep-west", **changes):
        return await self.post(PROPOSALS, session, {**ACTION, **changes})

    async def view(self, proposal, session="rep-west", version=None):
        return await self.client.get(
            f"{PROPOSALS}/{proposal['proposal_id']}", headers=auth(self.tokens[session]),
            params={"version": version} if version is not None else None,
        )

    async def approve(self, proposal, session="finance-west"):
        return await self.post(f"{PROPOSALS}/{proposal['proposal_id']}/approve", session, {
            "version": proposal["version"],
        })

    async def execute(self, proposal, approval, key="apply-terms", session="finance-west"):
        return await self.post(f"{PROPOSALS}/{proposal['proposal_id']}/execute", session, {
            "version": proposal["version"], "approval_id": approval["approval_id"], "command_key": key,
        })

    async def publish(self, owner, *events):
        response = await self.client.post(
            f"http://{owner}/internal/{owner}/events", headers=self.control, json=events,
        )
        response.raise_for_status()

    async def move_credit(self):
        await self.advance("2030-01-02T12:00:00+05:30")
        (await self.post("http://erp/erp/credit-moves", "finance-west", CORRECTION)).raise_for_status()


class ProposalTests(ProposalCase):
    async def test_audit_counts_require_control_key_and_count_scheduled_writes(self):
        url = "http://erp/internal/erp/audit-counts"
        unauthorized = await self.client.get(url, params={"account_id": "KT"})
        self.assertEqual(unauthorized.status_code, 403)
        draft = (await self.create_proposal()).raise_for_status().json()
        approval = (await self.approve(draft)).raise_for_status().json()
        (await self.execute(draft, approval)).raise_for_status()
        counts = (await self.client.get(url, params={"account_id": "KT"}, headers=self.control)).json()
        self.assertEqual(counts, {
            "proposal_versions": 1, "approval_records": 1, "consumed_approvals": 1, "terms_change_events": 1,
        })

    async def test_credit_correction_before_approval_persists_withdrawal(self):
        before = (await self.create_proposal()).raise_for_status().json()
        self.assertEqual(before["status"], "proposed")
        self.assertEqual(before["version"], 1)
        self.assertEqual(before["assessment"]["overdue_minor"], 7000000)
        await self.move_credit()
        refused = await self.approve(before)
        self.assertEqual(refused.status_code, 409)
        detail = refused.json()["detail"]
        expected = self.scenarios["S05"]["expected"]
        self.assertEqual(detail["reason"], expected["reason"])
        self.assertEqual(detail["change"]["before"]["open_minor"], expected["open_minor_before"])
        self.assertEqual(detail["change"]["after"]["open_minor"], expected["open_minor_after"])
        self.assertEqual(detail["change"]["after"]["overdue_minor"], expected["overdue_minor_after"])
        self.assertIn("CN1-A2", detail["change"]["changed_evidence_ids"])
        withdrawn = (await self.view(before)).raise_for_status().json()
        self.assertEqual(withdrawn["status"], "withdrawn")
        self.assertIsNone(withdrawn["approval"])
        self.assertEqual([item["event"] for item in withdrawn["audit"]], ["proposed", "withdrawn"])

    async def test_credit_correction_after_approval_requires_fresh_version_and_approval(self):
        version1 = (await self.create_proposal()).raise_for_status().json()
        self.assertEqual((await self.execute(version1, {"approval_id": "missing"})).status_code, 409)
        await self.advance("2030-01-02T11:15:00+05:30")
        old_approval = (await self.approve(version1)).raise_for_status().json()
        self.assertEqual((await self.approve(version1)).json(), old_approval)
        await self.move_credit()
        refused = await self.execute(version1, old_approval)
        self.assertEqual(refused.status_code, 409)
        self.assertEqual(refused.json()["detail"]["status"], "withdrawn")
        version2 = (await self.create_proposal(
            proposal_id=version1["proposal_id"], replaces_version=1,
        )).raise_for_status().json()
        self.assertEqual(version2["version"], 2)
        self.assertIsNone(version2["approval"])
        self.assertEqual(version2["assessment"]["overdue_minor"], 8000000)
        approved = (await self.approve(version2)).raise_for_status().json()
        self.assertEqual((await self.execute(version2, old_approval)).status_code, 409)
        applied = (await self.execute(version2, approved)).raise_for_status().json()
        self.assertEqual(applied["status"], "executed")
        old = (await self.view(version1, version=1)).json()
        self.assertIsNone(old["approval"]["consumed_at"])
        before = (await self.snapshot("rep-west")).json()
        self.assertEqual(before["figures"]["terms"]["KT-A"]["governing"]["id"], "D2")
        self.assertEqual(before["figures"]["terms"]["KT-A"]["future"][0]["id"], applied["event_id"])
        await self.advance(applied["effective_at"])
        after = (await self.snapshot("rep-west")).json()
        terms = after["figures"]["terms"]["KT-A"]
        self.assertEqual(terms["governing"]["id"], applied["event_id"])
        self.assertEqual(terms["governing"]["term_days"], 30)
        self.assertEqual(terms["operational"], terms["governing"])
        self.assertEqual(after["figures"]["invoices"]["A1"]["due_on"], before["figures"]["invoices"]["A1"]["due_on"])
        self.assertEqual(sum(item["kind"] == "term_change_executed" for item in after["records"]), 1)

    async def test_concurrent_execute_lost_response_and_restart_commit_once(self):
        proposal = (await self.create_proposal()).raise_for_status().json()
        approval = (await self.approve(proposal)).raise_for_status().json()

        async def drop_response():
            self.transport.after_execution = None
            raise httpx.ReadError("Simulated lost response after commit")

        self.transport.after_execution = drop_response
        responses = await asyncio.gather(
            self.execute(proposal, approval), self.execute(proposal, approval), return_exceptions=True,
        )
        receipts = [item.raise_for_status().json() for item in responses if isinstance(item, httpx.Response)]
        self.assertEqual(len(receipts), 1)
        self.assertEqual(sum(isinstance(item, httpx.ReadError) for item in responses), 1)
        app = erp_app(self.settings["erp"])
        app.state.http = self.client
        self.transport.transports["erp"] = httpx.ASGITransport(app=app)
        restored = (await self.execute(proposal, approval)).raise_for_status().json()
        self.assertEqual(restored, receipts[0])
        self.assertEqual((await self.execute(proposal, approval, key="another")).status_code, 409)
        self.assertEqual((await self.execute(proposal, {"approval_id": "different"})).status_code, 409)
        record = (await self.view(proposal)).json()
        self.assertEqual([item["event"] for item in record["audit"]], ["proposed", "approved", "executed"])
        self.assertEqual(record["approval"]["consumed_at"], restored["executed_at"])
        statement = (await self.snapshot("rep-west")).json()
        self.assertEqual([item["id"] for item in statement["figures"]["terms"]["KT-A"]["future"]], [restored["event_id"]])

    async def test_territory_transfer_cancels_approval_and_old_scope(self):
        case = self.scenarios["S03"]
        await self.advance(case["request_at"])
        proposal = (await self.create_proposal()).raise_for_status().json()
        await self.advance(case["approved_at"])
        approval = (await self.approve(proposal)).raise_for_status().json()
        await self.advance(case["resume_at"])
        transfer = next(event for event in load_seed(ANCHOR)["events"] if event["id"] == case["publish_event_id"])
        await self.publish("crm", transfer)
        self.assertEqual((await self.execute(proposal, approval)).status_code, 403)
        self.assertEqual((await self.view(proposal)).status_code, 403)
        self.assertEqual((await self.view(proposal, session="buyer-a")).status_code, 403)
        north = (await self.view(proposal, session="rep-north")).raise_for_status().json()
        self.assertEqual(north["status"], "withdrawn")
        self.assertEqual(north["audit"][-1]["detail"]["reason"], "authority_changed")
        self.assertIsNone(north["approval"]["consumed_at"])

    async def test_delegated_proposal_expires(self):
        proposal = (await self.create_proposal(session="rep-delegate")).raise_for_status().json()
        self.assertEqual(proposal["basis"]["valid_until"], "2030-01-02T11:30:00+05:30")
        await self.advance(proposal["basis"]["valid_until"])
        self.assertEqual((await self.view(proposal, session="rep-delegate")).status_code, 403)
        refused = await self.approve(proposal)
        self.assertEqual(refused.status_code, 409)
        self.assertEqual(refused.json()["detail"]["reason"], "authority_expired")

    async def test_threshold_scope_self_approval_and_executor_permissions(self):
        case = self.scenarios["S08"]
        proposal = (await self.create_proposal(session="dual-rep")).raise_for_status().json()
        self.assertEqual(proposal["assessment"]["exposure_minor"], case["expected"]["boundary_exposure_minor"])
        for actor in ("dual-finance", "finance-north", "rep-west"):
            self.assertEqual((await self.approve(proposal, session=actor)).status_code, 403)
        approval = (await self.approve(proposal)).raise_for_status().json()
        self.assertEqual((await self.execute(proposal, approval, session="dual-finance")).status_code, 403)
        await self.advance(case["resume_at"])
        await self.publish("erp", case["event"])
        above = (await self.create_proposal(
            session="dual-rep", proposal_id=proposal["proposal_id"], replaces_version=1,
        )).raise_for_status().json()
        self.assertEqual(above["assessment"]["exposure_minor"], case["expected"]["above_boundary_exposure_minor"])
        self.assertEqual((await self.approve(above)).status_code, 403)
        controller = (await self.approve(above, session="controller-west")).raise_for_status().json()
        self.assertEqual(controller["role"], "controller")

    async def test_scheduled_effective_change_and_credit_limit_invalidate_while_shah_does_not(self):
        _, scheduled = self.scenarios["S09"]["variants"]
        document, operational = scheduled["events"]
        await self.publish("documents", document)
        await self.publish("erp", operational)
        scheduled_proposal = (await self.create_proposal()).raise_for_status().json()
        self.assertEqual(scheduled_proposal["basis"]["valid_until"], document["effective_at"])
        await self.advance(scheduled["resume_at"])
        refused = await self.approve(scheduled_proposal)
        self.assertEqual(refused.status_code, 409)
        reason = refused.json()["detail"]
        self.assertEqual(reason["reason"], "time_boundary")
        self.assertIn(document["id"], reason["change"]["changed_evidence_ids"])

        limit, unrelated = self.scenarios["S10"]["variants"]
        proposal = (await self.create_proposal()).raise_for_status().json()
        await self.advance(unrelated["resume_at"])
        await self.publish("erp", unrelated["event"])
        (await self.approve(proposal)).raise_for_status()
        await self.publish("erp", limit["event"])
        withdrawn = (await self.view(proposal)).raise_for_status().json()
        self.assertEqual(withdrawn["status"], "withdrawn")
        blocked = (await self.create_proposal()).raise_for_status().json()
        self.assertEqual(blocked["assessment"]["blockers"], ["credit_limit"])

    async def test_new_pending_amendment_withdraws_existing_proposal(self):
        pending = self.scenarios["S09"]["variants"][0]
        proposal = (await self.create_proposal()).raise_for_status().json()
        await self.advance(pending["resume_at"])
        await self.publish("documents", *pending["events"])
        refused = await self.approve(proposal)
        self.assertEqual(refused.status_code, 409)
        self.assertIn(pending["events"][0]["id"], refused.json()["detail"]["change"]["changed_evidence_ids"])
        blocked = (await self.create_proposal()).raise_for_status().json()
        self.assertEqual(blocked["assessment"]["blockers"], ["pending_change"])


class DisputeProposalTests(ProposalCase):
    start_at = read_timestamp("2029-12-29T16:00:00+05:30")

    async def test_open_dispute_and_pending_change_prevent_creation(self):
        blocked = (await self.create_proposal()).raise_for_status().json()
        self.assertEqual(blocked["status"], "blocked")
        self.assertEqual(blocked["assessment"]["blockers"], ["open_dispute", "pending_change"])
        self.assertNotIn("proposal_id", blocked)
