import json
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from hashlib import sha256
from zoneinfo import ZoneInfo

from fastapi import HTTPException

from ledger_contracts.models import SnapshotRequest
from ledger_contracts.store import encode, micros

from .projection import APPROVED_TERMS, project, source_version
from .state import require_current_grant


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


@dataclass
class ProjectionInputs:
    cutoff: datetime
    entities: list[dict]
    records: list[dict]
    dispute_history: list[dict]
    scheduled: list[dict]
    quotes: dict[str, dict]
    reporting_currency: str
    next_effective_at: datetime | None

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
    future_times = []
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
        if row["effective"] > cutoff_us:
            pending = json.loads(row["body"])
            future_times.append(datetime.fromisoformat(pending["effective_at"]))
            if visible and row["kind"] in APPROVED_TERMS:
                scheduled.append(pending)
        elif visible:
            records.append(json.loads(row["body"]))
    currencies = {entity["currency"] for entity in entities} - {report_currency}
    quotes = {}
    if currencies:
        for row in db.execute(
            """SELECT body, effective FROM events WHERE kind = 'fx_rate' AND recorded <= ?
               ORDER BY effective, seq""",
            (cutoff_us,),
        ):
            quote = json.loads(row["body"])
            if (
                quote["from_currency"] in currencies and quote["to_currency"] == report_currency
                and quote["quote_on"] == cutoff.date().isoformat()
            ):
                if row["effective"] <= cutoff_us:
                    quotes[quote["from_currency"]] = quote
                else:
                    future_times.append(datetime.fromisoformat(quote["effective_at"]))
    return ProjectionInputs(
        cutoff, entities, records, disputes, scheduled, quotes, report_currency,
        min(future_times, default=None),
    )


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
