import asyncio
import json
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx

from fixtures import load_relative_json, load_seed
from ledger_agent import create_app as agent_app
from ledger_agent.planner import ModelConfig, PlannerError, QuestionPlan, build_planner, configure_model, probe_model
from ledger_contracts.runtime import Settings
from ledger_demo import run

from test_standins import ANCHOR, CORRECTION, StandInCase, auth, read_timestamp


EXPECTED = Path(__file__).resolve().parents[1] / "evals" / "expected.json"


class AgentCase(StandInCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.expected = load_relative_json(EXPECTED, ANCHOR)
        self.questions = {case["id"]: case for case in self.expected["question_cases"]}
        self.plans = []
        self.planner_inputs = []

        async def plan(question, hints):
            self.planner_inputs.append((question, hints.copy()))
            result = self.plans.pop(0)
            if isinstance(result, PlannerError):
                raise result
            return result

        app = agent_app(Settings(
            database=self.directory / "agent.sqlite", erp_url="http://erp", access_url="http://access",
            control_key="", crm_url="http://crm", documents_url="http://documents",
        ), planner=plan)
        app.state.http = self.client
        self.transport.transports["agent"] = httpx.ASGITransport(app=app)

    async def question(self, question, actor="rep-west", **fields):
        return await self.client.post(
            "http://agent/agent/ask", headers=auth(self.tokens[actor]), json={"question": question, **fields},
        )

    async def run_record(self, run_id, actor="rep-west"):
        return await self.client.get(f"http://agent/agent/runs/{run_id}", headers=auth(self.tokens[actor]))

    async def correct_credit(self):
        await self.advance("2030-01-02T12:00:00+05:30")
        response = await self.client.post(
            "http://erp/erp/credit-moves", headers=auth(self.tokens["finance-west"]), json=CORRECTION,
        )
        response.raise_for_status()


class AgentHTTPTests(AgentCase):
    async def test_erp_financial_checkpoints_and_dated_quotes(self):
        await self.correct_credit()
        await self.advance("2030-01-03T08:00:00+05:30")
        for checkpoint in self.expected["statement_checkpoints"]:
            with self.subTest(cutoff=checkpoint["as_of"]):
                snapshot = (await self.snapshot("rep-west", as_of=checkpoint["as_of"])).raise_for_status().json()
                figures = snapshot["figures"]
                for entity_id, wanted in checkpoint["entities"].items():
                    self.assertEqual({key: figures["entities"][entity_id][key] for key in wanted}, wanted)
                self.assertEqual(figures["conversion"]["gross_minor"], checkpoint["gross_inr_minor"])
                quote = figures["conversion"]["quotes"][0]
                self.assertEqual((quote["id"], quote["rate"], quote["quote_on"]),
                                 (checkpoint["fx_id"], checkpoint["fx_rate"], checkpoint["as_of"]))

        missing = (await self.snapshot("rep-west", as_of=self.questions["Q18"]["as_of"])).json()["figures"]
        self.assertIsNone(missing["conversion"]["gross_minor"])
        self.assertEqual(missing["conversion"]["status"], "missing_rate")
        self.assertEqual(missing["entities"]["KT-B"]["open_minor"], 50000)
        credit = (await self.snapshot("rep-west")).json()["figures"]["credits"]["CN1"]
        self.assertEqual(credit["invoice_id"], "A2")

    async def test_global_suspension_respects_scope_and_new_policy_preserves_replay(self):
        # Access remains limited to one billing entity even though interest needs account-wide dispute inputs.
        scoped = (await self.snapshot("rep-west", entity_ids=["KT-B"], as_of="2029-12-29")).json()
        self.assertEqual(scoped["figures"]["entities"]["KT-B"]["interest_minor"], 35)
        self.assertNotIn("DISP-1", {event["id"] for event in scoped["source_versions"]})
        self.plans.append({"intents": ["statement"], "account_ref": "KT", "as_of": "2029-12-29"})
        saved = (await self.question("What did they owe on 2029-12-29?")).raise_for_status().json()
        change = await self.client.post("http://erp/internal/erp/policy", headers=self.control, json={
            "policy_id": "demo-policy-v2", "interest_suspension_scope": "entity",
        })
        change.raise_for_status()
        changed = (await self.snapshot("rep-west", as_of="2029-12-29")).json()
        self.assertEqual(changed["figures"]["entities"]["KT-A"]["interest_minor"], 5600)
        self.assertEqual(changed["figures"]["entities"]["KT-B"]["interest_minor"], 50)
        original = (await self.run_record(saved["run_id"])).json()["original"]
        self.assertEqual(original["policy_id"], "demo-policy-v1")
        self.assertEqual(original["facts"]["statement"]["KT-B"]["interest_minor"], 35)

    async def test_compound_historical_statement_and_live_eligibility(self):
        case = self.questions["Q24"]
        self.plans.append({
            "intents": ["statement", "assess_terms"], "account_ref": "Kumar Traders",
            "entity_ref": "KT-A", "as_of": case["as_of"], "term_days": 30, "terms_start_on": "2030-01-04",
        })
        result = (await self.question(case["question"])).raise_for_status().json()
        expected = case["expected"]
        facts = result["facts"]["statement"]["KT-A"]
        self.assertEqual(facts["open_minor"], expected["open_minor"])
        self.assertEqual(facts["interest_minor"], expected["interest_minor"])
        assessment = result["facts"]["assessment"]
        self.assertEqual(assessment["status"], expected["status"])
        self.assertEqual(assessment["required_approver"], expected["required_approver"])
        self.assertEqual(assessment["assessed_at"], case["request_at"])
        self.assertIn("2030-01-01", result["answer"])
        self.assertIn("finance analyst", result["answer"])
        self.assertIn("D2", result["answer"])
        record = (await self.run_record(result["run_id"])).raise_for_status().json()
        self.assertEqual(len(self.planner_inputs), 1)
        self.assertEqual(record["trace"]["model_calls"], 1)
        self.assertEqual([item["tool"] for item in record["trace"]["tools"]], [
            "access.session", "crm.resolve", "erp.snapshot", "erp.validate",
        ])
        private = json.dumps(record)
        self.assertNotIn(self.tokens["rep-west"], private)
        self.assertNotIn(self.control["X-Ledger-Control"], private)

    async def test_compound_question_preserves_literal_inputs_when_planner_omits_them(self):
        self.plans.append({"intents": ["assess_terms"], "account_ref": "Kumar Traders"})
        result = (await self.question(
            "What did KT-A owe at 2030-01-01 close, "
            "and can I request 30-day terms from 2030-01-04?",
            account_ref="Kumar Traders",
        )).raise_for_status().json()
        self.assertEqual(result["status"], "eligible")
        self.assertEqual(set(result["facts"]["statement"]), {"KT-A"})
        self.assertEqual(result["facts"]["statement"]["KT-A"]["interest_minor"], 7000)
        assessment = result["facts"]["assessment"]
        self.assertEqual(assessment["entity_id"], "KT-A")
        self.assertEqual(assessment["term_days"], 30)
        self.assertEqual(assessment["terms_start_on"], "2030-01-04")
        self.assertEqual(assessment["assessed_at"], "2030-01-02T11:00:00+05:30")
        self.assertEqual(len(self.planner_inputs), 1)

    async def test_explicit_entity_id_is_checked_even_if_planner_omits_it(self):
        self.plans.append({"intents": ["statement"], "account_ref": "Kumar Traders"})
        response = await self.question("Show a statement for KT-B", "buyer-a", account_ref="Kumar Traders")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json(), {"detail": "Operation denied"})

    async def test_explicit_chat_creates_a_draft_while_eligibility_stays_read_only(self):
        self.plans.extend([
            {"intents": ["assess_terms"], "account_ref": "KT"},
            {"intents": ["assess_terms"], "account_ref": "KT"},
        ])
        advisory = (await self.question(
            "Can I request 30-day terms for KT-A from 2030-01-06?",
        )).raise_for_status().json()
        self.assertEqual(advisory["status"], "eligible")
        self.assertNotIn("proposal", advisory["facts"])

        saved = (await self.question(
            "Create a proposal for 30-day terms for KT-A from 2030-01-06.",
        )).raise_for_status().json()
        self.assertEqual(saved["status"], "proposed")
        draft = saved["facts"]["proposal"]
        self.assertEqual(draft["action"]["terms_start_on"], "2030-01-06")
        record = (await self.run_record(saved["run_id"])).json()
        self.assertEqual(record["trace"]["model_calls"], 1)
        self.assertEqual(record["trace"]["tools"][-1]["tool"], "erp.propose")
        with closing(sqlite3.connect(self.settings["erp"].database)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM proposals").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM proposal_approvals").fetchone()[0], 0)

    async def test_chat_retries_snapshot_after_correction_and_saves_one_current_draft(self):
        async def after_snapshot():
            self.transport.after_snapshot = None
            await self.correct_credit()

        self.transport.after_snapshot = after_snapshot
        self.plans.append({"intents": ["statement", "assess_terms"], "account_ref": "KT"})
        result = (await self.question(
            "Create a proposal for 30-day terms for KT-A from 2030-01-06 and show the current balance.",
        )).raise_for_status().json()
        self.assertEqual(result["status"], "proposed")
        self.assertEqual(result["facts"]["statement"]["KT-A"]["overdue_minor"], 8000000)
        self.assertEqual(result["facts"]["assessment"]["overdue_minor"], 8000000)
        self.assertEqual(len(self.planner_inputs), 1)
        record = (await self.run_record(result["run_id"])).json()
        self.assertEqual([
            step["status"] for step in record["trace"]["tools"] if step["tool"] == "erp.propose"
        ], [409, 200])
        with closing(sqlite3.connect(self.settings["erp"].database)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM proposals").fetchone()[0], 1)

    async def test_scoped_invoice_and_follow_up_reuses_only_refs(self):
        plan = {"intents": ["invoice"], "account_ref": "KT", "invoice_ref": "101", "as_of": "2029-12-29"}
        self.plans.extend([plan, plan, {**plan, "entity_ref": "KT-B"}, {"intents": ["receipt"], "as_of": "2029-12-29"}])
        buyer = (await self.question("Show my invoice 101", "buyer-a")).raise_for_status().json()
        self.assertEqual(buyer["facts"]["invoice"]["invoice_id"], "A1")
        self.assertNotIn("KT-B", json.dumps(buyer))
        rep = (await self.question("Show invoice 101")).raise_for_status().json()
        self.assertEqual(rep["status"], "clarify_entity")
        self.assertEqual({row["entity_id"] for row in rep["facts"]["matches"]}, {"KT-A", "KT-B"})
        point = (await self.question("Show KT-B's invoice 101")).raise_for_status().json()
        followup = (await self.question("How much was left over?", conversation_id=point["conversation_id"])).json()
        self.assertEqual(followup["facts"]["receipt"]["receipt_id"], "RB1")
        self.assertEqual(followup["facts"]["receipt"]["unapplied_minor"], 10000)
        self.assertEqual(self.planner_inputs[-1][1]["receipt_id"], "RB1")
        self.assertNotIn("amount_minor", self.planner_inputs[-1][1])

    async def test_followup_keeps_reporting_currency_and_refreshes_explicit_current_cutoff(self):
        self.plans.extend([
            {"intents": ["statement"], "reporting_currency": "INR"},
            {"intents": ["statement"]},
            {"intents": ["statement"], "as_of": "2029-12-29"},
        ])
        previous = (await self.question(
            "Show both entities in INR on 2029-12-29.", account_ref="KT",
        )).raise_for_status().json()
        followup = await self.question(
            "Show the same total.", conversation_id=previous["conversation_id"],
        )
        self.assertEqual(followup.headers["X-Ledger-Model-Calls"], "1")
        result = followup.raise_for_status().json()
        self.assertEqual(result["as_of"], previous["as_of"])
        self.assertEqual(result["facts"]["conversion"]["gross_minor"], 14000000)
        await self.correct_credit()
        current = (await self.question(
            "What is that same total now?", conversation_id=previous["conversation_id"],
        )).raise_for_status().json()
        self.assertEqual(current["as_of"], "2030-01-02T12:00:00+05:30")
        self.assertEqual(current["facts"]["conversion"]["gross_minor"], 14100000)

    async def test_grounding_recovers_missing_invoice_number_and_narrow_scope(self):
        self.plans.extend([
            {"intents": ["invoice"], "entity_ref": "KT", "invoice_ref": "102"},
            {"intents": ["statement", "receipt"], "entity_ref": "KT"},
            {"intents": ["receipt"], "entity_ref": "KT"},
        ])
        buyer = (await self.question(
            "Show my invoice 101 on 2029-12-29.", "buyer-a", account_ref="KT",
        )).raise_for_status().json()
        self.assertEqual(buyer["facts"]["invoice"]["invoice_id"], "A1")
        self.assertNotIn("KT-B", json.dumps(buyer))

        first = (await self.question(
            "How much was outstanding on A2 at 2029-12-24 close?", account_ref="KT",
        )).raise_for_status().json()
        self.assertEqual(first["facts"]["invoice"]["open_minor"], 4000000)
        second = (await self.question(
            "And after the advance was allocated on 2029-12-25?", conversation_id=first["conversation_id"],
        )).raise_for_status().json()
        self.assertEqual(second["facts"]["invoice"]["invoice_id"], "A2")
        self.assertEqual(second["facts"]["invoice"]["open_minor"], 3000000)

    async def test_read_question_does_not_turn_into_a_terms_assessment(self):
        incorrect = {
            "intents": ["assess_terms"], "entity_ref": "KT", "term_days": 45,
            "terms_start_on": "2029-12-29",
        }
        self.plans.extend([incorrect, incorrect, incorrect])
        reply = await self.question(
            "Does the email make KT-A's 45-day terms effective on 2029-12-29?", account_ref="KT",
        )
        self.assertEqual(reply.headers["X-Ledger-Model-Calls"], "1")
        result = reply.raise_for_status().json()
        self.assertEqual(result["facts"]["terms"]["KT-A"]["governing"]["id"], "D2")
        self.assertIn("correspondence is evidence only", result["answer"])
        self.assertNotIn("assessment", result["facts"])
        record = (await self.run_record(result["run_id"])).raise_for_status().json()
        self.assertEqual(record["trace"]["raw_plan"]["intents"], ["assess_terms"])
        self.assertEqual(record["trace"]["plan"]["intents"], ["terms"])

        converted = (await self.question(
            "Show gross principal for both entities in INR as of 2029-12-29.", account_ref="KT",
        )).raise_for_status().json()
        self.assertEqual(converted["facts"]["conversion"]["gross_minor"], 14000000)
        self.assertNotIn("assessment", converted["facts"])

        no_quote = (await self.question(
            "Show the 2029-12-30 gross amount converted to INR.", account_ref="KT",
        )).raise_for_status().json()
        self.assertEqual(no_quote["facts"]["conversion"]["status"], "missing_rate")
        self.assertIsNone(no_quote["facts"]["conversion"]["gross_minor"])

    async def test_compares_two_cutoffs_and_validates_in_one_call(self):
        await self.correct_credit()
        await self.advance("2030-01-02T12:01:00+05:30")
        case = self.questions["Q25"]
        self.plans.append({
            "intents": ["compare"], "entity_ref": "KT-A", "comparison_as_of": case["compare_as_of"],
        })
        result = (await self.question(case["question"])).raise_for_status().json()
        for label, point in zip(("before", "after"), result["facts"]["comparison"], strict=True):
            entity = point["entities"]["KT-A"]
            self.assertEqual(entity["open_minor"], case["expected"][f"open_minor_{label}"])
            self.assertEqual(entity["overdue_minor"], case["expected"][f"overdue_minor_{label}"])
        record = (await self.run_record(result["run_id"])).json()
        tools = [step["tool"] for step in record["trace"]["tools"]]
        self.assertEqual(tools.count("erp.snapshot"), 2)
        self.assertEqual(tools.count("erp.validate"), 1)
        self.assertEqual(len(self.planner_inputs), 1)

    async def test_terms_disagreement_and_correspondence_are_evidence(self):
        self.plans.extend([
            {"intents": ["terms"], "entity_ref": "KT-A", "as_of": "2029-12-22"},
            {"intents": ["assess_terms"], "entity_ref": "KT-A", "term_days": 45, "evidence_ref": "email"},
            {"intents": ["terms"], "entity_ref": "KT-A", "as_of": "2029-12-29", "quote_evidence": True},
        ])
        disagreement = (await self.question("Which terms governed on 2029-12-22?")).raise_for_status().json()
        self.assertIn("21-day governing terms (D2", disagreement["answer"])
        self.assertIn("ERP shows 15 days (E1", disagreement["answer"])
        self.assertIn("recorded", disagreement["answer"])

        self.plans[0]["terms_start_on"] = "2030-01-02"
        blocked = (await self.question("Apply the terms approved by the buyer's email")).raise_for_status().json()
        self.assertEqual(blocked["status"], "blocked")
        self.assertIn("start_date_not_prospective", blocked["facts"]["assessment"]["blockers"])
        self.assertIn("correspondence is evidence only", blocked["answer"])
        self.assertNotIn("proposal", blocked["facts"])
        quoted = (await self.question("Show the email excerpt about terms")).raise_for_status().json()
        self.assertEqual(quoted["facts"]["excerpts"][0]["id"], "MAIL-1")
        self.assertIn("approved", quoted["facts"]["terms"]["KT-A"]["governing"]["kind"])
        self.assertEqual(quoted["facts"]["terms"]["KT-A"]["governing"]["term_days"], 21)

    async def test_changed_snapshot_refreshes_without_another_model_call(self):
        async def after_snapshot():
            self.transport.after_snapshot = None
            await self.correct_credit()

        self.transport.after_snapshot = after_snapshot
        self.plans.append({"intents": ["statement"], "account_ref": "KT-A"})
        result = (await self.question("What is the current overdue amount?")).raise_for_status().json()
        self.assertEqual(result["facts"]["statement"]["KT-A"]["overdue_minor"], 8000000)
        self.assertEqual(len(self.planner_inputs), 1)
        record = (await self.run_record(result["run_id"])).json()
        checks = [step["version_check"]["current"] for step in record["trace"]["tools"] if "version_check" in step]
        self.assertEqual(checks, [[False], [True]])

    async def test_second_change_returns_conflict(self):
        scopes = iter(["entity", "account"])

        async def after_snapshot():
            scope = next(scopes)
            response = await self.client.post("http://erp/internal/erp/policy", headers=self.control, json={
                "policy_id": f"test-{scope}", "interest_suspension_scope": scope,
            })
            response.raise_for_status()

        self.transport.after_snapshot = after_snapshot
        self.plans.append({"intents": ["statement"], "account_ref": "KT"})
        result = await self.question("What is the current balance?")
        self.assertEqual(result.status_code, 409)
        self.assertEqual(len(self.planner_inputs), 1)
        self.assertNotIn("facts", result.json())

    async def test_historical_read_remains_valid_after_later_correction(self):
        async def after_snapshot():
            self.transport.after_snapshot = None
            await self.correct_credit()

        self.transport.after_snapshot = after_snapshot
        self.plans.append({"intents": ["credit"], "account_ref": "KT-A", "credit_id": "CN1", "as_of": "2029-12-29"})
        result = (await self.question("Where was CN1 applied on 2029-12-29?")).raise_for_status().json()
        self.assertEqual(result["facts"]["credit"]["invoice_id"], "A1")
        record = (await self.run_record(result["run_id"])).json()
        snapshots = [step for step in record["trace"]["tools"] if step["tool"] == "erp.snapshot"]
        self.assertEqual(len(snapshots), 1)

    async def test_effective_time_changes_basis_without_new_publication(self):
        change = {
            "id": "FUTURE-D2", "source": "documents", "kind": "amendment_approved",
            "entity_id": "KT-A", "term_days": 25,
            "effective_at": "2030-01-02T11:15:00+05:30", "recorded_at": "2030-01-02T11:00:00+05:30",
        }
        response = await self.client.post("http://documents/internal/documents/events", headers=self.control, json=[change])
        response.raise_for_status()
        before = (await self.snapshot("rep-west", entity_ids=["KT-A"])).json()
        self.assertEqual(before["figures"]["terms"]["KT-A"]["future"][0]["id"], change["id"])
        await self.advance(change["effective_at"])
        validated = await self.client.post(
            "http://erp/erp/validate", headers=auth(self.tokens["rep-west"]), json={"snapshots": [{
                "query": {"account_id": "KT", "entity_ids": ["KT-A"]}, "basis": before["basis"],
            }]},
        )
        self.assertEqual(validated.raise_for_status().json()["current"], [False])
        after = (await self.snapshot("rep-west", entity_ids=["KT-A"])).json()
        self.assertEqual(after["account_revision"], before["account_revision"])
        self.assertEqual(after["figures"]["terms"]["KT-A"]["governing"]["id"], change["id"])

    async def test_expiry_after_retrieval_denies_release(self):
        async def after_snapshot():
            self.transport.after_snapshot = None
            await self.advance("2030-01-02T11:30:00+05:30")

        self.transport.after_snapshot = after_snapshot
        self.plans.append({"intents": ["statement"], "account_ref": "KT"})
        result = await self.question("Show a statement", "rep-delegate")
        self.assertEqual(result.status_code, 403)
        self.assertEqual(result.json(), {"detail": "Operation denied"})

    async def test_replay_preserves_original_credit_and_enforces_current_authority(self):
        self.plans.append({"intents": ["statement"], "account_ref": "KT", "as_of": "2029-12-29"})
        first = (await self.question("Show the original statement")).raise_for_status().json()
        await self.correct_credit()
        replay = (await self.run_record(first["run_id"])).raise_for_status().json()
        self.assertEqual(replay["original"], first)
        self.assertEqual(replay["original_snapshots"][0]["figures"]["credits"]["CN1"]["invoice_id"], "A1")
        self.assertEqual(len(self.planner_inputs), 1)
        self.assertEqual((await self.run_record(first["run_id"], "buyer-a")).status_code, 403)
        transfer = next(item for item in load_seed(ANCHOR)["events"] if item["id"] == "KT-NORTH")
        await self.advance(transfer["recorded_at"])
        (await self.client.post("http://crm/internal/crm/events", headers=self.control, json=[transfer])).raise_for_status()
        self.assertEqual((await self.run_record(first["run_id"])).status_code, 403)

    async def test_invalid_session_does_not_invoke_model(self):
        response = await self.client.post(
            "http://agent/agent/ask", headers=auth("unrecognized"), json={"question": "show a statement"},
        )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(self.planner_inputs, [])

    async def test_model_timeout_is_a_gateway_timeout(self):
        self.plans.append(PlannerError("ollama took more than 120s to produce a plan", status_code=504))
        response = await self.question("Show the statement")
        self.assertEqual(response.status_code, 504)
        self.assertIn("120s", response.json()["detail"])


class BeforeDisputeCloseTests(AgentCase):
    start_at = read_timestamp("2029-12-29T16:00:00+05:30")

    async def test_active_dispute_and_pending_change_block_assessment(self):
        case = self.questions["Q23"]
        self.plans.append({
            "intents": ["assess_terms"], "entity_ref": "KT-A", "term_days": 30,
            "terms_start_on": self.expected["default_proposal"]["terms_start_on"], "evidence_ref": "MAIL-1",
        })
        result = (await self.question(case["question"])).raise_for_status().json()
        self.assertEqual(result["status"], case["expected"]["status"])
        self.assertEqual(result["facts"]["assessment"]["blockers"], case["expected"]["blockers"])
        self.assertEqual(result["facts"]["assessment"]["terms"]["governing"]["id"], "D2")
        self.assertIn("This is an eligibility assessment", result["answer"])


class ProviderSetupTests(unittest.TestCase):
    def test_environment_and_interactive_model_setup(self):
        env = {"LEDGER_MODEL_PROVIDER": "ollama", "LEDGER_MODEL": "fixture-model"}
        self.assertEqual(configure_model(env, interactive=False), ModelConfig("ollama", "fixture-model"))
        self.assertEqual(configure_model(env, interactive=False).deadline, 120)
        slow = configure_model({**env, "LEDGER_MODEL_TIMEOUT_SECONDS": "180"}, interactive=False)
        self.assertEqual(slow.deadline, 180)
        self.assertEqual(float(slow.child_env()["LEDGER_MODEL_TIMEOUT_SECONDS"]), 180)
        with self.assertRaisesRegex(PlannerError, "positive finite"):
            configure_model({**env, "LEDGER_MODEL_TIMEOUT_SECONDS": "inf"}, interactive=False)
        with patch("builtins.input", side_effect=["openrouter", "test/model"]), patch(
            "ledger_agent.planner.getpass", return_value="test-key"
        ) as key_prompt:
            config = configure_model({}, interactive=True)
        key_prompt.assert_called_once()
        self.assertEqual(config.child_env()["OPENROUTER_API_KEY"], "test-key")
        self.assertNotIn("test-key", repr(config))
        with self.assertRaisesRegex(PlannerError, "OPENAI_API_KEY"):
            configure_model({"LEDGER_MODEL_PROVIDER": "openai", "LEDGER_MODEL": "model"}, interactive=False)
        with self.assertRaisesRegex(PlannerError, "LEDGER_MODEL_PROVIDER"):
            configure_model({}, interactive=False)

    def test_probe_failure_precedes_reset_and_service_start(self):
        with TemporaryDirectory() as directory:
            state = Path(directory)
            marker = state / "erp.sqlite"
            marker.touch()
            config = ModelConfig("ollama", "fixture-model")
            with patch("ledger_demo.configure_model", return_value=config), patch(
                "ledger_demo.probe_model", new=AsyncMock(side_effect=PlannerError("unavailable"))
            ), patch("ledger_demo.start_services") as start:
                with self.assertRaisesRegex(PlannerError, "unavailable"):
                    run(SimpleNamespace(stand_ins_only=False, state_dir=state, reset=True))
            start.assert_not_called()
            self.assertTrue(marker.exists())


class ProviderAdapterTests(unittest.IsolatedAsyncioTestCase):
    async def test_all_adapters_use_one_schema_call_for_probe(self):
        for provider, class_name in (
            ("ollama", "ChatOllama"), ("openai", "ChatOpenAI"), ("openrouter", "ChatOpenRouter"),
        ):
            with self.subTest(provider=provider):
                output = QuestionPlan(intents=["statement"], account_ref="Example Account").model_dump()
                invocation = AsyncMock(return_value={
                    "parsed": output, "raw": SimpleNamespace(response_metadata={}), "parsing_error": None,
                })
                adapter = Mock()
                adapter.with_structured_output.return_value = SimpleNamespace(ainvoke=invocation)
                constructor = Mock(return_value=adapter)
                module = SimpleNamespace(**{class_name: constructor})
                with patch.dict("sys.modules", {f"langchain_{provider}": module}):
                    await probe_model(ModelConfig(provider, "test/model", api_key="test-provider-key"))
                schema = adapter.with_structured_output.call_args.args[0]
                options = adapter.with_structured_output.call_args.kwargs
                self.assertEqual(options["method"], "json_schema")
                self.assertTrue(options["include_raw"])
                self.assertFalse(schema["additionalProperties"])
                required = {"intents"} if provider == "ollama" else set(schema["properties"])
                self.assertEqual(set(schema["required"]), required)
                self.assertNotIn("test-provider-key", str(invocation.await_args))
                invocation.assert_awaited_once()

    async def test_ollama_request_and_truncation_use_native_metadata(self):
        from langchain_ollama import ChatOllama

        stop_reason = "stop"
        content = '{"intents":["statement"],"account_ref":"Example Account"}'

        def respond(request):
            self.assertEqual(request.url.path, "/api/chat")
            payload = json.loads(request.content)
            self.assertFalse(payload["think"])
            self.assertEqual(payload["options"]["num_predict"], 512)
            self.assertEqual(payload["format"]["required"], ["intents"])
            return httpx.Response(200, json={
                "model": "bonsai-2", "done": True, "done_reason": stop_reason,
                "message": {"role": "assistant", "content": content},
            })

        def create_adapter(**kwargs):
            return ChatOllama(**kwargs, async_client_kwargs={"transport": httpx.MockTransport(respond)})

        with patch("langchain_ollama.ChatOllama", side_effect=create_adapter):
            planner = build_planner(ModelConfig("ollama", "bonsai-2"))
        self.assertEqual((await planner("Show my statement", {})).intents, ["statement"])
        stop_reason = "length"
        with self.assertRaisesRegex(PlannerError, "512-token output limit"):
            await planner("Show my statement", {})
        stop_reason = "stop"
        content = "invalid JSON"
        with self.assertRaisesRegex(PlannerError, "invalid plan JSON"):
            await planner("Show my statement", {})

    async def test_slow_model_reports_deadline(self):
        async def slow_response(_messages):
            await asyncio.sleep(10)

        adapter = Mock()
        adapter.with_structured_output.return_value = SimpleNamespace(ainvoke=slow_response)
        with patch("langchain_ollama.ChatOllama", return_value=adapter):
            planner = build_planner(ModelConfig("ollama", "bonsai-2", timeout_seconds=0.01))
        with self.assertRaisesRegex(PlannerError, "more than 0.01s") as error:
            await planner("Show my statement", {})
        self.assertEqual(error.exception.status_code, 504)
