from decimal import Decimal

from .planner import QuestionPlan


BLOCKERS = {
    "open_dispute": "an open dispute",
    "pending_change": "an overlapping pending change",
    "terms_conflict": "unresolved terms disagreement",
    "missing_governing_terms": "governing terms are missing",
    "start_date_not_prospective": "the start date must be prospective",
    "missing_rate": "the dated exchange rate is missing",
    "missing_credit_limit": "the credit limit is missing",
    "credit_limit": "exposure exceeds the credit limit",
}


def money(value, currency, policy):
    digits = policy["currency_minor_digits"][currency]
    return f"{currency} {Decimal(value).scaleb(-digits):,.{digits}f}"


def select_row(rows, reference, *, invoice=False):
    if reference is None:
        if not invoice:
            unapplied = [row for row in rows.values() if row.get("unapplied_minor", 0) > 0]
            if len(unapplied) == 1:
                return unapplied
        return list(rows.values())
    reference = reference.casefold()
    matches = [row for key, row in rows.items() if key.casefold() == reference]
    if matches:
        return matches
    if invoice:
        return [row for row in rows.values() if str(row["display_number"]).casefold() == reference]
    return []


def terms_lines(entity, terms):
    lines = []
    governing = terms["governing"]
    if governing:
        lines.append(
            f"{entity} has {governing['term_days']}-day governing terms "
            f"({governing['id']}, effective {governing['effective_at']}, recorded {governing['recorded_at']})."
        )
    elif terms["conflicting_amendments"]:
        candidates = ", ".join(
            f"{item['term_days']} days ({item['id']}, effective {item['effective_at']}, recorded {item['recorded_at']})"
            for item in terms["conflicting_amendments"]
        )
        lines.append(f"{entity} has equally ranked approved amendments requiring review. {candidates}.")
    else:
        lines.append(f"No governing terms were found for {entity}.")
    operational = terms["operational"]
    if operational:
        lines.append(
            f"ERP shows {operational['term_days']} days ({operational['id']}, "
            f"effective {operational['effective_at']}, recorded {operational['recorded_at']})."
        )
        if governing and not terms["conflict"]:
            lines.append("ERP and the governing terms agree.")
    for item in terms["pending"]:
        lines.append(
            f"{entity} has a pending {item['term_days']}-day change "
            f"from {item['terms_start_on']} ({item['id']})."
        )
    for item in terms["future"]:
        lines.append(
            f"{entity} has an approved {item['term_days']}-day change "
            f"effective {item['effective_at']} ({item['id']})."
        )
    return lines


