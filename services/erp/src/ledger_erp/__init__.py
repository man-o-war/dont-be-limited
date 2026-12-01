import json
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from hashlib import sha256
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from fastapi import Depends, Header, HTTPException
from pydantic import AwareDatetime

from ledger_contracts.models import (
    AccessContext, AccountRef, CreditMove, Directory, Entity, Event, Grant, RequestModel,
    Scope, SnapshotRequest, ValidateRequest,
)
from ledger_contracts.runtime import Bearer, Runtime, Settings, check_secret
from ledger_contracts.store import DIRECTORY_SQL, EVENTS_SQL, Store, append_event, encode, micros, seed_directory

from .projection import assess_terms, project, source_version


SCHEMA = DIRECTORY_SQL + EVENTS_SQL + """
CREATE TABLE IF NOT EXISTS demo (id INTEGER PRIMARY KEY CHECK (id = 1), body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS policy_versions (
    id TEXT NOT NULL UNIQUE,
    suspension_scope TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);
"""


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


def demo_state(db):
    row = db.execute("SELECT body FROM demo WHERE id = 1").fetchone()
    if row is None:
        raise HTTPException(404, "Demo is not initialized")
    return json.loads(row["body"])


def clock(state):
    return datetime.fromisoformat(state["clock_at"])


def projection_state(db):
    state = demo_state(db)
    version = db.execute(
        "SELECT id, suspension_scope FROM policy_versions ORDER BY rowid DESC LIMIT 1"
    ).fetchone()
    if version:
        state["policy"].update(id=version["id"], interest_suspension_scope=version["suspension_scope"])
    return state


def active_territory(db, account_id, now):
    row = db.execute(
        """SELECT body FROM events WHERE kind = 'territory_set' AND account_id = ?
           AND effective <= ? AND recorded <= ? ORDER BY effective DESC, seq DESC LIMIT 1""",
        (account_id, micros(now), micros(now)),
    ).fetchone()
    if row is None:
        raise HTTPException(403, "Operation denied")
    return Event.model_validate_json(row["body"])


def require_current_grant(db, grant: Grant, now: datetime):
    if grant.expires_at is not None and grant.expires_at <= now:
        raise HTTPException(403, "Operation denied")
    territory = active_territory(db, grant.account_id, now)
    if grant.authority_revision != territory.id:
        raise HTTPException(409, "Authority changed during the request")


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
        if event.recorded_at > now:
            raise HTTPException(422, "Event is not yet recorded on the demo clock")
        revisions[event.id] = append_event(db, event, event_account(db, event))
    return revisions


def read_cutoff(as_of: str | None, now: datetime, zone: ZoneInfo) -> datetime:
    if as_of in (None, "today", "now"):
        return now.astimezone(zone)
    if as_of == "yesterday":
        as_of = (now.astimezone(zone).date() - timedelta(days=1)).isoformat()
    try:
        if len(as_of) == 10:
            day = datetime.strptime(as_of, "%Y-%m-%d").date()
            result = datetime.combine(day + timedelta(days=1), time.min, zone) - timedelta(microseconds=1)
        else:
            result = datetime.fromisoformat(as_of)
            if result.tzinfo is None:
                raise ValueError
    except (ValueError, OverflowError) as exc:
        raise HTTPException(422, "Use a date or a timezone-aware timestamp") from exc
    if result > now:
        raise HTTPException(422, "Accounting cutoff is after the demo clock")
    return result.astimezone(zone)


def latest_credit(records, credit_id):
    return next((
        row for row in reversed(records)
        if row.get("credit_id") == credit_id and row["kind"] in {"credit_allocated", "credit_moved"}
    ), None)


@dataclass
class ProjectionInputs:
    cutoff: datetime
    entities: list[dict]
    records: list[dict]
    dispute_history: list[dict]
    scheduled: list[dict]
    quotes: dict[str, dict]
    reporting_currency: str

    def versions(self):
        return [source_version(event) for event in [*self.records, *self.scheduled, *self.quotes.values()]]

    def fingerprint_inputs(self):
        return {
            "business_date": self.cutoff.date().isoformat(),
            "through_close": self.cutoff.time() == time.max,
            "currency": self.reporting_currency,
            "records": [event["id"] for event in self.records],
            "disputes": [event["id"] for event in self.dispute_history],
            "scheduled": [event["id"] for event in self.scheduled],
            "quotes": [event["id"] for event in self.quotes.values()],
        }

    def figures(self, policy):
        return project(
            self.entities, self.records, self.dispute_history, self.scheduled, self.quotes,
            self.reporting_currency, self.cutoff, policy,
        )


