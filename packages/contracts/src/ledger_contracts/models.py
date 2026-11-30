from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field


class RequestModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Account(RequestModel):
    id: str
    name: str


class Entity(RequestModel):
    id: str
    account_id: str
    currency: str


class Directory(RequestModel):
    accounts: list[Account]
    entities: list[Entity]


class AccountRef(RequestModel):
    account_id: str


class Scope(AccountRef):
    entity_ids: list[str] | None = None


class AccessCheck(Scope):
    operation: Literal["read", "correct_ledger"] = "read"


class Grant(RequestModel):
    account_id: str
    actor_id: str
    role: Literal["buyer", "rep", "analyst", "controller"]
    entity_ids: list[str]
    operation: Literal["read", "correct_ledger"]
    territory: str
    owner_actor_id: str
    authority_revision: str
    clock_at: AwareDatetime
    expires_at: AwareDatetime | None = None


class AccessContext(RequestModel):
    account_id: str
    entities: list[Entity]
    territory: str
    owner_actor_id: str
    authority_revision: str
    clock_at: AwareDatetime


class Delegation(AccountRef):
    starts_at: AwareDatetime
    expires_at: AwareDatetime


class Session(RequestModel):
    id: str
    actor_id: str
    role: Literal["buyer", "rep", "analyst", "controller"]
    territories: list[str] = Field(default_factory=list)
    entity_ids: list[str] = Field(default_factory=list)
    delegations: list[Delegation] = Field(default_factory=list)
    can_execute: bool = False
    can_correct_ledger: bool = False


class Event(BaseModel):
    model_config = ConfigDict(extra="allow")
    id: str
    source: Literal["erp", "crm", "documents"]
    kind: str
    effective_at: AwareDatetime
    recorded_at: AwareDatetime
    account_id: str | None = None
    entity_id: str | None = None


class SnapshotRequest(Scope):
    as_of: str | None = None
    reporting_currency: str | None = None


class EvidenceRequest(Scope):
    evidence_ids: list[str]


class CreditMove(AccountRef):
    event_id: str
    entity_id: str
    credit_id: str
    invoice_id: str
    previous_allocation_id: str
