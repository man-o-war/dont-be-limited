import os
from contextlib import asynccontextmanager
from dataclasses import dataclass
from hmac import compare_digest
from pathlib import Path
from typing import Annotated

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from .models import AccessCheck, Grant, Scope


@dataclass(frozen=True)
class Settings:
    database: Path
    erp_url: str
    access_url: str
    control_key: str
    service_key: str = ""
    crm_key: str = ""
    documents_key: str = ""
    crm_url: str = ""
    documents_url: str = ""

    @classmethod
    def from_env(cls):
        return cls(
            database=Path(os.environ["LEDGER_DATABASE"]),
            erp_url=os.environ["LEDGER_ERP_URL"],
            access_url=os.environ["LEDGER_ACCESS_URL"],
            control_key=os.environ.get("LEDGER_CONTROL_KEY", ""),
            service_key=os.environ.get("LEDGER_SERVICE_KEY", ""),
            crm_key=os.environ.get("LEDGER_CRM_KEY", ""),
            documents_key=os.environ.get("LEDGER_DOCUMENTS_KEY", ""),
            crm_url=os.environ.get("LEDGER_CRM_URL", ""),
            documents_url=os.environ.get("LEDGER_DOCUMENTS_URL", ""),
        )


def check_secret(candidate: str | None, secret: str):
    if not secret or not candidate or not compare_digest(candidate.encode(), secret.encode()):
        raise HTTPException(403, "Operation denied")


def bearer_token(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(HTTPBearer(auto_error=False))],
) -> str:
    if credentials is None:
        raise HTTPException(401, "A valid session is required", headers={"WWW-Authenticate": "Bearer"})
    return credentials.credentials


Bearer = Annotated[str, Depends(bearer_token)]


class Runtime:
    def __init__(self, name: str, settings: Settings):
        self.settings = settings

        @asynccontextmanager
        async def lifespan(app):
            async with httpx.AsyncClient(timeout=5, trust_env=False) as client:
                app.state.http = client
                yield

        self.app = FastAPI(title=f"Ledger {name}", lifespan=lifespan)

        @self.app.get("/health")
        def health():
            return {"status": "ok", "service": name}

    def require_control(self, key: Annotated[str | None, Header(alias="X-Ledger-Control")] = None):
        check_secret(key, self.settings.control_key)

    async def post(self, url: str, body, headers):
        try:
            response = await self.app.state.http.post(url, json=body, headers=headers)
        except httpx.HTTPError as exc:
            raise HTTPException(503, "A required service is unavailable") from exc
        if response.status_code in {401, 403}:
            raise HTTPException(
                response.status_code, "Operation denied",
                headers={"WWW-Authenticate": "Bearer"} if response.status_code == 401 else None,
            )
        if response.status_code in {404, 409, 422}:
            raise HTTPException(response.status_code, response.json().get("detail", "Request failed"))
        if response.is_error:
            raise HTTPException(503, "A required service is unavailable")
        return response.json()

    async def authorize(self, token: str, scope: Scope, operation: str = "read") -> Grant:
        body = AccessCheck(account_id=scope.account_id, entity_ids=scope.entity_ids, operation=operation)
        result = await self.post(
            f"{self.settings.access_url}/access/check",
            body.model_dump(mode="json"), {"Authorization": f"Bearer {token}"},
        )
        return Grant.model_validate(result)
