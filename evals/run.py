"""Run the public evaluation set against the ledger service interfaces."""

import argparse
import asyncio
import json
import os
import socket
import sys
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory

import httpx

from fixtures import load_relative_json, load_seed
from ledger_agent.planner import configure_model, probe_model
from ledger_demo import read_timestamp

from .harness import isolated_stack
from .questions import Grade, grade_question
from .scenarios import run_scenario
from .script import build_script


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2) + "\n")


def question_groups(questions, selected):
    by_id = {case["id"]: case for case in questions}
    active = {}
    for case in questions:
        if case["id"] in selected:
            while case["id"] not in active:
                active[case["id"]] = case
                predecessor = case.get("after_question_id")
                if not predecessor:
                    break
                case = by_id[predecessor]
    groups = defaultdict(list)
    for case in questions:
        if case["id"] in active:
            predecessor = case
            while predecessor.get("after_question_id"):
                predecessor = by_id[predecessor["after_question_id"]]
            groups[predecessor["id"]].append(case)
    return groups.values()


def pins(seed):
    anchor = date.fromisoformat(seed["anchor_date"])
    return {
        "initial": f"{anchor}T11:00:00+05:30",
        "after_move": f"{anchor}T12:01:00+05:30",
        "event": next(event for event in seed["events"] if event["id"] == "CN1-A2"),
    }


class Evaluation:
    def __init__(self, args, model, output, scratch):
        self.args, self.model, self.output, self.scratch = args, model, output, scratch
        self.seed = load_seed(args.anchor_date)
        self.anchor = date.fromisoformat(self.seed["anchor_date"])
        self.cases = load_relative_json(Path(__file__).with_name("expected.json"), self.anchor)
        self.script = build_script(self.cases, self.anchor) if args.mode == "scripted" else None
        self.timeline = pins(self.seed)
        self.results = []
        self.operations = []
        self.runs = {}
        self.sessions = {row["id"]: row for row in self.seed["sessions"]}

    def stack(self, name, at):
        return isolated_stack(
            self.scratch / name, self.anchor, read_timestamp(at), self.args.transport, self.model, self.script,
        )

    def record(self, case, grade, stack, metadata=None, variant=None):
        label = case["id"] if variant is None else f"{case['id']}/{variant['id']}"
        passed = all(check["passed"] for check in grade.checks)
        self.results.append({
            "id": case["id"], "variant": variant["id"] if variant else None, "status": "pass" if passed else "fail",
            "initial_clock_at": stack.info["initial_clock_at"], "final_clock_at": stack.clock,
            **(metadata or {}), "checks": grade.checks,
        })
        print(f"{'PASS' if passed else 'FAIL'} {label}", flush=True)

    def collect_stack(self, stack):
        for operation in stack.operations:
            session = self.sessions.get(operation["session_id"])
            if session:
                operation["session_role"] = session["role"]
        self.operations.extend(stack.operations)
        for run_id, run in stack.runs.items():
            run["session_role"] = self.sessions[run["session_id"]]["role"]
            self.runs[run_id] = run
        self.flush()

    def flush(self):
        by_case = defaultdict(list)
        for result in self.results:
            by_case[result["id"]].append(result["status"])
        configured = (
            {"provider": self.model.provider, "model": self.model.model}
            if self.model else {"provider": "scripted", "model": "phase5"}
        )
        asks = [operation for operation in self.operations if operation["path"] == "/agent/ask"]
        latency = [operation["latency_ms"] for operation in asks if "latency_ms" in operation]
        planner_invocations = sum(op.get("model_calls") or 0 for op in asks)
        write_json(self.output / "results.json", {
            "backend": configured, "transport": self.args.transport, "anchor_date": self.seed["anchor_date"],
            "fixture_id": self.seed["fixture_id"], "policy_id": self.seed["policy"]["id"],
            "case_counts": {
                "passed": sum(all(status == "pass" for status in group) for group in by_case.values()),
                "failed": sum(any(status == "fail" for status in group) for group in by_case.values()),
            },
            "asks": len(asks), "recorded_agent_runs": len(self.runs),
            "planner_invocations": planner_invocations,
            "model_invocations": planner_invocations if self.model else 0,
            "agent_to_service_calls": sum(op.get("tool_calls") or 0 for op in asks),
            "asks_with_call_metrics": sum(op.get("model_calls") is not None for op in asks),
            "ask_latency": {"sample_count": len(latency), "median_ms": median(latency) if latency else None},
            "results": self.results, "operations": self.operations,
        })
        with (self.output / "agent-runs.jsonl").open("w") as stream:
            for run_id, run in self.runs.items():
                stream.write(json.dumps({"run_id": run_id, **run}) + "\n")

    async def advance_question(self, stack, at):
        correction = self.timeline["event"]
        if read_timestamp(stack.clock) < read_timestamp(correction["recorded_at"]) <= read_timestamp(at):
            await stack.advance(correction["recorded_at"])
            await stack.move_credit(correction)
        if read_timestamp(at) > read_timestamp(stack.clock):
            await stack.advance(at)

    async def run_questions(self, group):
        first = group[0]
        initial = first.get("setup", {}).get("capture_at") or first.get("request_at") or self.timeline["initial"]
        async with self.stack(first["id"], initial) as stack:
            conversation = None
            for case in group:
                stack.case_id = case["id"]
                grade = Grade()
                metadata = None
                try:
                    capture = None
                    if setup := case.get("setup"):
                        original_case = next(row for row in self.cases["question_cases"] if row["id"] == setup["capture_question_id"])
                        original = (await stack.ask(original_case["question"])).raise_for_status().json()
                        if not original.get("conversation_id"):
                            raise ValueError(f"{original_case['id']} produced no replayable statement ({original.get('status')})")
                        conversation = original["conversation_id"]
                        capture = {"case_id": original_case["id"], **original}
                    at = case.get("request_at")
                    if case["id"] in ("Q09", "Q25", "Q28"):
                        at = self.timeline["after_move"]
                    if at:
                        await self.advance_question(stack, at)
                    response = await stack.ask(
                        case["question"], actor=case.get("session_id", self.cases["default_session_id"]),
                        account=None if conversation else self.cases["default_account_id"], conversation=conversation,
                    )
                    conversation = response.json().get("conversation_id") or conversation
                    grade, metadata = await grade_question(stack, self.seed, case, response, capture)
                except (httpx.HTTPError, KeyError, ValueError, TimeoutError) as exc:
                    grade.check("case completed", str(exc), "completed", "execution")
                self.record(case, grade, stack, metadata)
            self.collect_stack(stack)

    async def run_scenario(self, case, variant):
        key = case["id"] if variant is None else f"{case['id']}-{variant['id']}"
        async with self.stack(key, case["request_at"]) as stack:
            grade = Grade()
            try:
                grade = await run_scenario(stack, case, self.seed, self.cases["default_proposal"], variant)
            except (httpx.HTTPError, KeyError, ValueError, TimeoutError) as exc:
                grade.check("scenario completed", str(exc), "completed", "execution")
            self.record(case, grade, stack, variant=variant)
            self.collect_stack(stack)

    async def run(self, selected):
        for group in question_groups(self.cases["question_cases"], selected):
            await self.run_questions(group)
        for case in self.cases["scenario_cases"]:
            if case["id"] in selected:
                for variant in case.get("variants", [None]):
                    await self.run_scenario(case, variant)
        return int(any(result["status"] != "pass" for result in self.results))


