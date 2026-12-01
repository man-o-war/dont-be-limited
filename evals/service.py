"""Evaluation-only service factories with bounded, file-backed race barriers."""

import asyncio
import json
from pathlib import Path
from uuid import uuid4

from fastapi.responses import JSONResponse

from ledger_access import create_app as access_app
from ledger_agent import create_app as agent_app
from ledger_contracts.runtime import Settings
from ledger_erp import create_app as erp_app


def read_script(directory: Path):
    path = directory / "script.json"
    if not path.exists():
        return {}
    script = json.loads(path.read_text())

    async def plan(question, hints):
        return script[question]

    return {"planner": plan, "model_label": {"provider": "scripted", "model": "phase5"}}


def create_agent(settings=None):
    settings = settings or Settings.from_env()
    return agent_app(settings, **read_script(settings.database.parent))


async def wait_for(ready, seconds=4):
    async with asyncio.timeout(seconds):
        while not ready():
            await asyncio.sleep(0.01)


def with_barrier(factory, settings, name, route):
    settings = settings or Settings.from_env()
    app = factory(settings)
    barrier = settings.database.parent / name

    @app.middleware("http")
    async def synchronize(request, call_next):
        response = await call_next(request)
        if request.url.path == route and response.status_code == 200 and barrier.is_dir():
            (barrier / f"arrived-{uuid4()}").touch()
            try:
                await wait_for((barrier / "release").exists)
            except TimeoutError:
                return JSONResponse({"detail": "Evaluation barrier timed out"}, status_code=503)
        return response

    return app


def create_erp(settings=None):
    return with_barrier(erp_app, settings, "snapshot-barrier", "/erp/snapshots")


def create_access(settings=None):
    return with_barrier(access_app, settings, "approval-barrier", "/internal/access/approval-grant")
