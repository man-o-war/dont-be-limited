from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from itertools import pairwise


DAY = timedelta(days=1)
TERMS_CHANGE = "term_change_executed"
APPROVED_TERMS = {"amendment_approved", TERMS_CHANGE}
OPERATIONAL_TERMS = {"operational_terms", TERMS_CHANGE}


def event_day(record, zone):
    return datetime.fromisoformat(record["effective_at"]).astimezone(zone).date()


def by_kind(records, kind):
    return {record["id"]: record for record in records if record["kind"] == kind}


def open_disputes(records):
    closed = {record["dispute_id"] for record in records if record["kind"] == "dispute_closed"}
    return [record for key, record in by_kind(records, "dispute_opened").items() if key not in closed]


def suspension_changes(records, zone, scope):
    closing_days = {
        record["dispute_id"]: event_day(record, zone)
        for record in records if record["kind"] == "dispute_closed"
    }
    changes = defaultdict(Counter)
    for dispute_id, record in by_kind(records, "dispute_opened").items():
        key = "*" if scope == "account" else record["entity_id"]
        changes[key][event_day(record, zone)] += 1
        if dispute_id in closing_days:
            changes[key][closing_days[dispute_id]] -= 1
    return changes


def accrued_interest(balance_changes, suspensions, first_close, end, daily_rate):
    if first_close >= end:
        return 0
    principal = sum(amount for day, amount in balance_changes.items() if day < first_close)
    suspended = sum(amount for day, amount in suspensions.items() if day < first_close)
    boundaries = sorted({first_close, end} | {
        day for day in balance_changes.keys() | suspensions.keys() if first_close <= day < end
    })
    principal_days = 0
    for left, right in pairwise(boundaries):
        principal += balance_changes[left]
        suspended += suspensions[left]
        if suspended == 0:
            principal_days += max(principal, 0) * (right - left).days
    return round_minor(principal_days * daily_rate)


def round_minor(value):
    return int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def convert_minor(amount, source_currency, target_currency, policy, quotes):
    if source_currency == target_currency:
        return amount
    if source_currency not in quotes:
        return None
    digits = policy["currency_minor_digits"]
    rate = Decimal(quotes[source_currency]["rate"])
    return round_minor((Decimal(amount).scaleb(-digits[source_currency]) * rate).scaleb(digits[target_currency]))


def source_version(record):
    return {key: record[key] for key in ("id", "source", "kind", "effective_at", "recorded_at", "entity_id") if key in record}


def terms_for(entity_id, records, scheduled, cutoff):
    applicable = [event for event in records if event.get("entity_id") == entity_id]
    approved = [event for event in applicable if event["kind"] in APPROVED_TERMS]
    contractual = approved or [event for event in applicable if event["kind"] == "base_terms"]
    governing = contractual[-1] if contractual else None
    operational = next((event for event in reversed(applicable) if event["kind"] in OPERATIONAL_TERMS), None)
    tied = governing is not None and any(
        datetime.fromisoformat(event["effective_at"]) == datetime.fromisoformat(governing["effective_at"])
        and event["term_days"] != governing["term_days"]
        for event in contractual[:-1]
    )
    disagree = governing is not None and operational is not None and governing["term_days"] != operational["term_days"]
    withdrawn = {event["amendment_id"] for event in applicable if event["kind"] == "amendment_withdrawn"}
    pending = [
        event for event in applicable
        if event["kind"] == "amendment_pending" and event["id"] not in withdrawn
    ]
    future = [
        event for event in scheduled
        if event.get("entity_id") == entity_id and event["kind"] in APPROVED_TERMS
        and datetime.fromisoformat(event["effective_at"]) > cutoff
    ]
    return {
        "governing": governing if not tied else None,
        "operational": operational,
        "pending": pending,
        "future": future,
        "conflict": "ambiguous_amendments" if tied else "operational_disagreement" if disagree else None,
        "conflicting_amendments": [
            event for event in contractual
            if tied and datetime.fromisoformat(event["effective_at"]) == datetime.fromisoformat(governing["effective_at"])
        ],
    }


