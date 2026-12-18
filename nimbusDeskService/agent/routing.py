import re
from typing import Literal


ServiceId = Literal["auth", "upload", "search"]
SERVICE_NAMES = {"auth": "вход", "upload": "загрузка файлов", "search": "поиск"}
SERVICE_PATTERNS = {
    "auth": r"\bauth\b|\bвход\w*|\bавторизац\w*|\bаутентификац\w*",
    "upload": r"\bupload\b|\bзагруз\w*|\bзагружа\w*",
    "search": r"\bsearch\b|\bпоиск\w*",
}
STATUS_PATTERN = r"\b(?:статус\w*|сбо\w*|недоступ\w*|инцидент\w*|работает ли|не работает)\b"
ORGANIZATION_STATUS = r"\bу нас\b|\b(?:в|для) (?:моей|нашей) организаци\w*"
EDIT_PATTERN = r"^\s*(?:пожалуйста,?\s*)?(?:измени|исправь|обнови|замени|поправь|отредактируй)\w*\s+(?:мой\s+)?(?:текст|описание|черновик)(?:\s+(?:обращения|тикета))?\s*(?::|\bна\b)\s*(.+)"


def status_services(question):
    text = question.casefold()
    asks_status = (
        re.search(STATUS_PATTERN, text)
        or re.search(r"\bсейчас\b.*\b(?:работает|доступен|доступна)\b", text)
        or re.search(r"\bесть ли\b.*\bпроблем\w*", text)
    )
    if not asks_status or re.search(r"\b(?:обращени\w*|тикет\w*|черновик\w*|документаци\w*|тариф\w*|лимит\w*|квот\w*)\b", text):
        return []
    return [service for service, pattern in SERVICE_PATTERNS.items() if re.search(pattern, text)]


def replacement_text(question):
    match = re.match(EDIT_PATTERN, question, flags=re.IGNORECASE | re.DOTALL)
    if not match:
        return None
    description = re.split(
        r"[;.!]\s*(?:новое\s+)?обращение\s+(?:пока\s+)?не\s+отправляй\b",
        match[1], maxsplit=1, flags=re.IGNORECASE,
    )[0]
    return description.strip()
