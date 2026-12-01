import json
from datetime import datetime

from fastapi import HTTPException

from ledger_contracts.models import Event, Grant
from ledger_contracts.store import micros


def demo_state(db):
    row = db.execute("SELECT body FROM demo WHERE id = 1").fetchone()
    if row is None:
        raise HTTPException(404, "Demo is not initialized")
    return json.loads(row["body"])


def clock(state):
    return datetime.fromisoformat(state["clock_at"])


def projection_state(db):
    state = demo_state(db)
    version = db.execute(
        "SELECT id, suspension_scope FROM policy_versions ORDER BY rowid DESC LIMIT 1"
    ).fetchone()
    if version:
        state["policy"].update(id=version["id"], interest_suspension_scope=version["suspension_scope"])
    return state


def active_territory(db, account_id, now):
    row = db.execute(
        """SELECT body FROM events WHERE kind = 'territory_set' AND account_id = ?
           AND effective <= ? AND recorded <= ? ORDER BY effective DESC, seq DESC LIMIT 1""",
        (account_id, micros(now), micros(now)),
    ).fetchone()
    if row is None:
        raise HTTPException(403, "Operation denied")
    return Event.model_validate_json(row["body"])


def require_current_grant(db, grant: Grant, now: datetime):
    if grant.expires_at is not None and grant.expires_at <= now:
        raise HTTPException(403, "Operation denied")
    territory = active_territory(db, grant.account_id, now)
    if grant.authority_revision != territory.id:
        raise HTTPException(409, "Authority changed during the request")


def account_revision(db, account_id):
    return db.execute(
        "SELECT coalesce(max(seq), 0) FROM events WHERE account_id = ?", (account_id,),
    ).fetchone()[0]
