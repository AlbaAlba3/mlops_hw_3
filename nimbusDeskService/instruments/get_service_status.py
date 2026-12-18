from nimbusDeskService.api.client.nimbusDeskClient import NimbusDeskClient

#как я понял желательно выделить для инструментов агента в отдельные файлы эти функции
# пока так что-то типо прокси ставлю
def get_service_status(client: NimbusDeskClient, service_id: str) -> dict:
    return client.get_service_status(service_id)