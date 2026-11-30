import json

from fastapi import Depends, HTTPException

from ledger_contracts.models import Event, EvidenceRequest
from ledger_contracts.runtime import Bearer, Runtime, Settings
from ledger_contracts.source import PUBLICATION_SQL, publish_events
from ledger_contracts.store import EVENTS_SQL, Store, micros


def create_app(settings: Settings | None = None):
    settings = settings or Settings.from_env()
    runtime = Runtime("Documents", settings)
    app = runtime.app
    store = Store(settings.database, EVENTS_SQL + PUBLICATION_SQL)

    @app.post("/internal/documents/events", dependencies=[Depends(runtime.require_control)])
    async def publish(events: list[Event]):
        return await publish_events(runtime, store, "documents", events)

    @app.post("/documents/evidence")
    async def evidence(request: EvidenceRequest, token: Bearer):
        rows = []
        with store.transaction() as db:
            for evidence_id in dict.fromkeys(request.evidence_ids):
                rows.append(db.execute(
                    """SELECT e.body, e.entity_id, e.recorded
                       FROM events e JOIN published p ON p.id = e.id WHERE e.id = ?""",
                    (evidence_id,),
                ).fetchone())
        grant = await runtime.authorize(token, request)
        cutoff = micros(grant.clock_at)
        if any(not row or row["entity_id"] not in grant.entity_ids or row["recorded"] > cutoff for row in rows):
            raise HTTPException(403, "Operation denied")
        return {"evidence": [json.loads(row["body"]) for row in rows]}

    return app
