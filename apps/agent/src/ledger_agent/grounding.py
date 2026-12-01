"""Ground unambiguous read routes and references before calling ledger tools."""

import re

from .planner import ACCOUNTING_DATE, PROPOSAL_COMMAND, TERM_REQUEST, QuestionPlan


INVOICE_REF = re.compile(r"\binvoice\s*(?:(?:no\.?|number)\s*|#\s*)?(?P<ref>(?=[\w-]*\d)[\w-]+)\b", re.I)
RECORD_REF = re.compile(r"\b[a-z][a-z0-9_-]*\d[a-z0-9_-]*\b", re.I)
BALANCE = re.compile(
    r"\b(?:balances?|owed?|outstanding|overdue|principal|gross (?:amount|total)|interest|statement|collect(?:ible)?)\b",
    re.I,
)
REMAINING = re.compile(r"\b(?:remained|remaining)\b", re.I)
RECEIPT = re.compile(r"\b(?:advance|receipts?|overpayment|unapplied|left\s*over)\b", re.I)
ALLOCATION = re.compile(r"\b(?:where|which invoice)\b.*\b(?:applied|allocated|carried)\b", re.I)
TERMS = re.compile(r"\b(?:terms|amendments?|contracts?)\b", re.I)
TERMS_ACTION = re.compile(r"\b(?:propose|proposal|request|apply|approve|draft|move|switch|change|extend)\b", re.I)
TERMS_READ = re.compile(
    r"\b(?:govern(?:ed|ing)?|in force|disagree|match)\b|"
    r"^\s*(?:does|did|has)\b.*\b(?:email|correspondence)\b.*\b(?:effective|change|approve)\b",
    re.I,
)
COMPARISON = re.compile(r"\bcompare\b|\bbefore\b.*\bafter\b", re.I)
REPLAY = re.compile(
    r"\breplay\b|\bexplain\b.*\b(?:statement|answer|response|run)\b.*\b(?:received|gave|saved|previous|earlier|prior)\b",
    re.I,
)
CURRENCY = re.compile(r"\b(?i:in|to|into)\s+([A-Z]{3})\b")
ALL_ENTITIES = re.compile(r"\b(?:both|all)\s+(?:billing\s+)?entities\b", re.I)
CONTINUATION = re.compile(r"^\s*(?:and\s+after|what about|how about)\b", re.I)
PRIOR_PAYMENT = re.compile(r"\b(?:that|same)\s+(?:payment|receipt|advance)\b", re.I)


def ground_route(plan: QuestionPlan, question: str, hints: dict) -> None:
    """Use literal cues to repair omissions and keep advisory requests separate from reads."""
    invoice = INVOICE_REF.search(question)
    identifiers = set(RECORD_REF.findall(question))
    terms_question = bool(TERMS.search(question))
    terms_action = (terms_question or bool(TERM_REQUEST.search(question))) and (
        PROPOSAL_COMMAND.match(question) or TERMS_ACTION.search(question)
    )
    if REPLAY.search(question):
        plan.intents = ["replay"]
    elif COMPARISON.search(question) and len(set(ACCOUNTING_DATE.findall(question))) == 2:
        plan.intents = ["compare"]
    elif terms_action and not TERMS_READ.search(question):
        plan.intents = [*(["statement"] if BALANCE.search(question) else []), "assess_terms"]
    elif terms_question:
        plan.intents = [*(["statement"] if BALANCE.search(question) else []), "terms"]
    elif invoice:
        plan.intents = ["invoice"]
        plan.invoice_ref = invoice["ref"]
    elif ALLOCATION.search(question) and (hints.get("credit_id") or identifiers):
        plan.intents = ["credit"]
        if len(identifiers) == 1:
            plan.credit_id = next(iter(identifiers))
        elif not identifiers:
            plan.credit_id = hints["credit_id"]
    elif CONTINUATION.search(question) and hints.get("invoice_ref"):
        plan.intents = ["invoice"]
        plan.invoice_ref = hints["invoice_ref"]
    elif RECEIPT.search(question) and not BALANCE.search(question):
        plan.intents = ["receipt"]
        if hints.get("receipt_id") and PRIOR_PAYMENT.search(question):
            plan.receipt_id = hints["receipt_id"]
    elif BALANCE.search(question) or (identifiers and REMAINING.search(question)):
        plan.intents = ["statement"]
        if len(identifiers) == 1:
            plan.invoice_ref = next(iter(identifiers))
    else:
        plan.intents = [intent for intent in plan.intents if intent != "assess_terms"]
        return
    plan.clarification = None
    if invoice and "invoice" not in plan.intents and "terms" in plan.intents:
        plan.intents.append("invoice")
        plan.invoice_ref = invoice["ref"]
    if (currency := CURRENCY.search(question)) and "statement" in plan.intents:
        plan.reporting_currency = currency[1]


def ground_scoped_record(plan: QuestionPlan, question: str, figures: dict) -> None:
    """Resolve a bare identifier against the authorized snapshot."""
    identifiers = {match.casefold() for match in RECORD_REF.findall(question)}
    if plan.intents == ["statement"] and plan.invoice_ref and plan.invoice_ref.casefold() in identifiers:
        if any(key.casefold() == plan.invoice_ref.casefold() for key in figures["invoices"]):
            plan.intents = ["invoice"]
    if plan.intents == ["credit"] and ALLOCATION.search(question):
        for group, intent, attr in (
            ("credits", "credit", "credit_id"), ("receipts", "receipt", "receipt_id"),
        ):
            matches = [key for key in figures[group] if key.casefold() in identifiers]
            if len(matches) == 1:
                plan.intents = [intent]
                setattr(plan, attr, matches[0])
                break
            if len(matches) > 1:
                break
