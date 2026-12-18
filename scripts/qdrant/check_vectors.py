from nimbusDeskService.instruments.search_knowledge import search_knowledge


def main():
    docs = search_knowledge("Можно загрузить файл 800 МиБ на тарифе Team?")
    if not docs or docs[0]["document_id"] != "upload_limits":
        raise SystemExit(f"Unexpected result: {docs}")
    for doc in docs:
        print(f'{doc["chunk_id"]} score={doc["score"]:.3f}: {doc["title"]}')


if __name__ == "__main__":
    main()
