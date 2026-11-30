from fastapi import HTTPException

from .models import Event
from .runtime import Runtime
from .store import Store, append_event


# Keep free-form text in the owning process.
PUBLISHED_FIELDS = {
    "crm": {
        "territory_set": {"territory", "owner_actor_id"},
        "activity_note": set(),
    },
    "documents": {
        "base_terms": {"term_days"},
        "amendment_approved": {"term_days"},
        "amendment_pending": {"term_days", "terms_start_on"},
        "amendment_withdrawn": {"amendment_id"},
        "dispute_opened": {"invoice_id", "amount_minor"},
        "dispute_closed": {"dispute_id"},
        "correspondence": set(),
    },
}
PUBLICATION_SQL = """
CREATE TABLE IF NOT EXISTS published (id TEXT PRIMARY KEY REFERENCES events(id));
"""


async def publish_events(runtime: Runtime, store: Store, source: str, events: list[Event]):
    allowed = PUBLISHED_FIELDS[source]
    with store.transaction(write=True) as db:
        for event in events:
            if event.source != source or event.kind not in allowed:
                raise HTTPException(422, "Event does not belong to this source")
            append_event(db, event, event.account_id)

    projected = [
        event.model_dump(
            mode="json", exclude_none=True,
            include=set(Event.model_fields) | allowed[event.kind],
        )
        for event in events
    ]
    revisions = await runtime.post(
        f"{runtime.settings.erp_url}/internal/erp/publish", projected,
        {"X-Ledger-Service": runtime.settings.service_key},
    )
    with store.transaction(write=True) as db:
        db.executemany("INSERT OR IGNORE INTO published VALUES (?)", [(event.id,) for event in events])
    return revisions
