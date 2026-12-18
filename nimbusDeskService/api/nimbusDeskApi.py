import json
import os
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from fastapi import Depends, FastAPI, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from uuid import UUID, uuid4
import psycopg
from psycopg.rows import dict_row
from starlette.concurrency import run_in_threadpool

from nimbusDeskService.api.domain.schemas import (
    AccountDetails,
    ServiceDetails,
    TicketConfirmation,
    TicketCreate,
    TicketDetails,
    TicketProposal,
)

def migrate():
    schema = Path(__file__).resolve().parents[1] / "db" / "init.sql"
    with psycopg.connect(os.environ["DATABASE_URL"]) as connection:
        connection.execute("SELECT pg_advisory_xact_lock(527631905)")
        connection.execute(schema.read_text(encoding="utf-8"))


@asynccontextmanager
async def lifespan(app):
    await run_in_threadpool(migrate)
    yield


app = FastAPI(lifespan=lifespan)
bearer = HTTPBearer(auto_error=False)


with open("data/service_state.json", encoding="utf-8") as file:
    state = json.load(file)

identities = {
    identity["user_id"]: identity
    for identity in state["identities"]
}

accounts = {
    account["tenant_id"]: account
    for account in state["accounts"]
}

user_tokens = {
    "alice": os.environ["ALICE_TOKEN"],
    "boris": os.environ["BORIS_TOKEN"],
}
for user_id in ("anton", "olga"):
    if token := os.getenv(f"{user_id.upper()}_TOKEN"):
        user_tokens[user_id] = token


service_statuses = {
    (item["service_id"], item["region"]): item
    for item in state["service_statuses"]
}

allowed_services = {
    item["service_id"]
    for item in state["service_statuses"]
}

tickets = {
    ticket["ticket_id"]: ticket
    for ticket in state["tickets"]
}

def get_identity(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
):
    if credentials is None:
        raise HTTPException(
            status_code=401,
            detail="Нужен Bearer-токен",
            headers={"WWW-Authenticate": "Bearer"},
        )

    for user_id, expected_token in user_tokens.items():
        if secrets.compare_digest(
            credentials.credentials,
            expected_token,
        ):
            return identities[user_id]

    raise HTTPException(
        status_code=401,
        detail="Недействительный токен",
        headers={"WWW-Authenticate": "Bearer"},
    )


@app.get("/identity")
def get_authenticated_identity(identity: dict = Depends(get_identity)):
    return identity


@app.get("/account", response_model=AccountDetails)
def get_account(identity: dict = Depends(get_identity)):
    tenant_id = identity["tenant_id"]
    account = accounts.get(tenant_id)

    if account is None:
        raise HTTPException(
            status_code=404,
            detail="Аккаунт организации не найден",
        )

    return account

@app.get("/services/{service_id}/status", response_model=ServiceDetails)
def get_service_status(
    service_id: str,
    identity: dict = Depends(get_identity),
):
    if service_id not in allowed_services:
        raise HTTPException(
            status_code=422,
            detail="Недопустимый идентификатор сервиса",
        )

    account = accounts.get(identity["tenant_id"])

    if account is None:
        raise HTTPException(
            status_code=404,
            detail="Аккаунт организации не найден",
        )

    service = service_statuses.get(
        (service_id, account["region"])
    )

    if service is None:
        raise HTTPException(
            status_code=404,
            detail="Нет данных о сервисе в регионе организации",
        )

    return service


@app.get("/tickets/{ticket_id}", response_model=TicketDetails, response_model_exclude_none=True)
def get_ticket(ticket_id: str, identity: dict = Depends(get_identity)):
    ticket = tickets.get(ticket_id)
    if ticket is None:
        try:
            stored_id = UUID(ticket_id)
        except ValueError:
            raise HTTPException(404, "Обращение не найдено") from None

        with psycopg.connect(os.environ["DATABASE_URL"], row_factory=dict_row) as connection:
            ticket = connection.execute(
                """
                SELECT ticket_id::text, tenant_id, user_id, title AS subject, description, status
                FROM tickets
                WHERE ticket_id = %s
                """,
                (stored_id,),
            ).fetchone()

    if (
        ticket is None
        or ticket["tenant_id"] != identity["tenant_id"]
        or (ticket["user_id"] != identity["user_id"] and identity["role"] != "operator")
    ):
        raise HTTPException(404, "Обращение не найдено")
    return ticket


