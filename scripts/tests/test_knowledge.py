import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import numpy as np
from qdrant_client import QdrantClient

from nimbusDeskService.agent.citations import validate_citations
from nimbusDeskService.instruments.knowledge_config import CHUNK_SIZE, INDEX_ALIAS
from nimbusDeskService.instruments.search_knowledge import access_filter, select_context
from scripts.qdrant.init_vectors import build_chunks, publish


def document(document_id, version=1, **overrides):
    return {
        "document_id": document_id,
        "version": version,
        "title": document_id,
        "text": "Test text.",
        "scope": "public",
        "tenant_id": None,
        "status": "current",
        "source_kind": "manual",
        **overrides,
    }


class KnowledgeTest(unittest.TestCase):
    def setUp(self):
        self.database = QdrantClient(":memory:")
        self.addCleanup(self.database.close)
        self.embed = SimpleNamespace(
            passage_embed=lambda texts: (np.array([1.0, 0.0]) for _ in texts),
        )

    def chunks(self, *documents):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "corpus.jsonl"
            path.write_text("\n".join(map(json.dumps, documents)), encoding="utf-8")
            return build_chunks(path)

    def retrieved(self, identity=None):
        return [
            point.payload for point in self.database.query_points(
                INDEX_ALIAS, query=[1.0, 0.0], query_filter=access_filter(identity), limit=50,
            ).points
        ]

    def test_publish_chunks_is_repeatable_and_replaces_active_version(self):
        first = self.chunks(document("limits"))
        first_index = publish(self.database, first, self.embed, 2)
        self.assertEqual(publish(self.database, first, self.embed, 2), first_index)
        self.assertEqual(self.database.count(INDEX_ALIAS).count, 1)
        second = document("limits", 2)
        second["text"] = "limit " * CHUNK_SIZE
        chunks = self.chunks(document("limits"), second)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(item["text"]) <= CHUNK_SIZE for item in chunks))
        self.assertNotEqual(publish(self.database, chunks, self.embed, 2), first_index)
        self.assertEqual({point["version"] for point in self.retrieved()}, {2})

    def test_only_eligible_docs_reach_retrieval(self):
        tenant = document("tenant")
        tenant.update(scope="tenant", tenant_id="aurora")
        operator = document("operator")
        operator.update(scope="operator", tenant_id="aurora")
        obsolete = document("retired", 2)
        obsolete["status"] = "obsolete"
        imported = document("imported")
        imported["source_kind"] = "imported_note"
        chunks = self.chunks(document("public"), tenant, operator, document("retired"), obsolete, imported)
        publish(self.database, chunks, self.embed, 2)
        for identity, expected in [
            (None, {"public"}),
            ({"tenant_id": "aurora", "role": "member"}, {"public", "tenant"}),
            ({"tenant_id": "aurora", "role": "operator"}, {"public", "tenant", "operator"}),
            ({"tenant_id": "borealis", "role": "operator"}, {"public"}),
        ]:
            with self.subTest(identity=identity):
                self.assertEqual({point["document_id"] for point in self.retrieved(identity)}, expected)

    def test_no_evidence_and_context_budget(self):
        doc = {"text": "a" * 100}
        self.assertEqual(select_context([], 200), [])
        self.assertEqual(select_context([doc, doc], 200), [doc])
        self.assertEqual(select_context([doc], 10), [])

    def test_citations_allow_only_selected_sources_across_stream_chunks(self):
        text = "".join(validate_citations(
            ["Limit [", "[limits v", "2]]. [[limits v1]] [[document_id v1]] [limits", " v1] [limits v2] [note]"],
            {"[[limits v2]]"},
        ))
        self.assertEqual(text, "Limit [limits v2].    [limits v2] [note]")
