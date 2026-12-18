from nimbusDeskService.api.client.nimbusDeskClient import NimbusDeskClient

#как я понял желательно выделить для инструментов агента в отдельные файлы эти функции
# пока так что-то типо прокси ставлю
def get_account(client: NimbusDeskClient) -> dict:
    return client.get_account()