import json
from typing import Annotated, Literal

from fastapi import Depends, Header, HTTPException
from pydantic import AwareDatetime

from ledger_contracts.models import (
    AccessContext, AccountRef, CreditMove, Directory, Entity, Event, RequestModel,
    Scope, SnapshotRequest, ValidateRequest,
)
from ledger_contracts.runtime import Bearer, Runtime, Settings, check_secret
from ledger_contracts.store import DIRECTORY_SQL, EVENTS_SQL, Store, append_event, encode, micros, seed_directory

from .projection import TERMS_CHANGE, assess_terms
from .proposals import SCHEMA as PROPOSAL_SCHEMA, register_proposals
from .snapshot import checked_inputs, snapshot_operation
from .state import account_revision, active_territory, clock, demo_state, projection_state, require_current_grant


SCHEMA = DIRECTORY_SQL + EVENTS_SQL + """
CREATE TABLE IF NOT EXISTS demo (id INTEGER PRIMARY KEY CHECK (id = 1), body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS policy_versions (
    id TEXT NOT NULL UNIQUE,
    suspension_scope TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);
""" + PROPOSAL_SCHEMA


class DemoSeed(Directory):
    fixture_id: str
    anchor_date: str
    timezone: str
    policy: dict
    initial_clock_at: AwareDatetime
    events: list[Event]


class ClockUpdate(RequestModel):
    clock_at: AwareDatetime


class PolicyChange(RequestModel):
    policy_id: str
    interest_suspension_scope: Literal["account", "entity"]


def event_account(db, event: Event) -> str | None:
    if event.entity_id:
        row = db.execute("SELECT account_id FROM entities WHERE id = ?", (event.entity_id,)).fetchone()
        if row and event.account_id in (None, row["account_id"]):
            return row["account_id"]
    elif event.account_id:
        if db.execute("SELECT 1 FROM accounts WHERE id = ?", (event.account_id,)).fetchone():
            return event.account_id
    elif event.source == "erp" and event.kind == "fx_rate":
        return None
    raise HTTPException(422, "Event scope is invalid")


def append_events(db, events: list[Event], now: datetime):
    revisions = {}
    for event in events:
        if event.kind == TERMS_CHANGE:
            raise HTTPException(422, "Terms changes are recorded by proposal execution")
        if event.recorded_at > now:
            raise HTTPException(422, "Event is not yet recorded on the demo clock")
        revisions[event.id] = append_event(db, event, event_account(db, event))
    return revisions


def latest_credit(records, credit_id):
    return next((
        row for row in reversed(records)
        if row.get("credit_id") == credit_id and row["kind"] in {"credit_allocated", "credit_moved"}
    ), None)


