import os
from functools import lru_cache

from fastembed import TextEmbedding
from qdrant_client import QdrantClient


INDEX_ALIAS = "knowledge_active"
EMBEDDING_MODEL = "intfloat/multilingual-e5-large"
CHUNK_SIZE = 700
SEARCH_LIMIT = 3
CONTEXT_BUDGET = 4500


@lru_cache(maxsize=1)
def embedding_model():
    return TextEmbedding(
        model_name=EMBEDDING_MODEL,
        cache_dir=os.getenv("FASTEMBED_CACHE_PATH"),
    )


def qdrant_client():
    return QdrantClient(
        url=os.getenv("QDRANT_URL", "http://127.0.0.1:6333"),
        trust_env=False,
    )
