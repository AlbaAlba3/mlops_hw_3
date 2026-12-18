from contextlib import closing

import json

from opentelemetry.trace import get_current_span
from qdrant_client import models

from nimbusDeskService.instruments.knowledge_config import (
    CONTEXT_BUDGET,
    INDEX_ALIAS,
    SEARCH_LIMIT,
    embedding_model,
    qdrant_client,
)


class KnowledgeIndexUnavailable(RuntimeError):
    pass


def exact(key, value):
    return models.FieldCondition(key=key, match=models.MatchValue(value=value))


def access_filter(identity):
    allowed = [exact("scope", "public")]
    if identity:
        scopes = ["tenant"]
        if identity["role"] == "operator":
            scopes.append("operator")
        allowed.extend(
            models.Filter(must=[exact("scope", scope), exact("tenant_id", identity["tenant_id"])])
            for scope in scopes
        )
    return models.Filter(
        must=[exact("status", "current"), exact("source_kind", "manual"), models.Filter(should=allowed)],
    )


def search_knowledge(query, identity=None):
    query_filter = access_filter(identity)
    vector = next(iter(embedding_model().query_embed(query)))
    with closing(qdrant_client()) as client:
        index = next(
            (item.collection_name for item in client.get_aliases().aliases if item.alias_name == INDEX_ALIAS), None
        )
        if index is None:
            raise KnowledgeIndexUnavailable()
        result = client.query_points(
            collection_name=index,
            query=vector.tolist(),
            query_filter=query_filter,
            limit=SEARCH_LIMIT,
            with_payload=["document_id", "version", "chunk_id", "title", "text"],
        ).points

    docs = [{**point.payload, "score": point.score} for point in result]
    get_current_span().add_event("knowledge.search", {
        "knowledge.index": index,
        "knowledge.filters": query_filter.model_dump_json(exclude_none=True),
        "knowledge.candidates": json.dumps([(doc["chunk_id"], doc["score"]) for doc in docs]),
    })
    return docs


def select_context(docs, budget=CONTEXT_BUDGET):
    """Keep the highest-ranked fragments that fit the serialized tool result."""
    selected = []
    for doc in docs:
        if len(json.dumps([*selected, doc], ensure_ascii=False)) > budget:
            break
        selected.append(doc)
    return selected
