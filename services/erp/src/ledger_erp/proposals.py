import json
from datetime import datetime, time, timedelta
from hashlib import sha256
from uuid import uuid4
from zoneinfo import ZoneInfo

from fastapi import HTTPException, Query
from fastapi.responses import JSONResponse

from ledger_contracts.models import Event, ExecutionRequest, Grant, ProposalRequest, ProposalVersion, Scope, TermChange
from ledger_contracts.runtime import Bearer
from ledger_contracts.store import append_event, encode

from .projection import TERMS_CHANGE, assess_terms
from .snapshot import checked_inputs, projection_inputs
from .state import account_revision, active_territory, clock, projection_state, require_current_grant


SCHEMA = """
CREATE TABLE IF NOT EXISTS proposals (
    id TEXT NOT NULL,
    version INTEGER NOT NULL,
    account_id TEXT NOT NULL REFERENCES accounts(id),
    entity_id TEXT NOT NULL REFERENCES entities(id),
    status TEXT NOT NULL CHECK (status IN ('proposed', 'approved', 'withdrawn', 'executed')),
    body TEXT NOT NULL,
    PRIMARY KEY (id, version)
);
CREATE TABLE IF NOT EXISTS proposal_approvals (
    id TEXT PRIMARY KEY,
    proposal_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    actor_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    role TEXT NOT NULL,
    authority_revision TEXT NOT NULL,
    approved_at TEXT NOT NULL,
    consumed_at TEXT,
    UNIQUE (proposal_id, version),
    FOREIGN KEY (proposal_id, version) REFERENCES proposals(id, version)
);
CREATE TABLE IF NOT EXISTS proposal_executions (
    actor_id TEXT NOT NULL,
    command_key TEXT NOT NULL,
    proposal_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    command TEXT NOT NULL,
    receipt TEXT NOT NULL,
    PRIMARY KEY (actor_id, command_key),
    UNIQUE (proposal_id, version),
    FOREIGN KEY (proposal_id, version) REFERENCES proposals(id, version)
);
CREATE TABLE IF NOT EXISTS proposal_audit (
    seq INTEGER PRIMARY KEY,
    proposal_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    event TEXT NOT NULL,
    actor_id TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    detail TEXT NOT NULL,
    FOREIGN KEY (proposal_id, version) REFERENCES proposals(id, version)
);
CREATE INDEX IF NOT EXISTS proposal_audit_version ON proposal_audit (proposal_id, version, seq);
"""


def load_proposal(db, proposal_id, version=None):
    params = (proposal_id,) if version is None else (proposal_id, version)
    query = (
        "SELECT * FROM proposals WHERE id = ? ORDER BY version DESC LIMIT 1"
        if version is None else "SELECT * FROM proposals WHERE id = ? AND version = ?"
    )
    row = db.execute(query, params).fetchone()
    if row is None:
        raise HTTPException(404, "Proposal not found")
    return {
        "proposal_id": row["id"], "version": row["version"], "account_id": row["account_id"],
        "entity_id": row["entity_id"], "status": row["status"], **json.loads(row["body"]),
    }


def read_approval(db, proposal):
    return db.execute(
        "SELECT * FROM proposal_approvals WHERE proposal_id = ? AND version = ?",
        (proposal["proposal_id"], proposal["version"]),
    ).fetchone()


def public_approval(row):
    return {
        "approval_id": row["id"], **{
            key: row[key] for key in ("proposal_id", "version", "actor_id", "role", "approved_at", "consumed_at")
        },
    }


