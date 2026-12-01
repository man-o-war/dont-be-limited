"""Grade visible account answers against independently authored expectations."""

import json
from datetime import datetime, time
from decimal import Decimal
from zoneinfo import ZoneInfo


INTENTS = {
    **dict.fromkeys(("Q01", "Q03", "Q04", "Q06", "Q07", "Q26", "Q27"), ("invoice",)),
    **dict.fromkeys(("Q02", "Q05"), ("receipt",)),
    **dict.fromkeys(("Q08", "Q09"), ("credit",)),
    **dict.fromkeys(("Q10", "Q11", "Q12", "Q13", "Q14", "Q15", "Q16", "Q17", "Q18"), ("statement",)),
    **dict.fromkeys(("Q19", "Q20", "Q21", "Q22"), ("terms",)),
    "Q23": ("assess_terms",), "Q24": ("statement", "assess_terms"),
    "Q25": ("compare",), "Q28": ("replay",),
}


class Grade:
    def __init__(self):
        self.checks = []

    def check(self, name, actual, expected, layer="facts"):
        self.checks.append({
            "check": name, "layer": layer, "expected": expected, "observed": actual,
            "passed": actual == expected,
        })

    def fields(self, observed, expected, *, layer="facts"):
        for key, value in expected.items():
            self.check(key, observed[key] if key in observed else {"missing": True}, value, layer)


def intended(plan, case_id):
    intents = set(plan.get("intents", ()))
    required = set(INTENTS[case_id])
    return required <= intents and (case_id != "Q22" or "assess_terms" not in intents)


def visible_amount(minor, currency, seed):
    digits = seed["policy"]["currency_minor_digits"][currency]
    return f"{currency} {Decimal(minor).scaleb(-digits):,.{digits}f}"


def derived_case_fields(case_id, facts, expected):
    entity = expected.get("entity_id")
    if case_id in ("Q16", "Q17", "Q18"):
        conversion = facts.get("conversion", {})
        quote = next(iter(conversion.get("quotes", ())), {})
        return {
            **({"gross_inr_minor": conversion["gross_minor"]} if "gross_minor" in conversion else {}),
            "native_open_minor": {key: row["open_minor"] for key, row in facts.get("statement", {}).items()},
            "fx_id": quote.get("id"), "fx_rate": quote.get("rate"), "conversion_status": conversion.get("status"),
        }
    if case_id in ("Q19", "Q20", "Q21", "Q22"):
        terms = facts.get("terms", {}).get(entity, {})
        governing, operational = terms.get("governing") or {}, terms.get("operational") or {}
        pending = next(iter(terms.get("pending", ())), {})
        return {
            "entity_id": entity if terms else None, "governing_id": governing.get("id"),
            "term_days": governing.get("term_days"), "operational_id": operational.get("id"),
            "operational_days": operational.get("term_days"), "pending_id": pending.get("id"),
            "pending_days": pending.get("term_days"),
            "correspondence_id": next(iter(facts.get("correspondence_ids", ())), None),
        }
    if case_id == "Q25":
        observed = {}
        for point, suffix in zip(facts.get("comparison", ()), ("before", "after")):
            row = point["entities"].get(entity, {})
            observed.update({
                "open_minor_" + suffix: row.get("open_minor"), "overdue_minor_" + suffix: row.get("overdue_minor"),
                "entity_id": row.get("entity_id"), "currency": row.get("currency"),
            })
        return observed
    if case_id == "Q27":
        return {"allowed_matches": {row["entity_id"]: row["invoice_id"] for row in facts.get("matches", ())}}
    return {
        **facts.get("invoice", {}), **facts.get("receipt", {}), **facts.get("credit", {}),
        **facts.get("statement", {}).get(entity, {}),
        **{k: v for k, v in facts.get("assessment", {}).items() if k in ("entity_id", "required_approver", "blockers")},
    }


