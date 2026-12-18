from contextlib import closing

import argparse
import hashlib
import json
import textwrap
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from qdrant_client import models

from nimbusDeskService.instruments.knowledge_config import (
    CHUNK_SIZE,
    EMBEDDING_MODEL,
    INDEX_ALIAS,
    embedding_model,
    qdrant_client,
)


def build_chunks(path):
    latest = {}
    seen = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        document = json.loads(line)
        document_id, version = document["document_id"], document["version"]
        if (document_id, version) in seen:
            raise ValueError(f"Duplicate document version: {document_id} v{version}")
        seen.add((document_id, version))
        if document_id not in latest or version > latest[document_id]["version"]:
            latest[document_id] = document

    chunks = []
    for document_id, document in sorted(latest.items()):
        if document["status"] != "current" or document["source_kind"] != "manual":
            continue
        paragraphs = document["text"].splitlines()
        fragments = [
            fragment
            for paragraph in paragraphs
            for fragment in textwrap.wrap(paragraph, width=CHUNK_SIZE)
        ]
        for number, fragment in enumerate(fragments):
            chunks.append({
                **document,
                "text": fragment,
                "chunk_id": f"{document_id}:v{document['version']}:{number}",
            })
    return chunks


def publish(client, chunks, embed, vector_size):
    fingerprint = hashlib.sha256(
        json.dumps([EMBEDDING_MODEL, chunks], sort_keys=True).encode()
    ).hexdigest()
    collection = f"knowledge_{fingerprint}"
    alias = next(
        (item for item in client.get_aliases().aliases if item.alias_name == INDEX_ALIAS),
        None,
    )
    if alias and alias.collection_name == collection:
        return collection

    if chunks:
        points = [
            models.PointStruct(
                id=str(uuid5(NAMESPACE_URL, chunk["chunk_id"])),
                vector=vector.tolist(),
                payload=chunk,
            )
            for chunk, vector in zip(
                chunks,
                embed.passage_embed([f"{chunk['title']}\n{chunk['text']}" for chunk in chunks]),
                strict=True,
            )
        ]
    else:
        points = []

    if not client.collection_exists(collection):
        client.create_collection(
            collection,
            vectors_config=models.VectorParams(size=vector_size, distance=models.Distance.COSINE),
        )
    for offset in range(0, len(points), 64):
        client.upsert(collection, points=points[offset:offset + 64], wait=True)

    alias = next(
        (item for item in client.get_aliases().aliases if item.alias_name == INDEX_ALIAS),
        None,
    )
    operations = []
    if alias:
        operations.append(models.DeleteAliasOperation(
            delete_alias=models.DeleteAlias(alias_name=INDEX_ALIAS),
        ))
    operations.append(models.CreateAliasOperation(create_alias=models.CreateAlias(
        collection_name=collection, alias_name=INDEX_ALIAS,
    )))
    client.update_collection_aliases(operations)
    return collection


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--corpus", type=Path, default=Path("data/knowledge.jsonl"))
    args = parser.parse_args()
    chunks = build_chunks(args.corpus)
    with closing(qdrant_client()) as client:
        collection = publish(client, chunks, embedding_model(), client.get_embedding_size(EMBEDDING_MODEL))
        actual_count = client.count(collection, exact=True).count
    print(f"Active index: {collection}; fragments: {actual_count}")


if __name__ == "__main__":
    main()