async def evaluate(args, output, scratch):
    if args.transport == "http":
        with socket.socket() as test:
            test.bind(("127.0.0.1", 0))
    model = None
    if args.mode == "live":
        model = configure_model(interactive=False)
        await probe_model(model)
    evaluation = Evaluation(args, model, output, scratch)
    ids = {case["id"] for key in ("question_cases", "scenario_cases") for case in evaluation.cases[key]}
    selected = set(args.case or ids)
    if unknown := selected - ids:
        raise ValueError(f"Unknown case IDs: {', '.join(sorted(unknown))}")
    return await evaluation.run(selected)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("scripted", "live"), default="scripted")
    parser.add_argument("--transport", choices=("asgi", "http"), default="http")
    parser.add_argument("--anchor-date", type=date.fromisoformat)
    parser.add_argument("--case", action="append", help="Run this case and any required setup. Repeat to select more cases.")
    parser.add_argument("--output-dir", type=Path, help="New directory for results.json and agent-runs.jsonl.")
    args = parser.parse_args()
    if args.mode == "live" and args.transport != "http":
        parser.error("Live mode requires separate processes (--transport http)")
    output = args.output_dir or Path("var/evals") / datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    old_mask = os.umask(0o077)
    try:
        output.mkdir(mode=0o700, parents=True)
        try:
            with TemporaryDirectory(prefix="services-", dir=output) as scratch:
                code = asyncio.run(evaluate(args, output, Path(scratch)))
        except (OSError, RuntimeError, ValueError, httpx.HTTPError, TimeoutError) as exc:
            detail = "Loopback binds are blocked in this environment" if isinstance(exc, PermissionError) else str(exc)
            write_json(output / "availability.json", {
                "status": "unavailable", "mode": args.mode, "transport": args.transport,
                "provider": os.environ.get("LEDGER_MODEL_PROVIDER") if args.mode == "live" else "scripted",
                "model": os.environ.get("LEDGER_MODEL") if args.mode == "live" else "phase5", "detail": detail,
            })
            print(f"Evaluation unavailable. {detail}", file=sys.stderr)
            code = 2
        print(f"Evaluation artifacts in {output}", flush=True)
        return code
    except FileExistsError:
        parser.error(f"Choose a new output directory. {output} already exists")
    finally:
        os.umask(old_mask)


if __name__ == "__main__":
    sys.exit(main())
