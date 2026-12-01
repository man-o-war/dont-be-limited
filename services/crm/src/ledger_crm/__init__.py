from fastapi import Depends, HTTPException
from pydantic import Field

from ledger_contracts.models import Directory, Event, RequestModel, Scope
from ledger_contracts.runtime import Bearer, Runtime, Settings
from ledger_contracts.source import PUBLICATION_SQL, publish_events
from ledger_contracts.store import DIRECTORY_SQL, EVENTS_SQL, Store, seed_directory


class ResolveRequest(RequestModel):
    reference: str = Field(min_length=1)
    mentioned_ids: list[str] = Field(default_factory=list)


def create_app(settings: Settings | None = None):
    settings = settings or Settings.from_env()
    runtime = Runtime("CRM", settings)
    app = runtime.app
    store = Store(settings.database, DIRECTORY_SQL + EVENTS_SQL + PUBLICATION_SQL)

    @app.post("/internal/crm/bootstrap", dependencies=[Depends(runtime.require_control)])
    def bootstrap(directory: Directory):
        with store.transaction(write=True) as db:
            seed_directory(db, directory)
        return {"status": "ok"}

    @app.post("/internal/crm/events", dependencies=[Depends(runtime.require_control)])
    async def events(records: list[Event]):
        return await publish_events(runtime, store, "crm", records)

    @app.post("/crm/resolve")
    async def resolve(request: ResolveRequest, token: Bearer):
        reference = request.reference.strip().casefold()
        mentions = {value.casefold() for value in request.mentioned_ids}
        with store.transaction() as db:
            rows = db.execute(
                """SELECT a.id, a.name, e.id AS entity_id
                   FROM accounts a LEFT JOIN entities e ON e.account_id = a.id AND lower(e.id) = ?
                   WHERE lower(a.id) = ? OR lower(a.name) = ? OR e.id IS NOT NULL
                   ORDER BY a.id""",
                (reference, reference, reference),
            ).fetchall()
            explicit_targets = {
                row["id"]: [
                    entity["id"] for entity in db.execute(
                        "SELECT id FROM entities WHERE account_id = ? ORDER BY id", (row["id"],),
                    ) if entity["id"].casefold() in mentions
                ]
                for row in rows
            } if mentions else {}
        if not rows:
            # Verify the session without returning directory matches.
            await runtime.authorize(token, Scope(account_id=""))
            raise HTTPException(403, "Operation denied")
        matches = []
        for row in rows:
            entities = explicit_targets.get(row["id"]) or ([row["entity_id"]] if row["entity_id"] else None)
            try:
                grant = await runtime.authorize(
                    token, Scope(account_id=row["id"], entity_ids=entities),
                )
            except HTTPException as exc:
                if exc.status_code != 403:
                    raise
                continue
            matches.append({
                "account_id": row["id"], "name": row["name"],
                "entity_ids": grant.entity_ids, "territory": grant.territory,
                "owner_actor_id": grant.owner_actor_id,
                "authority_revision": grant.authority_revision,
            })
        if not matches:
            raise HTTPException(403, "Operation denied")
        return {"matches": matches}

    return app
