from nimbusDeskService.api.domain.schemas import TicketCreate


def tool_schema(
    name: str,
    description: str,
    properties: dict,
    required: list[str],
) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": required,
                "additionalProperties": False,
            },
        },
    }


TOOLS = [
    tool_schema(
        name="search_knowledge",
        description="Найти правила, лимиты и инструкции в документации NimbusDesk.",
        properties={
            "query": {
                "type": "string",
                "minLength": 1,
                "description": "Поисковый запрос по документации.",
            },
        },
        required=["query"],
    ),
    tool_schema(
        name="get_account",
        description="Получить фактический тариф и параметры организации пользователя.",
        properties={},
        required=[],
    ),
    tool_schema(
        name="get_service_status",
        description="Проверить текущее состояние сервиса в регионе пользователя.",
        properties={
            "service_id": {
                "type": "string",
                "minLength": 1,
                "enum": ["auth", "upload", "search"],
                "description": "auth — вход и авторизация, upload — загрузка файлов, search — поиск.",
            },
        },
        required=["service_id"],
    ),
    tool_schema(
        name="get_ticket",
        description="Получить состояние обращения по его идентификатору.",
        properties={
            "ticket_id": {
                "type": "string",
                "minLength": 1,
                "description": "Идентификатор обращения, например T200.",
            },
        },
        required=["ticket_id"],
    ),
    tool_schema(
        name="propose_ticket",
        description=(
            "Подготовить черновик обращения на просьбу пользователя. "
            "Пользователь подтвердит черновик отдельной командой интерфейса."
        ),
        properties=TicketCreate.model_json_schema()["properties"],
        required=["title", "description"],
    ),
]
