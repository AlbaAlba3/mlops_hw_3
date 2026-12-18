from nimbusDeskService.api.client.nimbusDeskClient import NimbusDeskClient

#как я понял желательно выделить для инструментов агента в отдельные файлы эти функции
# пока так что-то типо прокси ставлю
def get_ticket(client: NimbusDeskClient, ticket_id: str) -> dict:
    return client.get_ticket(ticket_id)