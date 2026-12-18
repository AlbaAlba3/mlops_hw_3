import json

import httpx
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, field_validator
from qdrant_client.http.exceptions import ResponseHandlingException, UnexpectedResponse

from nimbusDeskService.agent.routing import ServiceId
from nimbusDeskService.api.client.nimbusDeskClient import NimbusDeskClient
from nimbusDeskService.api.domain.schemas import (
    AccountDetails,
    ServiceDetails,
    TicketCreate,
    TicketDetails,
    TicketProposal,
)
from nimbusDeskService.instruments.get_account import get_account
from nimbusDeskService.instruments.get_service_status import get_service_status
from nimbusDeskService.instruments.get_ticket import get_ticket
from nimbusDeskService.instruments.search_knowledge import KnowledgeIndexUnavailable, search_knowledge


class ToolArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class SearchArgs(ToolArgs):
    query: str = Field(min_length=1)


class ServiceStatusArgs(ToolArgs):
    service_id: ServiceId

    @field_validator("service_id", mode="before")
    @classmethod
    def normalize_service_id(cls, value):
        return value.strip().casefold() if isinstance(value, str) else value


class TicketArgs(ToolArgs):
    ticket_id: str = Field(min_length=1)


class KnowledgeFragment(BaseModel):
    document_id: str
    version: int
    chunk_id: str
    title: str
    text: str
    score: float


ARGUMENTS = {
    "search_knowledge": SearchArgs,
    "get_account": ToolArgs,
    "get_service_status": ServiceStatusArgs,
    "get_ticket": TicketArgs,
    "propose_ticket": TicketCreate,
}

RESULTS = {
    "search_knowledge": TypeAdapter(list[KnowledgeFragment]),
    "get_account": TypeAdapter(AccountDetails),
    "get_service_status": TypeAdapter(ServiceDetails),
    "get_ticket": TypeAdapter(TicketDetails),
    "propose_ticket": TypeAdapter(TicketProposal),
}

ERROR_MESSAGES = {
    "unknown_tool": "Инструмент недоступен.",
    "invalid_arguments": "Аргументы инструмента не соответствуют схеме.",
    "duplicate_call": "Инструмент с этими аргументами уже вызывался.",
    "not_found_or_forbidden": "Данные не найдены или недоступны.",
    "service_unavailable": "Сервис инструмента временно недоступен.",
    "invalid_result": "Сервис вернул результат неверного формата.",
}


def tool_error(code: str) -> dict:
    return {"error": {"code": code, "message": ERROR_MESSAGES[code]}}


def dispatch_tool(
    name: str,
    arguments_json: str,
    *,
    client: NimbusDeskClient,
    seen: set[tuple[str, str]] | None = None,
) -> dict | list:
    schema = ARGUMENTS.get(name)
    if schema is None:
        return tool_error("unknown_tool")
    try:
        args = schema.model_validate_json(arguments_json)
    except ValidationError:
        return tool_error("invalid_arguments")

    if seen is not None:
        signature = (name, json.dumps(args.model_dump(), sort_keys=True))
        if signature in seen:
            return tool_error("duplicate_call")
        seen.add(signature)

    try:
        match args:
            case SearchArgs(query=query):
                result = search_knowledge(query, client.get_identity())
            case ServiceStatusArgs(service_id=service_id):
                result = get_service_status(client, service_id)
            case TicketArgs(ticket_id=ticket_id):
                result = get_ticket(client, ticket_id)
            case TicketCreate():
                result = client.propose_ticket(args.model_dump())
            case _:
                result = get_account(client)
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        if status in {401, 403, 404}:
            return tool_error("not_found_or_forbidden")
        if status in {400, 422}:
            return tool_error("invalid_arguments")
        return tool_error("service_unavailable")
    except (httpx.RequestError, KnowledgeIndexUnavailable, ResponseHandlingException, UnexpectedResponse):
        return tool_error("service_unavailable")
    except ValueError:
        return tool_error("invalid_result")

    adapter = RESULTS[name]
    try:
        return adapter.dump_python(adapter.validate_python(result), mode="json", exclude_none=True)
    except ValidationError:
        return tool_error("invalid_result")
