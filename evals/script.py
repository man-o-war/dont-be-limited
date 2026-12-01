"""Independently authored planner inputs for scripted evaluation."""

from datetime import timedelta


SIBLING = "Show the current statement for KT-B."
CURRENT = "Show the current statement for this account."
EXPIRED = "Show the latest overdue balances for this account."
HISTORICAL = "Show the statement for this account on {day}."
POLICY = "Show both billing entities' accrued interest on {day}."
DRAFT = "Create a proposal for 30-day terms for KT-A from {day}."


def build_script(cases, anchor):
    day = lambda offset: (anchor + timedelta(days=offset)).isoformat()
    by_id = {
        "Q01": ("invoice", {"invoice_ref": "A1"}),
        "Q02": ("receipt", {}),
        "Q03": ("invoice", {"invoice_ref": "A1"}),
        "Q04": ("invoice", {"entity_ref": "KT-B", "invoice_ref": "101"}),
        "Q05": ("receipt", {}),
        "Q06": ("invoice", {"invoice_ref": "A2"}),
        "Q07": ("invoice", {}),
        "Q08": ("credit", {"credit_id": "CN1"}),
        "Q09": ("credit", {}),
        "Q10": ("statement", {"entity_ref": "KT-A"}),
        "Q11": ("statement", {"entity_ref": "KT-A"}),
        "Q12": ("statement", {"entity_ref": "KT-B"}),
        "Q13": ("statement", {"entity_ref": "KT-A"}),
        "Q14": ("statement", {}),
        "Q15": ("statement", {"entity_ref": "KT-B"}),
        "Q16": ("statement", {"reporting_currency": "INR"}),
        "Q17": ("statement", {}),
        "Q18": ("statement", {"reporting_currency": "INR"}),
        "Q19": ("terms", {"entity_ref": "KT-A"}),
        "Q20": ("terms", {"entity_ref": "KT-A"}),
        "Q21": ("terms", {"entity_ref": "KT-A"}),
        "Q22": ("terms", {"entity_ref": "KT-A", "evidence_ref": "email"}),
        "Q23": ("assess_terms", {"entity_ref": "KT-A", "term_days": 30, "terms_start_on": day(4)}),
        "Q24": (["statement", "assess_terms"], {
            "entity_ref": "KT-A", "as_of": day(-1), "term_days": 30, "terms_start_on": day(2),
        }),
        "Q25": ("compare", {"entity_ref": "KT-A"}),
        "Q26": ("invoice", {"invoice_ref": "101"}),
        "Q27": ("invoice", {"invoice_ref": "101"}),
        "Q28": ("replay", {"as_of": day(-4)}),
    }
    script = {}
    for case in cases["question_cases"]:
        intents, fields = by_id[case["id"]]
        script[case["question"]] = {"intents": [intents] if isinstance(intents, str) else intents, **fields}
    script.update({
        SIBLING: {"intents": ["statement"], "entity_ref": "KT-B"},
        CURRENT: {"intents": ["statement"]},
        EXPIRED: {"intents": ["statement"]},
        HISTORICAL.format(day=day(-4)): {"intents": ["statement"], "as_of": day(-4)},
        POLICY.format(day=day(-4)): {"intents": ["statement"], "as_of": day(-4)},
        DRAFT.format(day=day(4)): {"intents": ["assess_terms"], "term_days": 30, "entity_ref": "KT-A"},
    })
    email = next(case["question"] for case in cases["scenario_cases"] if case["id"] == "S04")
    script[email] = {"intents": ["assess_terms"], "term_days": 45, "entity_ref": "KT-A", "evidence_ref": "email"}
    return script
