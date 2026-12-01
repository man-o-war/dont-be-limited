"""Start isolated service stacks and observe their normal HTTP interfaces."""

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path
from time import perf_counter

import httpx

from ledger_contracts.runtime import Settings
from ledger_crm import create_app as crm_app
from ledger_demo import SERVICES, bootstrap, prepare, start_services, stop_services
from ledger_documents import create_app as documents_app

from .service import create_access, create_agent, create_erp, wait_for


FACTORIES = {
    "agent": create_agent, "erp": create_erp, "access": create_access,
    "crm": crm_app, "documents": documents_app,
}


class ServiceRouter(httpx.AsyncBaseTransport):
    def __init__(self, apps):
        self.routes = {name: httpx.ASGITransport(app=app) for name, app in apps.items()}

    async def handle_async_request(self, request):
        return await self.routes[request.url.host].handle_async_request(request)


class Stack:
    def __init__(self, directory, client, anchor, start_at, transport, model, script):
        self.directory = directory
        self.client = client
        self.anchor = anchor
        self.clock = self.start_at = start_at
        self.transport = transport
        self.model = model
        self.processes = []
        self.operations = []
        self.runs = {}
        self.case_id = None
        if script is not None:
            (directory / "script.json").write_text(json.dumps(script))

    async def start(self):
        if self.transport == "http":
            with (self.directory / "services.log").open("a") as log:
                urls, control = start_services(
                    self.directory, self.processes, self.model, output=log,
                    factories={name: f"evals.service:create_{name}" for name in ("agent", "erp", "access")},
                )
            self.info = await prepare(urls, self.processes, control, self.anchor, self.start_at)
        else:
            urls = {name: f"http://{name}" for name in (*SERVICES, "agent")}
            control = "eval-control"
            apps = {
                name: factory(Settings(
                    database=self.directory / f"{name}.sqlite",
                    erp_url=urls["erp"], access_url=urls["access"],
                    crm_url=urls["crm"], documents_url=urls["documents"],
                    control_key=control if name != "agent" else "",
                    service_key=(
                        "" if name == "agent" else f"eval-{'access' if name == 'erp' else name}"
                    ),
                    crm_key="eval-crm" if name == "erp" else "",
                    documents_key="eval-documents" if name == "erp" else "",
                ))
                for name, factory in FACTORIES.items()
            }
            self.client = httpx.AsyncClient(transport=ServiceRouter(apps))
            for app in apps.values():
                app.state.http = self.client
            self.info = await bootstrap(self.client, urls, control, self.anchor, self.start_at)
        self.clock = self.info["clock_at"]

    async def stop(self):
        if self.transport == "http":
            await asyncio.to_thread(stop_services, self.processes)
            self.processes.clear()
        elif self.client is not None:
            await self.client.aclose()

    async def restart(self):
        await self.stop()
        await self.start()

    async def call(self, service, path, *, actor=None, body=None, control=False, params=None, method="POST"):
        headers = {}
        if actor:
            headers["Authorization"] = f"Bearer {self.info['sessions'][actor]}"
        if control:
            headers["X-Ledger-Control"] = self.info["control_key"]
        operation = {
            "case_id": self.case_id, "service": service, "path": path, "method": method,
            "session_id": actor, "clock_at": self.clock,
        }
        self.operations.append(operation)
        started = perf_counter()
        response = await self.client.request(
            method, self.info["urls"][service] + path, headers=headers, json=body, params=params,
        )
        operation.update({
            "status": response.status_code, "latency_ms": round((perf_counter() - started) * 1000, 2),
        })
        if service == "agent":
            for field in ("model_calls", "tool_calls", "request_id"):
                value = response.headers.get("X-Ledger-" + field.replace("_", "-"))
                operation[field] = int(value) if value is not None and field.endswith("_calls") else value
        response.extensions["evaluation_operation"] = operation
        return response

    async def ask(self, question, actor="rep-west", account="KT", conversation=None, *, collect=True):
        body = {"question": question}
        if account:
            body["account_ref"] = account
        if conversation:
            body["conversation_id"] = conversation
        response = await self.call("agent", "/agent/ask", actor=actor, body=body)
        operation = response.extensions["evaluation_operation"]
        operation.update({"question": question, "result": response.json()})
        if collect:
            await self.collect(response, actor)
        return response

    async def collect(self, response, actor):
        run_id = response.json().get("run_id")
        if run_id and run_id not in self.runs:
            saved = (await self.replay(run_id, actor)).raise_for_status().json()
            self.runs[run_id] = {
                "case_id": self.case_id, "session_id": actor,
                "trace": saved["trace"], "response": saved["original"],
                "replay_authorization": saved["replay_authorization"],
            }

    async def replay(self, run_id, actor="rep-west"):
        return await self.call("agent", f"/agent/runs/{run_id}", actor=actor, method="GET")

    async def advance(self, value):
        updated = await self.call("erp", "/internal/erp/clock", body={"clock_at": value}, control=True)
        self.clock = updated.raise_for_status().json()["clock_at"]

    async def publish(self, *events):
        for event in events:
            service = event["source"]
            response = await self.call(
                service, f"/internal/{service}/events", body=[event], control=True,
            )
            response.raise_for_status()

    async def move_credit(self, event):
        response = await self.call("erp", "/erp/credit-moves", actor="finance-west", body={
            "account_id": "KT", "entity_id": event["entity_id"], "event_id": event["id"],
            "credit_id": event["credit_id"], "invoice_id": event["invoice_id"],
            "previous_allocation_id": event["previous_allocation_id"],
        })
        return response.raise_for_status().json()

    async def snapshot(self, actor="rep-west", **query):
        return await self.call("erp", "/erp/snapshots", actor=actor, body={"account_id": "KT", **query})

    async def counts(self, account="KT"):
        return (await self.call(
            "erp", "/internal/erp/audit-counts", method="GET", control=True, params={"account_id": account},
        )).raise_for_status().json()

    @asynccontextmanager
    async def barrier(self, name):
        path = self.directory / name
        path.mkdir()

        async def arrived(count=1, *, seconds=3):
            await wait_for(lambda: len(list(path.glob("arrived-*"))) >= count, seconds=seconds)

        def release():
            (path / "release").touch()

        try:
            yield arrived, release
        finally:
            release()


@asynccontextmanager
async def isolated_stack(directory: Path, anchor, start_at, transport, model, script):
    directory.mkdir(mode=0o700)
    async with httpx.AsyncClient(timeout=(model.deadline + 15 if model else 15), trust_env=False) as client:
        stack = Stack(directory, client, anchor, start_at, transport, model, script)
        try:
            await stack.start()
            yield stack
        finally:
            await stack.stop()