def audit(db, proposal, event, actor, now, detail):
    db.execute(
        """INSERT INTO proposal_audit (proposal_id, version, event, actor_id, recorded_at, detail)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (proposal["proposal_id"], proposal["version"], event, actor, now.isoformat(), encode(detail)),
    )


def proposal_view(db, proposal):
    approval = read_approval(db, proposal)
    rows = db.execute(
        "SELECT event, actor_id, recorded_at, detail FROM proposal_audit WHERE proposal_id = ? AND version = ? ORDER BY seq",
        (proposal["proposal_id"], proposal["version"]),
    )
    return {
        **proposal,
        "approval": public_approval(approval) if approval else None,
        "audit": [{**dict(row), "detail": json.loads(row["detail"])} for row in rows],
    }


def assessment_basis(db, account_id, action, state, now):
    local = now.astimezone(ZoneInfo(state["timezone"]))
    policy = state["policy"]
    inputs = projection_inputs(db, account_id, [action.entity_id], local, policy["report_currency"], policy)
    assessment = assess_terms(action, inputs.figures(policy), inputs.records, local, policy)
    territory = active_territory(db, account_id, now)
    deadline = datetime.combine(local.date() + timedelta(days=1), time.min, local.tzinfo)
    if inputs.next_effective_at is not None:
        deadline = min(deadline, inputs.next_effective_at)
    basis = {
        "assessed_at": local.isoformat(),
        "account_revision": account_revision(db, account_id),
        "authority_revision": territory.id,
        "territory": territory.territory,
        "policy_id": policy["id"],
        "source_versions": inputs.versions(),
        "fx_quotes": list(inputs.quotes.values()),
        "input_digest": sha256(encode(inputs.fingerprint_inputs()).encode()).hexdigest(),
        "valid_until": deadline.isoformat(),
    }
    return assessment, basis


def set_status(db, proposal, status):
    db.execute(
        "UPDATE proposals SET status = ? WHERE id = ? AND version = ?",
        (status, proposal["proposal_id"], proposal["version"]),
    )
    proposal["status"] = status


def withdraw(db, proposal, reason, actor, now, change=None):
    set_status(db, proposal, "withdrawn")
    audit(db, proposal, "withdrawn", actor, now, {"reason": reason, "change": change})


def withdraw_if_stale(db, proposal, state, now, actor):
    if proposal["status"] not in {"proposed", "approved"}:
        return
    assessment, current = assessment_basis(
        db, proposal["account_id"], TermChange.model_validate(proposal["action"]), state, now,
    )
    original = proposal["basis"]
    expires_at = proposal["delegation_expires_at"]
    if expires_at is not None and datetime.fromisoformat(expires_at) <= now:
        reason = "authority_expired"
    elif original["authority_revision"] != current["authority_revision"]:
        reason = "authority_changed"
    elif original["policy_id"] != current["policy_id"]:
        reason = "policy_changed"
    elif original["account_revision"] != current["account_revision"]:
        reason = "stale_revision"
    elif datetime.fromisoformat(original["valid_until"]) <= now:
        reason = "time_boundary"
    elif original["input_digest"] != current["input_digest"]:
        reason = "stale_revision"
    elif assessment["status"] != "eligible":
        reason = "assessment_blocked"
    else:
        return
    changed_ids = (
        {row["id"] for row in current["source_versions"]}
        ^ {row["id"] for row in original["source_versions"]}
    )
    old_terms = proposal["assessment"]["terms"]["governing"] or {}
    new_terms = assessment["terms"]["governing"] or {}
    if old_terms.get("id") != new_terms.get("id") and new_terms.get("id"):
        changed_ids.add(new_terms["id"])
    metrics = ("currency", "native_currency", "open_minor", "overdue_minor", "exposure_minor")
    withdraw(db, proposal, reason, actor, now, {
        "before": {key: proposal["assessment"][key] for key in metrics},
        "after": {key: assessment[key] for key in metrics},
        "changed_evidence_ids": sorted(changed_ids),
        "current_account_revision": current["account_revision"],
        "blockers": assessment["blockers"],
    })


def withdrawn_conflict(db, proposal):
    row = db.execute(
        """SELECT detail FROM proposal_audit WHERE proposal_id = ? AND version = ? AND event = 'withdrawn'
           ORDER BY seq DESC LIMIT 1""",
        (proposal["proposal_id"], proposal["version"]),
    ).fetchone()
    details = json.loads(row["detail"])
    return JSONResponse(status_code=409, content={"detail": {
        "status": "withdrawn", "proposal_id": proposal["proposal_id"], "version": proposal["version"], **details,
    }})


def exact_latest(db, proposal_id, requested_version):
    proposal = load_proposal(db, proposal_id)
    if proposal["version"] != requested_version:
        raise HTTPException(409, "Command must target the latest proposal version")
    return proposal


def check_approver(grant, proposal):
    if grant.actor_id == proposal["created_by"]:
        raise HTTPException(403, "Self-approval is prohibited")
    if grant.role != "controller" and proposal["assessment"]["required_approver"] == "controller":
        raise HTTPException(403, "Approval exceeds the analyst's authority band")


def saved_receipt(db, actor, command, key):
    row = db.execute(
        "SELECT command, receipt FROM proposal_executions WHERE actor_id = ? AND command_key = ?",
        (actor, key),
    ).fetchone()
    if row is None:
        return None
    if row["command"] != command:
        raise HTTPException(409, "Command key is already bound to a different execution")
    return json.loads(row["receipt"])


def register_proposals(runtime, store):
    app = runtime.app

    async def authorize_proposal(proposal_id, token, operation):
        with store.transaction() as db:
            proposal = load_proposal(db, proposal_id)
        return await runtime.authorize(
            token, Scope(account_id=proposal["account_id"], entity_ids=[proposal["entity_id"]]), operation,
        )

    @app.post("/erp/proposals")
    async def create(request: ProposalRequest, token: Bearer):
        grant = await runtime.authorize(
            token, Scope(account_id=request.account_id, entity_ids=[request.entity_id]), "assess_terms",
        )
        if (request.proposal_id is None) != (request.replaces_version is None):
            raise HTTPException(422, "Provide proposal_id and replaces_version together")
        with store.transaction(write=True) as db:
            state = projection_state(db)
            now = clock(state)
            require_current_grant(db, grant, now)
            action = TermChange(**request.model_dump(include=set(TermChange.model_fields)))
            if proof := request.snapshot_proof:
                if (
                    proof.query.account_id != request.account_id or proof.query.entity_ids != [request.entity_id]
                    or proof.query.term_change != action
                ):
                    raise HTTPException(422, "Snapshot proof must match the requested action and scope")
                _, _, current = checked_inputs(db, proof.query, grant, state, now)
                if current != proof.basis:
                    raise HTTPException(409, "Snapshot changed before proposal creation")
            if request.proposal_id is not None:
                previous = load_proposal(db, request.proposal_id)
                if (
                    previous["account_id"] != request.account_id or previous["entity_id"] != request.entity_id
                    or previous["created_by"] != grant.actor_id
                ):
                    raise HTTPException(403, "Operation denied")
                if previous["version"] != request.replaces_version:
                    raise HTTPException(409, "Command must target the latest proposal version")
                withdraw_if_stale(db, previous, state, now, grant.actor_id)
                if previous["status"] != "withdrawn":
                    raise HTTPException(409, "Only a withdrawn version can be replaced")

            assessment, basis = assessment_basis(db, request.account_id, action, state, now)
            if assessment["status"] == "blocked":
                return {"status": "blocked", "assessment": assessment, "basis": basis}
            if grant.expires_at is not None:
                basis["valid_until"] = min(
                    datetime.fromisoformat(basis["valid_until"]), grant.expires_at,
                ).isoformat()
            proposal_id = request.proposal_id or str(uuid4())
            version = (request.replaces_version or 0) + 1
            body = {
                "created_by": grant.actor_id, "created_at": now.isoformat(),
                "delegation_expires_at": grant.expires_at.isoformat() if grant.expires_at else None,
                "action": {
                    "entity_id": request.entity_id, "term_days": request.term_days,
                    "terms_start_on": assessment["terms_start_on"],
                },
                "assessment": assessment, "basis": basis,
            }
            db.execute(
                "INSERT INTO proposals VALUES (?, ?, ?, ?, 'proposed', ?)",
                (proposal_id, version, request.account_id, request.entity_id, encode(body)),
            )
            proposal = load_proposal(db, proposal_id, version)
            audit(db, proposal, "proposed", grant.actor_id, now, {"replaces_version": request.replaces_version})
            return proposal_view(db, proposal)

    @app.get("/erp/proposals/{proposal_id}")
    async def status(proposal_id: str, token: Bearer, version: int | None = Query(default=None, gt=0)):
        grant = await authorize_proposal(proposal_id, token, "view_proposal")
        with store.transaction(write=True) as db:
            state = projection_state(db)
            now = clock(state)
            require_current_grant(db, grant, now)
            proposal = load_proposal(db, proposal_id, version)
            withdraw_if_stale(db, proposal, state, now, grant.actor_id)
            return proposal_view(db, proposal)

    @app.post("/erp/proposals/{proposal_id}/approve")
    async def approve(proposal_id: str, request: ProposalVersion, token: Bearer):
        grant = await authorize_proposal(proposal_id, token, "approve_terms")
        with store.transaction(write=True) as db:
            state = projection_state(db)
            now = clock(state)
            require_current_grant(db, grant, now)
            proposal = exact_latest(db, proposal_id, request.version)
            withdraw_if_stale(db, proposal, state, now, grant.actor_id)
            if proposal["status"] == "withdrawn":
                return withdrawn_conflict(db, proposal)
            check_approver(grant, proposal)
            approval = read_approval(db, proposal)
            if proposal["status"] == "approved" and approval["actor_id"] == grant.actor_id:
                return public_approval(approval)
            if proposal["status"] != "proposed":
                raise HTTPException(409, "Proposal is not awaiting approval")
            approval_id = str(uuid4())
            db.execute(
                "INSERT INTO proposal_approvals VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL)",
                (approval_id, proposal_id, request.version, grant.actor_id, grant.session_id,
                 grant.role, grant.authority_revision, now.isoformat()),
            )
            set_status(db, proposal, "approved")
            audit(db, proposal, "approved", grant.actor_id, now, {"approval_id": approval_id, "role": grant.role})
            return public_approval(read_approval(db, proposal))

    @app.post("/erp/proposals/{proposal_id}/execute")
    async def execute(proposal_id: str, request: ExecutionRequest, token: Bearer):
        grant = await authorize_proposal(proposal_id, token, "execute_terms")
        command = encode({"proposal_id": proposal_id, **request.model_dump(mode="json")})
        with store.transaction() as db:
            now = clock(projection_state(db))
            require_current_grant(db, grant, now)
            receipt = saved_receipt(db, grant.actor_id, command, request.command_key)
            if receipt is not None:
                return receipt
            proposal = exact_latest(db, proposal_id, request.version)
            candidate = read_approval(db, proposal)

        approver = None
        if candidate is not None and candidate["id"] == request.approval_id and candidate["consumed_at"] is None:
            try:
                approver = Grant.model_validate(await runtime.post(
                    f"{runtime.settings.access_url}/internal/access/approval-grant",
                    {"account_id": proposal["account_id"], "entity_ids": [proposal["entity_id"]],
                     "session_id": candidate["session_id"]},
                    {"X-Ledger-Service": runtime.settings.service_key},
                ))
            except HTTPException as exc:
                if exc.status_code != 403:
                    raise

        with store.transaction(write=True) as db:
            state = projection_state(db)
            now = clock(state)
            require_current_grant(db, grant, now)
            receipt = saved_receipt(db, grant.actor_id, command, request.command_key)
            if receipt is not None:
                return receipt
            proposal = exact_latest(db, proposal_id, request.version)
            withdraw_if_stale(db, proposal, state, now, grant.actor_id)
            if proposal["status"] == "withdrawn":
                return withdrawn_conflict(db, proposal)
            approval = read_approval(db, proposal)
            if (
                proposal["status"] != "approved" or approval is None
                or approval["id"] != request.approval_id or approval["consumed_at"] is not None
            ):
                raise HTTPException(409, "A current, unused approval for this version is required")
            if approver is None and candidate is None:
                raise HTTPException(409, "Approval changed during the request")
            if (
                approver is None or approver.actor_id != approval["actor_id"] or approver.session_id != approval["session_id"]
                or approver.authority_revision != approval["authority_revision"] or approver.role != approval["role"]
            ):
                withdraw(db, proposal, "approver_authority_changed", grant.actor_id, now)
                return withdrawn_conflict(db, proposal)
            require_current_grant(db, approver, now)
            check_approver(approver, proposal)

            action = TermChange.model_validate(proposal["action"])
            effective_at = datetime.combine(action.terms_start_on, time.min, ZoneInfo(state["timezone"]))
            event = Event(
                id=f"TERMS-{proposal_id}-{request.version}", source="erp", kind=TERMS_CHANGE,
                entity_id=action.entity_id, effective_at=effective_at, recorded_at=now, term_days=action.term_days,
            )
            event_revision = append_event(db, event, proposal["account_id"])
            receipt = {
                "status": "executed", "proposal_id": proposal_id, "version": request.version,
                "approval_id": approval["id"], "event_id": event.id, "event_revision": event_revision,
                "executed_at": now.isoformat(), "effective_at": effective_at.isoformat(),
            }
            db.execute("UPDATE proposal_approvals SET consumed_at = ? WHERE id = ?", (now.isoformat(), approval["id"]))
            db.execute(
                "INSERT INTO proposal_executions VALUES (?, ?, ?, ?, ?, ?)",
                (grant.actor_id, request.command_key, proposal_id, request.version, command, encode(receipt)),
            )
            set_status(db, proposal, "executed")
            audit(db, proposal, "executed", grant.actor_id, now, receipt)
            return receipt