def render(plan: QuestionPlan, snapshots, excerpts, proposal=None):
    main = snapshots[-1]
    figures = main["figures"]
    policy = main["policy"]
    lines, facts, hints = [], {}, {}
    status = "ok"

    if "compare" in plan.intents:
        facts["comparison"] = [
            {"as_of": result["as_of"], "entities": result["figures"]["entities"]}
            for result in snapshots
        ]
        for point in facts["comparison"]:
            for row in point["entities"].values():
                currency = row["currency"]
                lines.append(
                    f"{row['entity_id']} at {point['as_of']} has {money(row['open_minor'], currency, policy)} open "
                    f"and {money(row['overdue_minor'], currency, policy)} overdue."
                )
    if "statement" in plan.intents:
        facts["statement"] = figures["entities"]
        for row in figures["entities"].values():
            currency = row["currency"]
            detail = ", ".join(
                f"{money(row[key + '_minor'], currency, policy)} {label}" for key, label in (
                    ("open", "open"), ("disputed", "disputed"), ("collectible", "collectible"),
                    ("overdue", "overdue"), ("interest", "accrued interest"), ("unapplied", "unapplied cash"),
                )
            )
            held = " Interest accrual is suspended at this cutoff." if row["interest_suspended"] else ""
            lines.append(f"{row['entity_id']} at {main['as_of']} has {detail}.{held}")
        if plan.reporting_currency:
            fx = figures["conversion"]
            quotes = fx["quotes"]
            facts["conversion"] = fx
            if fx["status"] == "missing_rate":
                lines.append(f"A dated FX quote is missing for the {fx['currency']} total.")
            else:
                lines.append(f"Converted gross principal is {money(fx['gross_minor'], fx['currency'], policy)}.")
            for quote in quotes:
                lines.append(
                    f"FX on {quote['quote_on']} used {quote['rate']} "
                    f"{quote['to_currency']} per {quote['from_currency']} ({quote['id']})."
                )

    for intent, group, reference in (
        ("invoice", "invoices", plan.invoice_ref), ("receipt", "receipts", plan.receipt_id),
        ("credit", "credits", plan.credit_id),
    ):
        if intent not in plan.intents:
            continue
        matches = select_row(figures[group], reference, invoice=intent == "invoice")
        if not matches:
            lines.append(f"No matching {intent} was found in your scope at {main['as_of']}.")
        elif len(matches) > 1:
            status = "clarify_entity" if intent == "invoice" else "clarification"
            key = f"{intent}_id"
            facts["matches"] = [
                {key: row[key], "entity_id": row["entity_id"]} for row in matches
            ]
            choices = ", ".join(f"{row[key]} ({row['entity_id']})" for row in matches)
            lines.append(f"Which {intent} did you mean? {choices}.")
        else:
            row = matches[0]
            currency = row["currency"]
            label = f"{row[intent + '_id']} ({row['entity_id']}, {currency})"
            facts[intent] = row
            hints["entity_ref"] = row["entity_id"]
            if intent == "invoice":
                hints["invoice_ref"] = row["invoice_id"]
                if len(row["receipt_ids"]) == 1:
                    hints["receipt_id"] = row["receipt_ids"][0]
                lines.append(
                    f"{label} at {main['as_of']} has {money(row['open_minor'], currency, policy)} open "
                    f"and {money(row['receipt_allocated_minor'], currency, policy)} in allocated receipts."
                )
            elif intent == "receipt":
                hints["receipt_id"] = row["receipt_id"]
                lines.append(f"{label} has {money(row['unapplied_minor'], currency, policy)} unapplied at {main['as_of']}.")
            else:
                hints["credit_id"] = row["credit_id"]
                lines.append(
                    f"{label} applied {money(row['amount_minor'], currency, policy)} to {row['invoice_id']} "
                    f"as of {main['as_of']} ({row['allocation_id']}, effective {row['effective_at']})."
                )

    if "terms" in plan.intents:
        facts["terms"] = figures["terms"]
        for entity, terms in facts["terms"].items():
            lines.extend(terms_lines(entity, terms))
    if main["assessment"]:
        assessment = main["assessment"]
        facts["assessment"] = assessment
        if status == "ok":
            status = assessment["status"]
        entity = assessment["entity_id"]
        if assessment["blockers"]:
            reasons = ", ".join(BLOCKERS[code] for code in assessment["blockers"])
            lines.append(f"{entity} terms assessment at {assessment['assessed_at']} is blocked by {reasons}.")
        else:
            lines.append(
                f"{entity} is eligible to request {assessment['term_days']}-day terms "
                f"from {assessment['terms_start_on']} as of {assessment['assessed_at']}. "
                f"A finance {assessment['required_approver']} must approve."
            )
        lines.extend(terms_lines(entity, assessment["terms"]))
        if proposal and proposal["status"] == "proposed":
            info = {key: proposal[key] for key in ("proposal_id", "version", "status", "action", "basis")}
            facts["proposal"] = info
            status = "proposed"
            lines.append(f"Draft proposal {info['proposal_id']} v{info['version']} is ready for finance review.")
        else:
            lines.append("This is an eligibility assessment.")

    if plan.evidence_ref or plan.quote_evidence:
        correspondence = [
            event for event in main["records"] if event["kind"] == "correspondence"
            and (not plan.evidence_ref or plan.evidence_ref.casefold() in {"email", "correspondence", event["id"].casefold()})
        ]
        if correspondence:
            facts["correspondence_ids"] = [event["id"] for event in correspondence]
            lines.append("The correspondence is evidence only. Approval requires an authenticated decision.")
    if excerpts:
        facts["excerpts"] = [{"id": doc["id"], "text": doc["text"]} for doc in excerpts if "text" in doc]
        lines.extend(f"Excerpt from {item['id']}: {item['text']}" for item in facts["excerpts"])

    return {"status": status, "answer": "\n".join(lines), "facts": facts}, hints