def project(entities, records, dispute_history, scheduled, quotes, report_currency, cutoff, policy):
    zone = cutoff.tzinfo
    currency = {entity["id"]: entity["currency"] for entity in entities}
    invoices = by_kind(records, "invoice_issued")
    receipts = by_kind(records, "receipt_posted")
    credits = by_kind(records, "credit_issued")
    balance_changes = defaultdict(Counter)
    receipt_applied = Counter()
    invoice_paid = Counter()
    invoice_receipts = defaultdict(list)
    active_credits = {}
    for record in records:
        kind = record["kind"]
        day = event_day(record, zone)
        if kind == "invoice_issued":
            balance_changes[record["id"]][day] += record["amount_minor"]
        elif kind == "receipt_allocated":
            receipt_id, invoice_id, amount = record["receipt_id"], record["invoice_id"], record["amount_minor"]
            if receipt_id in receipts and invoice_id in invoices:
                balance_changes[invoice_id][day] -= amount
                receipt_applied[receipt_id] += amount
                invoice_paid[invoice_id] += amount
                invoice_receipts[invoice_id].append(receipt_id)
        elif kind in {"credit_allocated", "credit_moved"}:
            credit_id, invoice_id = record["credit_id"], record["invoice_id"]
            if credit_id in credits and invoice_id in invoices:
                amount = credits[credit_id]["amount_minor"]
                if credit_id in active_credits:
                    balance_changes[active_credits[credit_id]["invoice_id"]][day] += amount
                balance_changes[invoice_id][day] -= amount
                active_credits[credit_id] = record

    disputed = Counter()
    disputes = open_disputes(records)
    for record in disputes:
        disputed[record["invoice_id"]] += record["amount_minor"]
    scope = policy["interest_suspension_scope"]
    suspensions = suspension_changes(dispute_history, zone, scope)
    daily_rate = Decimal(policy["annual_interest_rate"]) / policy["day_count"]
    end = cutoff.date() + DAY if cutoff.time() == time.max else cutoff.date()
    totals = defaultdict(Counter)
    invoice_rows = {}
    for invoice_id, record in invoices.items():
        entity = record["entity_id"]
        changes = balance_changes[invoice_id]
        balance = max(0, sum(changes.values()))
        disputed_amount = min(balance, disputed[invoice_id])
        due = date.fromisoformat(record["due_on"])
        row = {
            "open_minor": balance, "disputed_minor": disputed_amount,
            "collectible_minor": balance - disputed_amount,
            "overdue_minor": balance if due < cutoff.date() else 0,
            "interest_minor": accrued_interest(
                changes, suspensions["*" if scope == "account" else entity],
                max(due + DAY, event_day(record, zone)), end, daily_rate,
            ),
        }
        totals[entity].update(row)
        invoice_rows[invoice_id] = {
            **row, "invoice_id": invoice_id, "entity_id": entity, "currency": currency[entity],
            "display_number": record["display_number"], "due_on": record["due_on"],
            "receipt_allocated_minor": invoice_paid[invoice_id],
            "receipt_ids": list(dict.fromkeys(invoice_receipts[invoice_id])),
        }

    receipt_rows = {}
    for receipt_id, record in receipts.items():
        entity = record["entity_id"]
        unapplied = record["amount_minor"] - receipt_applied[receipt_id]
        totals[entity]["unapplied_minor"] += unapplied
        receipt_rows[receipt_id] = {
            "receipt_id": receipt_id, "entity_id": entity, "currency": currency[entity],
            "unapplied_minor": unapplied, "amount_minor": record["amount_minor"],
        }

    credit_rows = {}
    for credit_id, allocation in active_credits.items():
        entity = allocation["entity_id"]
        credit_rows[credit_id] = {
            "credit_id": credit_id, "entity_id": entity, "currency": currency[entity],
            "invoice_id": allocation["invoice_id"], "allocation_id": allocation["id"],
            "amount_minor": credits[credit_id]["amount_minor"], "effective_at": allocation["effective_at"],
        }

    entity_rows = {}
    converted = []
    for entity, native_currency in currency.items():
        row = {
            name: totals[entity][name] for name in (
                "open_minor", "disputed_minor", "collectible_minor", "overdue_minor", "interest_minor", "unapplied_minor",
            )
        }
        suspended = bool(open_disputes(dispute_history)) if scope == "account" else any(
            record["entity_id"] == entity for record in disputes
        )
        entity_rows[entity] = {
            **row, "entity_id": entity, "currency": native_currency, "interest_suspended": suspended,
        }
        converted.append(convert_minor(row["open_minor"], native_currency, report_currency, policy, quotes))

    gross = None if None in converted else sum(converted)
    return {
        "entities": entity_rows, "invoices": invoice_rows, "receipts": receipt_rows, "credits": credit_rows,
        "terms": {key: terms_for(key, records, scheduled, cutoff) for key in currency},
        "conversion": {
            "currency": report_currency, "gross_minor": gross,
            "status": "missing_rate" if gross is None else "ok", "quotes": list(quotes.values()),
        },
    }


def assess_terms(change, snapshot, records, cutoff, policy):
    entity = change.entity_id
    start = change.terms_start_on or cutoff.date() + DAY
    terms = snapshot["terms"][entity]
    row = snapshot["entities"][entity]
    conversion = snapshot["conversion"]
    limit = next((
        item for item in reversed(records)
        if item["kind"] == "limit_set" and item.get("entity_id") == entity
    ), None)
    blockers = []
    if any(item["entity_id"] == entity for item in open_disputes(records)):
        blockers.append("open_dispute")
    if terms["pending"]:
        blockers.append("pending_change")
    if terms["conflict"] or any(
        event_day(event, cutoff.tzinfo) == start and event["term_days"] != change.term_days
        for event in terms["future"]
    ):
        blockers.append("terms_conflict")
    elif terms["governing"] is None:
        blockers.append("missing_governing_terms")
    if start <= cutoff.date():
        blockers.append("start_date_not_prospective")
    exposure = convert_minor(
        row["open_minor"], row["currency"], conversion["currency"], policy,
        {quote["from_currency"]: quote for quote in conversion["quotes"]},
    )
    if exposure is None:
        blockers.append("missing_rate")
    if limit is None or limit["currency"] != conversion["currency"]:
        blockers.append("missing_credit_limit")
    elif exposure is not None and exposure > limit["amount_minor"]:
        blockers.append("credit_limit")
    approver = None
    if not blockers:
        approver = "analyst" if exposure <= policy["analyst_max_exposure_minor"] else "controller"
    return {
        "entity_id": entity, "term_days": change.term_days, "terms_start_on": start.isoformat(),
        "assessed_at": cutoff.isoformat(), "status": "blocked" if blockers else "eligible",
        "blockers": blockers, "required_approver": approver,
        "exposure_minor": exposure, "currency": conversion["currency"],
        "open_minor": row["open_minor"], "overdue_minor": row["overdue_minor"],
        "native_currency": row["currency"],
        "terms": terms, "limit_id": limit["id"] if limit else None,
    }
