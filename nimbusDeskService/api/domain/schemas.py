from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class TicketCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    title: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1, max_length=5000)


class TicketProposal(TicketCreate):
    proposal_id: UUID
    status: str = "pending_confirmation"


class TicketConfirmation(BaseModel):
    ticket_id: UUID


class TicketDetails(BaseModel):
    ticket_id: str
    user_id: str
    tenant_id: str
    subject: str
    description: str
    status: str
    service_id: str | None = None
    priority: str | None = None


class AccountDetails(BaseModel):
    tenant_id: str
    name: str
    plan: str
    region: str
    storage_used_gib: float
    storage_limit_gib: float


class ServiceDetails(BaseModel):
    service_id: str
    region: str
    status: str
    incident_id: str | None
    description: str
