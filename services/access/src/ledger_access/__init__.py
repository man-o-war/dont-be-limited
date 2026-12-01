from secrets import token_urlsafe
from typing import Annotated

from fastapi import Depends, Header, HTTPException

from ledger_contracts.models import AccessCheck, AccessContext, ApprovalGrantRequest, Grant, Session
from ledger_contracts.runtime import Bearer, Runtime, Settings, check_secret
from ledger_contracts.store import Store, encode


SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    token TEXT NOT NULL UNIQUE,
    body TEXT NOT NULL
);
"""


def create_app(settings: Settings | None = None):
    settings = settings or Settings.from_env()
    runtime = Runtime("Access", settings)
    app = runtime.app
    store = Store(settings.database, SCHEMA)

    @app.post("/internal/access/bootstrap", dependencies=[Depends(runtime.require_control)])
    def bootstrap(sessions: list[Session]):
        tokens = {}
        with store.transaction(write=True) as db:
            for session in sessions:
                body = encode(session.model_dump(mode="json"))
                row = db.execute("SELECT token, body FROM sessions WHERE id = ?", (session.id,)).fetchone()
                if row and row["body"] != body:
                    raise HTTPException(409, "Session seed differs from existing state")
                if row:
                    tokens[session.id] = row["token"]
                else:
                    token = token_urlsafe(32)
                    db.execute("INSERT INTO sessions VALUES (?, ?, ?)", (session.id, token, body))
                    tokens[session.id] = token
        return tokens

    def load_session(token):
        with store.transaction() as db:
            row = db.execute("SELECT body FROM sessions WHERE token = ?", (token,)).fetchone()
        if row is None:
            raise HTTPException(401, "A valid session is required", headers={"WWW-Authenticate": "Bearer"})
        return Session.model_validate_json(row["body"])

    @app.post("/access/session")
    def session_identity(token: Bearer):
        return {"actor_id": load_session(token).actor_id}

    @app.post("/access/check", response_model=Grant)
    async def check(request: AccessCheck, token: Bearer):
        return await scoped_grant(request, load_session(token))

    @app.post("/internal/access/approval-grant", response_model=Grant)
    async def approval_grant(
        request: ApprovalGrantRequest,
        key: Annotated[str | None, Header(alias="X-Ledger-Service")] = None,
    ):
        check_secret(key, settings.service_key)
        with store.transaction() as db:
            row = db.execute("SELECT body FROM sessions WHERE id = ?", (request.session_id,)).fetchone()
        if row is None:
            raise HTTPException(403, "Operation denied")
        session = Session.model_validate_json(row["body"])
        return await scoped_grant(
            AccessCheck(account_id=request.account_id, entity_ids=request.entity_ids, operation="approve_terms"),
            session,
        )

    async def scoped_grant(request: AccessCheck, session: Session):
        if request.operation == "correct_ledger" and (
            session.role not in {"analyst", "controller"} or not session.can_correct_ledger
        ):
            raise HTTPException(403, "Operation denied")
        if request.operation == "assess_terms" and session.role != "rep":
            raise HTTPException(403, "Operation denied")
        if request.operation == "view_proposal" and session.role == "buyer":
            raise HTTPException(403, "Operation denied")
        if request.operation in {"approve_terms", "execute_terms"} and (
            session.role not in {"analyst", "controller"}
            or (request.operation == "execute_terms" and not session.can_execute)
        ):
            raise HTTPException(403, "Operation denied")
        result = await runtime.post(
            f"{settings.erp_url}/internal/erp/context", {"account_id": request.account_id},
            {"X-Ledger-Service": settings.service_key},
        )
        context = AccessContext.model_validate(result)
        expires_at = None
        account_entities = {entity.id for entity in context.entities}
        if session.role == "buyer":
            allowed = account_entities.intersection(session.entity_ids)
        elif context.territory in session.territories:
            allowed = account_entities
        elif request.operation in {"approve_terms", "execute_terms"}:
            raise HTTPException(403, "Operation denied")
        else:
            expirations = [
                grant.expires_at for grant in session.delegations
                if grant.account_id == request.account_id
                and grant.starts_at <= context.clock_at < grant.expires_at
            ]
            allowed = account_entities if expirations else set()
            expires_at = max(expirations, default=None)

        requested = allowed if request.entity_ids is None else set(request.entity_ids)
        if not requested or not requested.issubset(allowed):
            raise HTTPException(403, "Operation denied")
        return Grant(
            account_id=request.account_id, actor_id=session.actor_id, session_id=session.id, role=session.role,
            entity_ids=sorted(requested), operation=request.operation,
            territory=context.territory, owner_actor_id=context.owner_actor_id,
            authority_revision=context.authority_revision,
            clock_at=context.clock_at, expires_at=expires_at,
        )

    return app
