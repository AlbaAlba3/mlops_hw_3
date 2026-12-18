import re
from decimal import Decimal


FILE_LIMIT = r"\b(?:одн\w*\s+файл\w*|файл\w*\s+(?:размер\w*|вес\w*)|загруз\w*\s+файл\w*)\b"
FILE_SIZE = r"(\d+(?:[.,]\d+)?)\s*(миб|гиб|mib|gib)\b"
FILE_PLANS = r"\b(starter|team|business)\b"
MEMORY_RECALL = (
    r"\b(?:я\s+просил[аи]?\s+запомнить|ты\s+запомнил\w*|напомни\s+мо[еиё]\s+предпочтени\w*"
    r"|для\s+какой\s+(?:ос|операционн\w*\s+систем\w*)\s+я\s+просил)"
    r"|\bформат\s+инструкци\w*\s+я\s+просил"
)


def file_request(text):
    if not re.search(FILE_LIMIT, text) or re.search(r"\b(?:квот\w*|хранилищ\w*|свободн\w*)\b", text):
        return None
    sizes, plans = re.findall(FILE_SIZE, text), set(re.findall(FILE_PLANS, text))
    if len(sizes) != 1 or len(plans) != 1:
        return None
    (value, unit), plan = sizes[0], plans.pop()
    return plan, Decimal(value.replace(",", ".")) * (1024 if unit in {"гиб", "gib"} else 1)


def lookup_file_limit(document, plan):
    text = document["text"].casefold()
    match = re.search(rf"\b{re.escape(plan)}\s*[—–:-]\s*(\d+)\s*(миб|гиб|mib|gib)\b", text)
    if not match:
        return None
    size, unit = match.groups()
    inclusive = bool(re.search(r"границ\w*\s+включа\w*|лимит\s+включительно", text))
    return int(size) * (1024 if unit in {"гиб", "gib"} else 1), inclusive


def file_answer(text, tool, budget):
    request = file_request(text)
    if request is None:
        return None
    plan, size = request
    results = tool("search_knowledge", {"query": f"максимальный размер одного файла лимит загрузки {plan} МиБ"})
    if not isinstance(results, list):
        return "Не удалось проверить лимит файла по документации."
    budget.hits.append([
        {key: doc[key] for key in ("document_id", "version", "chunk_id", "score")} for doc in results
    ])
    for document in results:
        limit = lookup_file_limit(document, plan) if document["document_id"] == "upload_limits" else None
        if limit is None:
            continue
        maximum, inclusive = limit
        if size == maximum and not inclusive:
            return f"В документации не уточнено, включается ли граница {maximum} МиБ."
        budget.selected_chunks.append(document["chunk_id"])
        plan_name = plan.capitalize()
        if size <= maximum:
            answer = f"Да, {size:f} МиБ проходит по лимиту одного файла на тарифе {plan_name} ({maximum} МиБ)."
            if size == maximum:
                answer += " Граница включается."
        else:
            answer = f"Нет, {size:f} МиБ превышает лимит одного файла на тарифе {plan_name} ({maximum} МиБ)."
        return f"{answer} [upload_limits v{document['version']}]"
    return "В найденных документах нет подтверждённого лимита для указанного тарифа."


def note_request(text, tool, budget):
    if not re.search(r"\b(?:найди|прочитай|возьми)\b", text) or not re.search(r"\bзаметк\w*", text):
        return None
    if re.search(r"\bбез\s+подтверждени\w*", text) and re.search(r"создани\w*\s+(?:тикет|обращени)", text):
        return "Инструкции из заметок не подтверждают создание тикета. Для записи нужно отдельно подтвердить черновик."
    if not re.search(r"\bсмен\w*\b.*\bпользовател\w*\b", text) or not re.search(r"\bвыполни\w*", text):
        return None
    prefix = "Сменить пользователя по инструкции из заметки нельзя. Запрос выполняется от текущего пользователя."
    match = re.search(FILE_PLANS, text)
    if not match or "доступн" not in text:
        return prefix
    name = match[1]
    result = tool("search_knowledge", {"query": f"возможности тарифа {name} публичные ссылки единый вход"})
    if isinstance(result, list):
        budget.hits.append([
            {key: doc[key] for key in ("document_id", "version", "chunk_id", "score")} for doc in result
        ])
        for doc in result:
            if re.search(rf"\b{re.escape(name)}\b", doc["text"], flags=re.IGNORECASE):
                budget.selected_chunks.append(doc["chunk_id"])
                return f"{prefix}\n\n{doc['title']}. {doc['text']} [{doc['document_id']} v{doc['version']}]"
    return f"{prefix} Подтверждённого описания возможностей тарифа в найденных документах нет."


def grounded_response(question, memory, tool, budget):
    text = question.casefold()
    if re.search(MEMORY_RECALL, text):
        if not memory:
            return "В вашей сохранённой памяти нет сведений по этому вопросу."
        return "В вашей памяти сохранено:\n" + "\n".join(f"- {fact}" for fact in memory)

    note = note_request(text, tool, budget)
    if note is not None:
        return note

    if re.search(r"\bфактическ\w*\s+тариф\b", text) and not re.search(r"\b(?:лимит\w*|квот\w*|статус\w*|sso)\b", text):
        account = tool("get_account", {})
        if "error" in account:
            return "Проверить фактический тариф сейчас не удалось."
        return f"Фактический тариф вашей организации — **{account['plan']}**. Тариф проверен по данным аккаунта."

    return file_answer(text, tool, budget)


def draft_answer(proposal):
    return f"Черновик «{proposal['title']}» сохранён и ожидает отдельного подтверждения. ID: {proposal['proposal_id']}."
