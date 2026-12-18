import logging
from contextlib import closing
from uuid import NAMESPACE_URL, uuid4, uuid5

from fastapi import HTTPException
from qdrant_client import models
from qdrant_client.http.exceptions import ResponseHandlingException, UnexpectedResponse

from nimbusDeskService.db.dialogs import connect, owner
from nimbusDeskService.instruments.knowledge_config import (
    EMBEDDING_MODEL,
    embedding_model,
    qdrant_client,
)


COLLECTION = "user_memory_v1"
MEMORY_LIMIT = 3
MEMORY_CHAR_LIMIT = 1600
INDEX_ERRORS = (OSError, ValueError, RuntimeError, ResponseHandlingException, UnexpectedResponse)
logger = logging.getLogger(__name__)


def point_id(fact):
    return str(uuid5(NAMESPACE_URL, f"nimbus-memory:{fact['fact_id']}:{fact['version']}"))


def upsert(fact):
    with closing(qdrant_client()) as client:
        if not client.collection_exists(COLLECTION):
            try:
                client.create_collection(
                    COLLECTION,
                    vectors_config=models.VectorParams(
                        size=client.get_embedding_size(EMBEDDING_MODEL),
                        distance=models.Distance.COSINE,
                    ),
                )
            except UnexpectedResponse:
                if not client.collection_exists(COLLECTION):
                    raise
        vector = next(iter(embedding_model().passage_embed([fact["text"]])))
        client.upsert(COLLECTION, [models.PointStruct(id=point_id(fact), vector=vector.tolist())], wait=True)


def save(identity, text, fact_id=None):
    with connect() as db:
        if fact_id is None:
            fact = db.execute(
                """
                INSERT INTO memory_facts (fact_id, tenant_id, user_id, text)
                VALUES (%s, %s, %s, %s) RETURNING fact_id, version, text
                """,
                (uuid4(), *owner(identity), text),
            ).fetchone()
        else:
            fact = db.execute(
                """
                UPDATE memory_facts SET text = %s, version = version + 1
                WHERE fact_id = %s AND tenant_id = %s AND user_id = %s AND deleted_at IS NULL
                RETURNING fact_id, version, text
                """,
                (text, fact_id, *owner(identity)),
            ).fetchone()
            if not fact:
                raise HTTPException(404, "Факт не найден")
    # PostgreSQL is authoritative even when this vector write fails.
    try:
        upsert(fact)
    except INDEX_ERRORS:
        logger.warning("Не удалось индексировать версию факта %s", fact["fact_id"])
        return {**fact, "indexed": False}
    return {**fact, "indexed": True}


def delete(identity, fact_id):
    with connect() as db:
        row = db.execute(
            """
            UPDATE memory_facts SET deleted_at = now(), version = version + 1
            WHERE fact_id = %s AND tenant_id = %s AND user_id = %s AND deleted_at IS NULL
            RETURNING fact_id, version
            """,
            (fact_id, *owner(identity)),
        ).fetchone()
    if not row:
        raise HTTPException(404, "Факт не найден")
    return {**row, "deleted": True}


def search(identity, query):
    with connect() as db:
        active = db.execute(
            """
            SELECT fact_id, version FROM memory_facts
            WHERE tenant_id = %s AND user_id = %s AND deleted_at IS NULL
            """,
            owner(identity),
        ).fetchall()
    if not active:
        return []
    by_point = {point_id(fact): fact for fact in active}
    try:
        with closing(qdrant_client()) as client:
            if not client.collection_exists(COLLECTION):
                return []
            vector = next(iter(embedding_model().query_embed(query)))
            hits = client.query_points(
                COLLECTION, query=vector.tolist(), limit=MEMORY_LIMIT, with_payload=False,
                query_filter=models.Filter(must=[models.HasIdCondition(has_id=list(by_point))]),
            ).points
    except INDEX_ERRORS:
        logger.warning("Векторный поиск по памяти недоступен")
        return []

    ids = [by_point[str(hit.id)]["fact_id"] for hit in hits]
    with connect() as db:
        current = db.execute(
            """
            SELECT fact_id, version, text FROM memory_facts
            WHERE tenant_id = %s AND user_id = %s AND deleted_at IS NULL AND fact_id = ANY(%s)
            """,
            (*owner(identity), ids),
        ).fetchall()
    current_by_point = {point_id(fact): fact for fact in current}
    return [current_by_point[str(hit.id)] for hit in hits if str(hit.id) in current_by_point]


def rebuild():
    with connect() as db:
        active = db.execute(
            "SELECT fact_id, version, text FROM memory_facts WHERE deleted_at IS NULL"
        ).fetchall()
    for fact in active:
        upsert(fact)
    return len(active)


if __name__ == "__main__":
    print(f"Indexed active facts: {rebuild()}")
