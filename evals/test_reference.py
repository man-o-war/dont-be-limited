"""Independent checks of the moving ledger expectations."""

import sys
import unittest
from collections import Counter, namedtuple
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__" and __package__ is None:
    sys.path.insert(0, str(ROOT))

from fixtures import load_relative_json, load_seed

EXPECTED = ROOT / "evals" / "expected.json"
DAY = timedelta(days=1)
Postings = namedtuple(
    "Postings",
    [
        "invoices", "receipts", "credits", "allocations", "disputes", "balances",
        "receipts_by_invoice", "allocated_by_receipt",
    ],
)


def by_id(records):
    return {record["id"]: record for record in records}


class ReferenceLedger:
    """Calculate from raw events and policy, independent of service code."""

    def __init__(self, fixture, extra_events=(), policy_override=None):
        self.zone = ZoneInfo(fixture["timezone"])
        self.entities = by_id(fixture["entities"])
        self.policy = fixture["policy"] | (policy_override or {})
        self.events = sorted(
            (
                {
                    **event,
                    "effective_at": datetime.fromisoformat(event["effective_at"]),
                    "recorded_at": datetime.fromisoformat(event["recorded_at"]),
                }
                for event in [*fixture["events"], *extra_events]
            ),
            key=lambda event: (event["effective_at"], event["recorded_at"]),
        )

    def close(self, day):
        return datetime.combine(day, time.max, self.zone)

    def cutoff(self, as_of):
        if len(as_of) == 10:
            return self.close(date.fromisoformat(as_of))
        return datetime.fromisoformat(as_of).astimezone(self.zone)

    def known(self, cutoff):
        return [event for event in self.events if event["recorded_at"] <= cutoff]

    @staticmethod
    def postings(events):
        invoices = by_id(event for event in events if event["kind"] == "invoice_issued")
        receipts = by_id(event for event in events if event["kind"] == "receipt_posted")
        credits = by_id(event for event in events if event["kind"] == "credit_issued")
        allocations = {}
        receipts_by_invoice = Counter()
        allocated_by_receipt = Counter()
        closed_disputes = set()
        for event in events:
            if event["kind"] == "receipt_allocated":
                receipts_by_invoice[event["invoice_id"]] += event["amount_minor"]
                allocated_by_receipt[event["receipt_id"]] += event["amount_minor"]
            elif event["kind"] in {"credit_allocated", "credit_moved"}:
                allocations[event["credit_id"]] = event
            elif event["kind"] == "dispute_closed":
                closed_disputes.add(event["dispute_id"])

        credits_by_invoice = Counter()
        for credit_id, event in allocations.items():
            credits_by_invoice[event["invoice_id"]] += credits[credit_id]["amount_minor"]

        disputes = [
            event for event in events
            if event["kind"] == "dispute_opened" and event["id"] not in closed_disputes
        ]
        balances = {
            invoice_id: invoice["amount_minor"]
            - receipts_by_invoice[invoice_id]
            - credits_by_invoice[invoice_id]
            for invoice_id, invoice in invoices.items()
        }
        return Postings(
            invoices, receipts, credits, allocations, disputes, balances,
            receipts_by_invoice, allocated_by_receipt,
        )

    def interest(self, known, invoices, cutoff):
        accrued = Counter()
        if not invoices:
            return accrued

        daily_rate = Decimal(self.policy["annual_interest_rate"]) / self.policy["day_count"]
        due_dates = {key: date.fromisoformat(value["due_on"]) for key, value in invoices.items()}
        day = min(due_dates.values()) + DAY
        by_account = self.policy["interest_suspension_scope"] == "account"
        while self.close(day) <= cutoff:
            close = self.close(day)
            daily = self.postings([event for event in known if event["effective_at"] <= close])
            suspended_entities = {dispute["entity_id"] for dispute in daily.disputes}
            suspended_accounts = set()
            if by_account:
                suspended_accounts = {self.entities[key]["account_id"] for key in suspended_entities}
            for invoice_id, invoice in daily.invoices.items():
                entity_id = invoice["entity_id"]
                if day <= due_dates[invoice_id] or entity_id in suspended_entities:
                    continue
                if self.entities[entity_id]["account_id"] not in suspended_accounts:
                    accrued[invoice_id] += daily.balances[invoice_id] * daily_rate
            day += DAY
        return accrued

    def statement(self, as_of, entity_ids):
        cutoff = self.cutoff(as_of)
        known = self.known(cutoff)
        events = [event for event in known if event["effective_at"] <= cutoff]
        postings = self.postings(events)
        interest = self.interest(known, postings.invoices, cutoff)
        disputed_by_invoice = Counter()
        for dispute in postings.disputes:
            disputed_by_invoice[dispute["invoice_id"]] += dispute["amount_minor"]

        entities = {
            key: {
                "currency": self.entities[key]["currency"],
                "open_minor": 0, "disputed_minor": 0, "collectible_minor": 0,
                "overdue_minor": 0, "interest_minor": 0, "unapplied_minor": 0,
            }
            for key in entity_ids
        }
        invoice_facts = {}
        for invoice_id, invoice in postings.invoices.items():
            entity_id = invoice["entity_id"]
            if entity_id not in entities:
                continue
            entity = entities[entity_id]
            balance = postings.balances[invoice_id]
            disputed = min(balance, disputed_by_invoice[invoice_id])
            entity["open_minor"] += balance
            entity["disputed_minor"] += disputed
            entity["collectible_minor"] += balance - disputed
            entity["interest_minor"] += int(round_minor(interest[invoice_id]))
            if cutoff.date() > date.fromisoformat(invoice["due_on"]):
                entity["overdue_minor"] += balance
            invoice_facts[invoice_id] = {
                "entity_id": entity_id, "currency": entity["currency"],
                "open_minor": balance,
                "receipt_allocated_minor": postings.receipts_by_invoice[invoice_id],
            }

        receipt_facts = {}
        for receipt_id, receipt in postings.receipts.items():
            entity_id = receipt["entity_id"]
            if entity_id in entities:
                unapplied = receipt["amount_minor"] - postings.allocated_by_receipt[receipt_id]
                entities[entity_id]["unapplied_minor"] += unapplied
                receipt_facts[receipt_id] = {
                    "entity_id": entity_id, "currency": entities[entity_id]["currency"],
                    "unapplied_minor": unapplied,
                }

        credit_facts = {
            credit_id: {
                "entity_id": event["entity_id"],
                "currency": entities[event["entity_id"]]["currency"],
                "invoice_id": event["invoice_id"], "allocation_id": event["id"],
                "amount_minor": postings.credits[credit_id]["amount_minor"],
                "effective_at": event["effective_at"].isoformat(),
            }
            for credit_id, event in postings.allocations.items()
            if event["entity_id"] in entities
        }
        return {
            "entities": entities, "invoices": invoice_facts,
            "receipts": receipt_facts, "credits": credit_facts,
            **self.convert(entities, events, cutoff.date()),
        }

    def convert(self, entities, events, day):
        target = self.policy["report_currency"]
        digits = self.policy["currency_minor_digits"]
        quotes = {
            event["from_currency"]: event
            for event in events
            if event["kind"] == "fx_rate"
            and event["quote_on"] == day.isoformat()
            and event["to_currency"] == target
        }
        total = 0
        used_quotes = {}
        for entity in entities.values():
            currency = entity["currency"]
            if currency == target:
                total += entity["open_minor"]
                continue
            if currency not in quotes:
                return {"gross_inr_minor": None, "conversion_status": "missing_rate", "quotes": {}}
            quote = quotes[currency]
            used_quotes[currency] = {"fx_id": quote["id"], "fx_rate": quote["rate"]}
            native_major = Decimal(entity["open_minor"]).scaleb(-digits[currency])
            total += int(round_minor((native_major * Decimal(quote["rate"])).scaleb(digits[target])))
        return {"gross_inr_minor": total, "conversion_status": "ok", "quotes": used_quotes}