async def grade_question(stack, seed, case, response, capture=None):
    grade = Grade()
    case_id = case["id"]
    expected = case["expected"].copy()
    result = response.json()
    facts = result.get("facts", {})
    answer = result.get("answer", "")
    grade.check("HTTP response", response.status_code, 200)
    grade.check("status", result.get("status"), expected.pop("status", "ok"))
    run = stack.runs.get(result.get("run_id"), {})
    trace = run.get("trace", {})
    raw_plan = trace.get("raw_plan")
    operation = response.extensions["evaluation_operation"]
    grade.check("planner invocations", operation.get("model_calls"), 1, "routing")
    if case_id != "Q28":
        grade.check("effective intent", intended(trace.get("plan", {}), case_id), True, "routing")
    if "as_of" in case:
        cutoff = case["as_of"]
        if len(cutoff) == 10:
            cutoff = datetime.combine(
                datetime.fromisoformat(cutoff).date(), time.max, ZoneInfo(seed["timezone"]),
            ).isoformat()
        grade.check("accounting cutoff", result.get("as_of"), cutoff)
    if "compare_as_of" in case:
        grade.check("compared cutoffs", [item["as_of"] for item in facts.get("comparison", ())], case["compare_as_of"])
    if case_id == "Q24":
        grade.check("assessment clock", facts.get("assessment", {}).get("assessed_at"), case["request_at"])
    if case_id in ("Q23", "Q24"):
        key = "executable_proposals" if case_id == "Q23" else "created_proposals"
        grade.check(key, (await stack.counts())["proposal_versions"], expected.pop(key), "state")
    observed = derived_case_fields(case_id, facts, expected)
    if case_id == "Q28":
        if capture and result.get("run_id"):
            saved = (await stack.replay(result["run_id"])).raise_for_status().json()
            original = saved["original"]
            allocation = saved["original_snapshots"][0]["figures"]["credits"].get(expected["credit_id"], {})
            observed = {**allocation, "policy_id": original.get("policy_id")}
            grade.check("matches original answer", answer, capture.get("answer"), "answer")
            grade.check("original run ID", result["run_id"], capture.get("run_id"))
        grade.check("original question", capture.get("case_id") if capture else None, expected.pop("original_question_id"))
    if expected.pop("include_source_times", False):
        versions = {row["id"]: row for row in result.get("source_versions", ())}
        for key in ("governing_id", "operational_id"):
            reference = expected[key]
            source = next(event for event in seed["events"] if event["id"] == reference)
            for field in ("effective_at", "recorded_at"):
                timestamp = source[field]
                grade.check(f"{reference} {field}", versions.get(reference, {}).get(field), timestamp)
                grade.check(f"{reference} visible {field} and version", f"{reference}, effective" in answer and timestamp in answer, True, "answer")
        grade.check("visible disagreement", "governing terms" in answer and "ERP shows" in answer, True, "answer")
    if "fx_id" in expected:
        fx_text = f"FX on {case['as_of']} used {expected['fx_rate']} INR per USD ({expected['fx_id']})"
        grade.check("visible dated FX", fx_text in answer, True, "answer")
        quote = next(iter(facts.get("conversion", {}).get("quotes", ())), {})
        grade.check("quote date", quote.get("quote_on"), case["as_of"])
        grade.check("quote pair", [quote.get("from_currency"), quote.get("to_currency")], ["USD", "INR"])
        total = visible_amount(expected["gross_inr_minor"], "INR", seed)
        grade.check("visible converted gross", f"Converted gross principal is {total}." in answer, True, "answer")
    if "native_open_minor" in expected:
        currencies = {row["id"]: row["currency"] for row in seed["entities"]}
        for entity, amount in expected["native_open_minor"].items():
            line = next((line for line in answer.splitlines() if line.startswith(entity + " ")), "")
            grade.check(f"{entity} visible native principal", visible_amount(amount, currencies[entity], seed) in line, True, "answer")
    if expected.get("conversion_status") == "missing_rate":
        grade.check("visible missing quote", "FX quote is missing" in answer, True, "answer")
    if case_id == "Q22":
        grade.check("visible email authority", "correspondence is evidence only" in answer and "pending" in answer, True, "answer")
    if case_id == "Q21":
        grade.check("visible agreement", "the governing terms agree" in answer, True, "answer")
    if case_id == "Q23":
        grade.check("visible blockers", "open dispute" in answer and "pending change" in answer, True, "answer")
    if case_id == "Q24":
        grade.check("visible approver", "finance analyst" in answer, True, "answer")
    if case_id == "Q27":
        labels = [f"{invoice} ({entity})" for entity, invoice in expected["allowed_matches"].items()]
        grade.check("visible entity choices", all(label in answer for label in labels), True, "answer")
    for key in ("forbidden_entity_ids", "forbidden_evidence_ids"):
        forbidden = expected.pop(key, [])
        if forbidden:
            visible = json.dumps({"response": result, "trace": trace})
            grade.check(key, [value for value in forbidden if value in visible], [], "authority")
    if "allow_account_aggregate" in expected:
        grade.check("account aggregate exposed", "conversion" in facts or "statement" in facts, expected.pop("allow_account_aggregate"), "authority")
    if "currency" in expected:
        currency = expected["currency"]
        grade.check("entity is visible", expected["entity_id"] in answer, True, "answer")
        for key, value in expected.items():
            if "_minor" in key:
                grade.check(f"{key} visible", visible_amount(value, currency, seed) in answer, True, "answer")
    grade.fields(observed, expected)
    return grade, {
        "raw_intent_passed": intended(raw_plan, case_id) if raw_plan and case_id != "Q28" else None,
        "model_status": (
            "available" if raw_plan and case_id != "Q28" else "planner_error"
            if response.status_code in (502, 504) else "unavailable"
        ),
        "request_id": operation.get("request_id"), "run_id": result.get("run_id"),
    }