def projection_inputs(db, account_id, entity_ids, cutoff, report_currency, policy):
    if report_currency not in policy["currency_minor_digits"]:
        raise HTTPException(422, "Unsupported reporting currency")
    placeholders = ",".join("?" for _ in entity_ids)
    entities = [
        dict(row) for row in db.execute(
            f"SELECT id, account_id, currency FROM entities WHERE id IN ({placeholders}) ORDER BY id",
            entity_ids,
        )
    ]
    records, scheduled, disputes = [], [], []
    cutoff_us = micros(cutoff)
    account_suspension = policy["interest_suspension_scope"] == "account"
    for row in db.execute(
        f"""SELECT body, kind, entity_id, effective FROM events
            WHERE account_id = ? AND recorded <= ?
            AND (entity_id IN ({placeholders}) OR kind = 'territory_set'
                 OR (? AND kind IN ('dispute_opened', 'dispute_closed')))
            ORDER BY effective, seq""",
        (account_id, cutoff_us, *entity_ids, account_suspension),
    ):
        visible = row["entity_id"] in entity_ids or row["kind"] == "territory_set"
        if (
            row["effective"] <= cutoff_us and row["kind"] in {"dispute_opened", "dispute_closed"}
            and (account_suspension or visible)
        ):
            disputes.append(json.loads(row["body"]))
        if visible:
            if row["effective"] <= cutoff_us:
                records.append(json.loads(row["body"]))
            elif row["kind"] == "amendment_approved":
                scheduled.append(json.loads(row["body"]))
    currencies = {entity["currency"] for entity in entities} - {report_currency}
    quotes = {}
    if currencies:
        for row in db.execute(
            """SELECT body FROM events WHERE kind = 'fx_rate' AND effective <= ? AND recorded <= ?
               ORDER BY effective, seq""",
            (cutoff_us, cutoff_us),
        ):
            quote = json.loads(row["body"])
            if (
                quote["from_currency"] in currencies and quote["to_currency"] == report_currency
                and quote["quote_on"] == cutoff.date().isoformat()
            ):
                quotes[quote["from_currency"]] = quote
    return ProjectionInputs(cutoff, entities, records, disputes, scheduled, quotes, report_currency)


def checked_inputs(db, request, grant, state, now):
    require_current_grant(db, grant, now)
    zone = ZoneInfo(state["timezone"])
    policy = state["policy"]
    cutoff = read_cutoff(request.as_of, now, zone)
    statement = projection_inputs(
        db, request.account_id, grant.entity_ids, cutoff,
        request.reporting_currency or policy["report_currency"], policy,
    )
    assessment = None
    if request.term_change:
        target = request.term_change.entity_id
        if target not in grant.entity_ids:
            raise HTTPException(403, "Operation denied")
        if request.as_of is None and grant.entity_ids == [target] and statement.reporting_currency == policy["report_currency"]:
            assessment = statement
        else:
            assessment = projection_inputs(
                db, request.account_id, [target], now.astimezone(zone), policy["report_currency"], policy,
            )
    basis = sha256(encode({
        "fixture": state["fixture_id"], "anchor": state["anchor_date"], "policy": policy,
        "actor": grant.actor_id, "role": grant.role, "authority": grant.authority_revision,
        "entities": grant.entity_ids, "query": request.model_dump(mode="json"),
        "statement": statement.fingerprint_inputs(),
        "assessment": assessment.fingerprint_inputs() if assessment else None,
    }).encode()).hexdigest()
    return statement, assessment, basis


def snapshot_operation(request: SnapshotRequest):
    return "assess_terms" if request.term_change else "read"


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
            revision = db.execute(
                "SELECT coalesce(max(seq), 0) FROM events WHERE account_id = ?", (request.account_id,)
            ).fetchone()[0]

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

    return app
