import asyncio
import json
from time import perf_counter
from uuid import uuid4

from fastapi import HTTPException
from pydantic import Field, ValidationError

from ledger_contracts.models import Grant, RequestModel, SnapshotRequest
from ledger_contracts.runtime import Bearer, Runtime, Settings
from ledger_contracts.store import Store, encode

from .planner import (
    PlannerError, QuestionPlan, build_planner, configure_model,
    ground_term_assessment, mentioned_identifiers,
)
from .render import render


SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL,
    body TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS runs_conversation ON runs (conversation_id);
"""


class Ask(RequestModel):
    question: str = Field(min_length=1, max_length=4000)
    account_ref: str | None = None
    conversation_id: str | None = None


def clarification(text):
    return {"status": "clarification", "answer": text, "facts": {}}


def create_app(settings: Settings | None = None, *, planner=None, model_label=None):
    settings = settings or Settings.from_env()
    if planner is None:
        config = configure_model(interactive=False)
        planner = build_planner(config)
        model_label = {"provider": config.provider, "model": config.model}
    runtime = Runtime("Agent", settings)
    app = runtime.app
    store = Store(settings.database, SCHEMA)

    async def tool(token, trace, name, url, body):
        entry = {"tool": name, "input": body}
        trace.append(entry)
        started = perf_counter()
        try:
            result = await runtime.post(url, body, {"Authorization": f"Bearer {token}"})
            entry["status"] = 200
            return result
        except HTTPException as exc:
            entry["status"] = exc.status_code
            raise
        finally:
            entry["latency_ms"] = round((perf_counter() - started) * 1000, 2)

    async def authorize_saved(saved, token, trace):
        result = await tool(token, trace, "access.check", f"{settings.access_url}/access/check", {
            "account_id": saved["account_id"], "entity_ids": saved["entity_ids"], "operation": "read",
        })
        grant = Grant.model_validate(result)
        if grant.actor_id != saved["actor_id"]:
            raise HTTPException(403, "Operation denied")
        trace[-1]["authorization"] = {
            "clock_at": grant.clock_at.isoformat(), "authority_revision": grant.authority_revision,
            "entity_ids": grant.entity_ids,
        }

    def read_run(run_id):
        with store.transaction() as db:
            row = db.execute("SELECT body FROM runs WHERE id = ?", (run_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "Run not found")
        return json.loads(row["body"])

    def conversation_runs(conversation_id, *, latest_only=False):
        if not conversation_id:
            return []
        sql = "SELECT body FROM runs WHERE conversation_id = ? ORDER BY rowid DESC"
        with store.transaction() as db:
            rows = db.execute(sql + (" LIMIT 1" if latest_only else ""), (conversation_id,)).fetchall()
        if not rows:
            raise HTTPException(404, "Conversation not found")
        return [json.loads(row["body"]) for row in rows]

    async def snapshots(queries, token, trace):
        return await asyncio.gather(*(
            tool(token, trace, "erp.snapshot", f"{settings.erp_url}/erp/snapshots", query)
            for query in queries
        ))

    async def evidence_for(plan, result, token, trace):
        if not plan.quote_evidence:
            return []
        candidates = [
            record["id"] for record in result["records"]
            if record["kind"] == "correspondence"
            and (not plan.evidence_ref or plan.evidence_ref.casefold() in {"email", "correspondence", record["id"].casefold()})
        ]
        if not candidates:
            return []
        return (await tool(token, trace, "documents.evidence", f"{settings.documents_url}/documents/evidence", {
            "account_id": result["account_id"], "entity_ids": [item["id"] for item in result["entities"]],
            "evidence_ids": candidates,
        }))["evidence"]

    @app.get("/agent/runs/{run_id}")
    async def get_run(run_id: str, token: Bearer):
        saved = read_run(run_id)
        authorization = []
        await authorize_saved(saved, token, authorization)
        return {
            "status": "replayed", "original": saved["response"], "trace": saved["trace"],
            "original_snapshots": saved["snapshots"], "replay_authorization": authorization,
        }

    @app.post("/agent/ask")
    async def ask(request: Ask, token: Bearer):
        started = perf_counter()
        trace = []
        hints = {}
        recent = conversation_runs(request.conversation_id, latest_only=True)
        if recent:
            await authorize_saved(recent[0], token, trace)
            hints = recent[0]["hints"]
        else:
            await tool(token, trace, "access.session", f"{settings.access_url}/access/session", {})
        if request.account_ref:
            hints = {**hints, "requested_account": request.account_ref}
        try:
            plan = QuestionPlan.model_validate(await planner(request.question, hints))
        except PlannerError as exc:
            raise HTTPException(exc.status_code, str(exc)) from exc
        except ValidationError as exc:
            raise HTTPException(502, "The model could not produce a valid ledger plan") from exc
        if "replay" in plan.intents:
            if plan.replay_run_id:
                saved = read_run(plan.replay_run_id)
            else:
                prior = conversation_runs(request.conversation_id)
                if plan.as_of:
                    prior = [
                        run for run in prior
                        if any(snapshot["as_of"].startswith(plan.as_of) for snapshot in run["snapshots"])
                    ]
                if not prior:
                    return clarification("Which saved answer should I explain? Provide a run ID.")
                saved = prior[0]
            await authorize_saved(saved, token, trace)
            return {
                "status": "replayed", "answer": saved["response"]["answer"],
                "facts": saved["response"]["facts"], "run_id": saved["response"]["run_id"],
                "source_versions": saved["response"]["source_versions"],
                "as_of": saved["response"]["as_of"], "policy_id": saved["response"]["policy_id"],
            }
        if not plan.intents or plan.clarification:
            return clarification("Which account, billing entity, or accounting date should I use?")

        if "assess_terms" in plan.intents:
            ground_term_assessment(plan, request.question)
        account = plan.account_ref or request.account_ref or hints.get("account_ref")
        use_history = recent and not request.account_ref and (
            not plan.account_ref or plan.account_ref == hints.get("account_ref")
        )
        entity_reference = plan.entity_ref or (hints.get("entity_ref") if use_history else None)
        if not account and not entity_reference:
            return clarification("Which account or billing entity should I look up?")
        resolved = await tool(token, trace, "crm.resolve", f"{settings.crm_url}/crm/resolve", {
            "reference": entity_reference or account,
            "mentioned_ids": mentioned_identifiers(request.question),
        })
        if len(resolved["matches"]) != 1:
            return clarification("Which account did you mean?")
        scope = resolved["matches"][0]
        if entity_reference and account and account.casefold() not in {
            scope["name"].casefold(), scope["account_id"].casefold(), entity_reference.casefold(),
        }:
            return clarification("Which account and billing entity belong together?")

        common = {
            "account_id": scope["account_id"], "entity_ids": scope["entity_ids"],
            "reporting_currency": plan.reporting_currency,
        }
        if "assess_terms" in plan.intents:
            if len(scope["entity_ids"]) != 1:
                return clarification("Which billing entity should I assess?")
            if plan.term_days is None:
                return clarification("How many days should the proposed payment terms allow?")
            common["term_change"] = {
                "entity_id": scope["entity_ids"][0], "term_days": plan.term_days,
                "terms_start_on": plan.terms_start_on,
            }
        if "compare" in plan.intents:
            if not plan.comparison_as_of or len(plan.comparison_as_of) != 2 or "term_change" in common:
                return clarification("Provide two accounting cutoffs for the comparison.")
            cutoffs = plan.comparison_as_of
        else:
            cutoffs = [plan.as_of]
        try:
            queries = [
                SnapshotRequest(**common, as_of=cutoff).model_dump(mode="json")
                for cutoff in cutoffs
            ]
        except ValidationError as exc:
            raise HTTPException(422, "The requested dates or terms are invalid") from exc

        if use_history:
            prior_references = {key: hints[key] for key in ("invoice_ref", "receipt_id", "credit_id") if key in hints}
            for key, value in prior_references.items():
                if getattr(plan, key) is None and (not plan.entity_ref or plan.entity_ref == hints.get("entity_ref")):
                    setattr(plan, key, value)

        for attempt in range(2):
            try:
                results = await snapshots(queries, token, trace)
                excerpts = await evidence_for(plan, results[-1], token, trace)
                validation = await tool(token, trace, "erp.validate", f"{settings.erp_url}/erp/validate", {
                    "snapshots": [
                        {"query": query, "basis": result["basis"]}
                        for query, result in zip(queries, results, strict=True)
                    ],
                })
                trace[-1]["version_check"] = validation
                if all(validation["current"]):
                    break
            except HTTPException as exc:
                if exc.status_code != 409:
                    raise
            if attempt == 1:
                raise HTTPException(409, "The ledger changed again while answering. Please retry.")

        response, next_hints = render(plan, results, excerpts)
        if not response["answer"]:
            return clarification("Which ledger detail should I look up?")
        run_id, conversation_id = str(uuid4()), request.conversation_id or str(uuid4())
        evidence = {
            version["id"]: version
            for result in results
            for version in [*result["source_versions"], *(result["assessment"] or {}).get("source_versions", [])]
        }
        response.update({
            "run_id": run_id, "conversation_id": conversation_id,
            "source_versions": list(evidence.values()), "policy_id": results[-1]["policy_id"],
            "as_of": results[-1]["as_of"], "verified_at": validation["clock_at"],
        })
        saved = {
            "actor_id": results[-1]["actor_id"], "account_id": scope["account_id"],
            "entity_ids": scope["entity_ids"],
            "hints": {
                "account_ref": scope["account_id"],
                **({"entity_ref": scope["entity_ids"][0]} if len(scope["entity_ids"]) == 1 else {}),
                **next_hints,
            },
            "response": response, "snapshots": results,
            "trace": {
                "planner": model_label or {"provider": "test"},
                "model_calls": 1, "tools": trace, "plan": plan.model_dump(mode="json"),
                "latency_ms": round((perf_counter() - started) * 1000, 2),
            },
        }
        with store.transaction(write=True) as db:
            db.execute("INSERT INTO runs VALUES (?, ?, ?)", (run_id, conversation_id, encode(saved)))
        return response

    return app