def create_app(settings: Settings | None = None):
    settings = settings or Settings.from_env()
    runtime = Runtime("ERP", settings)
    app = runtime.app
    store = Store(settings.database, SCHEMA)
    control = [Depends(runtime.require_control)]

    @app.get("/internal/erp/demo", dependencies=control)
    def get_demo():
        with store.transaction() as db:
            return demo_state(db)

    @app.get("/internal/erp/audit-counts", dependencies=control)
    def audit_counts(account_id: str):
        with store.transaction() as db:
            counts = db.execute(
                """SELECT count(*) AS proposal_versions, count(a.id) AS approval_records,
                          count(a.consumed_at) AS consumed_approvals
                   FROM proposals p
                   LEFT JOIN proposal_approvals a ON a.proposal_id = p.id AND a.version = p.version
                   WHERE p.account_id = ?""",
                (account_id,),
            ).fetchone()
            terms = db.execute(
                "SELECT count(*) FROM events WHERE account_id = ? AND kind = ?", (account_id, TERMS_CHANGE),
            ).fetchone()[0]
        return {**dict(counts), "terms_change_events": terms}

    @app.post("/internal/erp/bootstrap", dependencies=control)
    def bootstrap(seed: DemoSeed):
        if any(event.source != "erp" for event in seed.events):
            raise HTTPException(422, "Bootstrap accepts only ERP events")
        state = seed.model_dump(mode="json", exclude={"accounts", "entities", "events"})
        state["clock_at"] = state["initial_clock_at"]
        with store.transaction(write=True) as db:
            existing = db.execute("SELECT body FROM demo WHERE id = 1").fetchone()
            if existing:
                persisted = json.loads(existing["body"])
                if persisted | {"clock_at": state["clock_at"]} != state:
                    raise HTTPException(409, "Reset is required to change seed settings")
                state = persisted
            else:
                db.execute("INSERT INTO demo VALUES (1, ?)", (encode(state),))
            seed_directory(db, seed)
            append_events(db, seed.events, clock(state))
        return state

    @app.post("/internal/erp/clock", dependencies=control)
    def set_clock(update: ClockUpdate):
        with store.transaction(write=True) as db:
            state = demo_state(db)
            if update.clock_at < clock(state):
                raise HTTPException(409, "Reset is required to rewind the demo clock")
            state["clock_at"] = update.clock_at.isoformat()
            db.execute("UPDATE demo SET body = ? WHERE id = 1", (encode(state),))
        return {"clock_at": state["clock_at"]}

    @app.post("/internal/erp/events", dependencies=control)
    def fixture_events(events: list[Event]):
        fixture_kinds = {"invoice_issued", "receipt_posted", "receipt_allocated", "operational_terms", "limit_set", "fx_rate"}
        if not events or any(event.source != "erp" or event.kind not in fixture_kinds for event in events):
            raise HTTPException(422, "Provide supported ERP fixture events")
        with store.transaction(write=True) as db:
            return append_events(db, events, clock(demo_state(db)))

    @app.post("/internal/erp/policy", dependencies=control)
    def change_policy(change: PolicyChange):
        with store.transaction(write=True) as db:
            state = demo_state(db)
            if change.policy_id == state["policy"]["id"]:
                raise HTTPException(409, "Use a new policy version ID")
            existing = db.execute(
                "SELECT suspension_scope FROM policy_versions WHERE id = ?", (change.policy_id,)
            ).fetchone()
            if existing is None:
                db.execute(
                    "INSERT INTO policy_versions VALUES (?, ?, ?)",
                    (change.policy_id, change.interest_suspension_scope, state["clock_at"]),
                )
            elif existing["suspension_scope"] != change.interest_suspension_scope:
                raise HTTPException(409, "Policy ID is already bound to a different rule")
        return change

    @app.post("/internal/erp/context", response_model=AccessContext)
    def context(
        request: AccountRef,
        key: Annotated[str | None, Header(alias="X-Ledger-Service")] = None,
    ):
        check_secret(key, settings.service_key)
        with store.transaction() as db:
            now = clock(demo_state(db))
            territory = active_territory(db, request.account_id, now)
            entities = db.execute(
                "SELECT id, account_id, currency FROM entities WHERE account_id = ? ORDER BY id",
                (request.account_id,),
            ).fetchall()
        return AccessContext(
            account_id=request.account_id, entities=[Entity(**dict(row)) for row in entities],
            territory=territory.territory, owner_actor_id=territory.owner_actor_id,
            authority_revision=territory.id, clock_at=now,
        )

    @app.post("/internal/erp/publish")
    def publish(
        events: list[Event],
        key: Annotated[str | None, Header(alias="X-Ledger-Service")] = None,
    ):
        keys = {"crm": settings.crm_key, "documents": settings.documents_key}
        if not events:
            raise HTTPException(422, "Provide at least one publication")
        for event in events:
            check_secret(key, keys.get(event.source, ""))
        with store.transaction(write=True) as db:
            return append_events(db, events, clock(demo_state(db)))

    @app.post("/erp/snapshots")
    async def snapshot(request: SnapshotRequest, token: Bearer):
        grant = await runtime.authorize(token, request, snapshot_operation(request))
        with store.transaction() as db:
            state = projection_state(db)
            now = clock(state)
            statement, assessment, basis = checked_inputs(db, request, grant, state, now)
            revision = account_revision(db, request.account_id)

        figures = statement.figures(state["policy"])
        term_assessment = None
        if assessment:
            term_assessment = assess_terms(
                request.term_change, figures if assessment is statement else assessment.figures(state["policy"]),
                assessment.records, assessment.cutoff, state["policy"],
            )
            term_assessment["source_versions"] = assessment.versions()
        credit_ids = list(dict.fromkeys(
            event["id"] for event in statement.records if event["kind"] == "credit_issued"
        ))
        return {
            "account_id": request.account_id, "actor_id": grant.actor_id,
            "entities": statement.entities, "as_of": statement.cutoff.isoformat(),
            "clock_at": now.isoformat(), "account_revision": revision,
            "authority_revision": grant.authority_revision,
            "policy_id": state["policy"]["id"], "policy": state["policy"],
            "fixture_id": state["fixture_id"], "anchor_date": state["anchor_date"],
            "records": statement.records, "fx_quotes": list(statement.quotes.values()),
            "figures": figures, "assessment": term_assessment, "basis": basis,
            "credit_allocations": [
                allocation for credit_id in credit_ids
                if (allocation := latest_credit(statement.records, credit_id)) is not None
            ],
            "source_versions": statement.versions(),
        }

    @app.post("/erp/validate")
    async def validate(request: ValidateRequest, token: Bearer):
        grants = {}
        for item in request.snapshots:
            query = item.query
            key = (query.account_id, None if query.entity_ids is None else tuple(query.entity_ids), snapshot_operation(query))
            if key not in grants:
                grants[key] = await runtime.authorize(token, query, key[2])
        with store.transaction() as db:
            state = projection_state(db)
            now = clock(state)
            current = []
            for item in request.snapshots:
                query = item.query
                key = (query.account_id, None if query.entity_ids is None else tuple(query.entity_ids), snapshot_operation(query))
                _, _, basis = checked_inputs(db, query, grants[key], state, now)
                current.append(basis == item.basis)
        return {"clock_at": now.isoformat(), "current": current}

    @app.post("/erp/credit-moves")
    async def move_credit(request: CreditMove, token: Bearer):
        grant = await runtime.authorize(
            token, Scope(account_id=request.account_id, entity_ids=[request.entity_id]), "correct_ledger",
        )
        with store.transaction(write=True) as db:
            now = clock(demo_state(db))
            require_current_grant(db, grant, now)
            row = db.execute("SELECT seq, body FROM events WHERE id = ?", (request.event_id,)).fetchone()
            if row:
                existing = json.loads(row["body"])
                if (
                    existing.get("kind") != "credit_moved"
                    or any(existing.get(key) != getattr(request, key) for key in (
                        "entity_id", "credit_id", "invoice_id", "previous_allocation_id",
                    ))
                    or existing.get("actor_id", grant.actor_id) != grant.actor_id
                ):
                    raise HTTPException(409, "Event ID is already bound to a different correction")
                return {"event_id": request.event_id, "event_revision": row["seq"]}

            records = [
                json.loads(item["body"]) for item in db.execute(
                    """SELECT body FROM events WHERE entity_id = ? AND effective <= ? AND recorded <= ?
                       ORDER BY effective, seq""",
                    (request.entity_id, micros(now), micros(now)),
                )
            ]
            allowed_records = {item["id"]: item for item in records}
            credit = allowed_records.get(request.credit_id, {})
            destination = allowed_records.get(request.invoice_id, {})
            previous = latest_credit(records, request.credit_id)
            if (
                credit.get("kind") != "credit_issued" or destination.get("kind") != "invoice_issued"
                or previous is None or previous["id"] != request.previous_allocation_id
                or previous["invoice_id"] == request.invoice_id
            ):
                raise HTTPException(409, "Correction does not match the current allocation and entity")
            event = Event(
                id=request.event_id, source="erp", kind="credit_moved",
                effective_at=now, recorded_at=now, entity_id=request.entity_id,
                credit_id=request.credit_id, invoice_id=request.invoice_id,
                previous_allocation_id=request.previous_allocation_id,
                from_invoice_id=previous["invoice_id"], actor_id=grant.actor_id,
            )
            revision = append_event(db, event, request.account_id)
        return {"event_id": request.event_id, "event_revision": revision}

    register_proposals(runtime, store)
    return app