@app.post("/ticket-proposals", response_model=TicketProposal, status_code=201)
def propose_ticket(payload: TicketCreate, identity: dict = Depends(get_identity)):
    proposal_id = uuid4()
    with psycopg.connect(os.environ["DATABASE_URL"]) as connection:
        connection.execute(
            """
            INSERT INTO ticket_proposals (proposal_id, tenant_id, user_id, title, description)
            VALUES (%s, %s, %s, %s, %s)
            """,
            (proposal_id, identity["tenant_id"], identity["user_id"], payload.title, payload.description),
        )
    return TicketProposal(proposal_id=proposal_id, **payload.model_dump())


@app.patch("/ticket-proposals/{proposal_id}", response_model=TicketProposal)
def replace_ticket(proposal_id: UUID, payload: TicketCreate, identity: dict = Depends(get_identity)):
    next_id = uuid4()
    scope = (proposal_id, identity["tenant_id"], identity["user_id"])
    with psycopg.connect(os.environ["DATABASE_URL"], row_factory=dict_row) as connection:
        proposal = connection.execute(
            """
            SELECT ticket_id, superseded_at FROM ticket_proposals
            WHERE proposal_id = %s AND tenant_id = %s AND user_id = %s
            FOR UPDATE
            """, scope,
        ).fetchone()
        if proposal is None:
            raise HTTPException(404, "Черновик обращения не найден")
        if proposal["ticket_id"] is not None or proposal["superseded_at"] is not None:
            raise HTTPException(409, "Черновик уже подтверждён или заменён")
        connection.execute(
            """
            INSERT INTO ticket_proposals (proposal_id, tenant_id, user_id, title, description)
            VALUES (%s, %s, %s, %s, %s)
            """,
            (next_id, *scope[1:], payload.title, payload.description),
        )
        connection.execute(
            "UPDATE ticket_proposals SET superseded_at = now() WHERE proposal_id = %s",
            (proposal_id,),
        )
    return TicketProposal(proposal_id=next_id, **payload.model_dump())


@app.post("/ticket-proposals/{proposal_id}/confirm", response_model=TicketConfirmation)
def confirm_ticket(proposal_id: UUID, identity: dict = Depends(get_identity)):
    tenant_id, user_id = identity["tenant_id"], identity["user_id"]
    with psycopg.connect(os.environ["DATABASE_URL"], row_factory=dict_row) as connection:
        # Keep creation and confirmation in one transaction. Other confirmations
        # of this proposal wait for the first transaction before inspecting it.
        proposal = connection.execute(
            """
            SELECT title, description, ticket_id, superseded_at
            FROM ticket_proposals
            WHERE proposal_id = %s AND tenant_id = %s AND user_id = %s
            FOR UPDATE
            """,
            (proposal_id, tenant_id, user_id),
        ).fetchone()
        if proposal is None:
            raise HTTPException(404, "Черновик обращения не найден")
        if proposal["ticket_id"] is not None:
            return TicketConfirmation(ticket_id=proposal["ticket_id"])
        if proposal["superseded_at"] is not None:
            raise HTTPException(409, "Черновик заменён. Подтвердите новый черновик.")

        ticket_id = uuid4()
        connection.execute(
            """
            INSERT INTO tickets (ticket_id, tenant_id, user_id, idempotency_key, title, description)
            VALUES (%s, %s, %s, %s, %s, %s)
            """,
            (ticket_id, tenant_id, user_id, f"proposal:{proposal_id}", proposal["title"], proposal["description"]),
        )
        connection.execute(
            """
            UPDATE ticket_proposals SET confirmed_at = now(), ticket_id = %s
            WHERE proposal_id = %s
            """,
            (ticket_id, proposal_id),
        )

    return TicketConfirmation(ticket_id=ticket_id)