def round_minor(value):
    return Decimal(value).quantize(Decimal("1"), rounding=ROUND_HALF_UP)


class ReferenceChecks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixture = load_seed()
        cls.anchor_date = date.fromisoformat(cls.fixture["anchor_date"])
        cls.expected = load_relative_json(EXPECTED, cls.anchor_date)
        cls.ledger = ReferenceLedger(cls.fixture)
        cls.questions = by_id(cls.expected["question_cases"])
        cls.scenarios = by_id(cls.expected["scenario_cases"])

    def assert_fields(self, actual, expected, keys):
        self.assertEqual({key: actual[key] for key in keys}, {key: expected[key] for key in keys})

    def test_default_anchor_is_current_utc_date(self):
        before = datetime.now(UTC).date()
        seed = load_seed()
        after = datetime.now(UTC).date()
        self.assertIn(date.fromisoformat(seed["anchor_date"]), {before, after})
        self.assertEqual(seed["default_request_at"], f"{seed['anchor_date']}T13:00:00+05:30")

    def test_pinned_anchor_shifts_dates_across_year_boundary(self):
        anchor = date(2030, 1, 2)
        seed = load_seed(anchor)
        self.assertEqual(seed, load_seed(anchor))
        self.assertEqual(by_id(seed["events"])["A1"]["effective_at"], "2029-12-10T09:00:00+05:30")
        case = by_id(load_relative_json(EXPECTED, anchor)["question_cases"])["Q10"]
        self.assertEqual(case["as_of"], "2029-12-29")
        self.assertIn(case["as_of"], case["question"])
        statement = ReferenceLedger(seed).statement(case["as_of"], ["KT-A"])
        self.assertEqual(statement["entities"]["KT-A"]["interest_minor"], 5600)

    def test_fixture_versions_and_case_ids(self):
        self.assertEqual(self.expected["fixture_id"], self.fixture["fixture_id"])
        self.assertEqual(self.expected["policy_id"], self.fixture["policy"]["id"])
        self.assertEqual(list(self.questions), [f"Q{i:02}" for i in range(1, 29)])
        self.assertEqual(list(self.scenarios), [f"S{i:02}" for i in range(1, 12)])
        self.assertEqual(len(by_id(self.fixture["events"])), len(self.fixture["events"]))

    def test_case_clocks_and_session_references(self):
        sessions = by_id(self.fixture["sessions"])
        events = by_id(self.fixture["events"])
        for case in [*self.questions.values(), *self.scenarios.values()]:
            with self.subTest(case=case["id"]):
                request_at = self.ledger.cutoff(case.get("request_at", self.fixture["default_request_at"]))
                session_id = case.get("session_id", self.expected["default_session_id"])
                self.assertIn(session_id, sessions)
                cutoffs = case.get("compare_as_of", [])
                if "as_of" in case:
                    cutoffs = [*cutoffs, case["as_of"]]
                for as_of in cutoffs:
                    self.assertLessEqual(self.ledger.cutoff(as_of), request_at)
                if "publish_event_id" in case:
                    recorded = self.ledger.cutoff(events[case["publish_event_id"]]["recorded_at"])
                    self.assertLess(request_at, recorded)
                    self.assertLessEqual(recorded, self.ledger.cutoff(case["resume_at"]))
                if "after_question_id" in case:
                    prior = self.questions[case["after_question_id"]]
                    prior_clock = prior.get("request_at", self.fixture["default_request_at"])
                    self.assertLessEqual(self.ledger.cutoff(prior_clock), request_at)

    def test_statement_checkpoints(self):
        for checkpoint in self.expected["statement_checkpoints"]:
            with self.subTest(as_of=checkpoint["as_of"]):
                result = self.ledger.statement(checkpoint["as_of"], checkpoint["entities"])
                for entity_id, facts in checkpoint["entities"].items():
                    self.assert_fields(result["entities"][entity_id], facts, facts.keys())
                self.assert_fields(result, checkpoint, ["gross_inr_minor"])
                self.assert_fields(result["quotes"]["USD"], checkpoint, ["fx_id", "fx_rate"])

    def test_numeric_question_expectations(self):
        for case in self.questions.values():
            expected = case["expected"]
            if "as_of" not in case:
                continue
            with self.subTest(case=case["id"]):
                if "native_open_minor" in expected:
                    result = self.ledger.statement(case["as_of"], expected["native_open_minor"])
                    native = {key: entity["open_minor"] for key, entity in result["entities"].items()}
                    self.assertEqual(native, expected["native_open_minor"])
                    self.assert_fields(result, expected, ["gross_inr_minor"])
                    if "fx_id" in expected:
                        self.assert_fields(result["quotes"]["USD"], expected, ["fx_id", "fx_rate"])
                    else:
                        self.assert_fields(result, expected, ["conversion_status"])
                    continue

                fields = [
                    key for key in expected
                    if key.endswith("_minor") or key in {
                        "allocation_id", "currency", "effective_at",
                    }
                ]
                if not fields:
                    continue
                entity_id = expected["entity_id"]
                result = self.ledger.statement(case["as_of"], [entity_id])
                facts = result["entities"][entity_id]
                for key, group in (("credit_id", "credits"), ("invoice_id", "invoices"), ("receipt_id", "receipts")):
                    if key in expected:
                        facts = result[group][expected[key]]
                        break
                if "credit_id" in expected:
                    fields.append("invoice_id")
                self.assert_fields(facts, expected, fields)

    def test_intraday_credit_move(self):
        case = self.questions["Q25"]
        entity_id = case["expected"]["entity_id"]
        for label, as_of in zip(("before", "after"), case["compare_as_of"], strict=True):
            result = self.ledger.statement(as_of, [entity_id])["entities"][entity_id]
            for metric in ("open_minor", "overdue_minor"):
                with self.subTest(label=label, metric=metric):
                    self.assertEqual(result[metric], case["expected"][f"{metric}_{label}"])

    def test_entity_interest_variant(self):
        case = self.scenarios["S11"]
        expected = case["expected"]
        variant = ReferenceLedger(self.fixture, policy_override=case["policy_override"])
        for ledger, key in (
            (self.ledger, "original_interest_minor_by_entity"), (variant, "interest_minor_by_entity")
        ):
            statement = ledger.statement(case["as_of"], expected[key])
            actual = {entity_id: facts["interest_minor"] for entity_id, facts in statement["entities"].items()}
            self.assertEqual(actual, expected[key])

    def test_approval_threshold_scenario_exposure_inputs(self):
        case = self.scenarios["S08"]
        entity = case["target_entity_id"]
        baseline = self.ledger.statement(case["request_at"], [entity])
        variant = ReferenceLedger(self.fixture, extra_events=[case["event"]])
        above = variant.statement(case["resume_at"], [entity])
        self.assertEqual(baseline["gross_inr_minor"], case["expected"]["boundary_exposure_minor"])
        self.assertEqual(above["gross_inr_minor"], case["expected"]["above_boundary_exposure_minor"])

    def test_recorded_and_effective_cutoffs_both_apply(self):
        effective_date = self.anchor_date - 4 * DAY
        recorded_date = self.anchor_date - DAY
        late_invoice = {
            "id": "LATE", "kind": "invoice_issued", "entity_id": "KT-A",
            "amount_minor": 10000, "due_on": (self.anchor_date + 17 * DAY).isoformat(),
            "effective_at": f"{effective_date}T10:00:00+05:30",
            "recorded_at": f"{recorded_date}T10:00:00+05:30",
        }
        ledger = ReferenceLedger(self.fixture, extra_events=[late_invoice])
        for as_of in (effective_date.isoformat(), f"{recorded_date}T09:59:59+05:30"):
            self.assertNotIn("LATE", ledger.statement(as_of, ["KT-A"])["invoices"])
        self.assertIn("LATE", ledger.statement(late_invoice["recorded_at"], ["KT-A"])["invoices"])


if __name__ == "__main__":
    unittest.main()
