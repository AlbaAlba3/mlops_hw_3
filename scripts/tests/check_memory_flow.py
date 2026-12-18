import asyncio
import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import numpy as np
from fastapi.testclient import TestClient
from opentelemetry.trace import NoOpTracer
from psycopg import sql
from psycopg.conninfo import make_conninfo
from qdrant_client import QdrantClient
from starlette.requests import ClientDisconnect

from nimbusDeskService.agent import api
from nimbusDeskService.db import dialogs, memory


ALICE = {"tenant_id": "aurora", "user_id": "alice", "role": "user"}
BORIS = {"tenant_id": "borealis", "user_id": "boris", "role": "user"}
AUTH = {"Authorization": "Bearer test-alice"}
OTHER = {"Authorization": "Bearer test-boris"}


class MemoryFlowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        dsn = os.environ["DATABASE_URL"]
        schema_name = f"memory_test_{uuid4().hex}"
        schema = sql.Identifier(schema_name)
        with dialogs.connect() as db:
            db.execute(sql.SQL("CREATE SCHEMA {}").format(schema))

        def cleanup():
            with dialogs.connect() as db:
                db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(schema))

        cls.addClassCleanup(cleanup)
        env = patch.dict(os.environ, {"DATABASE_URL": make_conninfo(dsn, options=f"-c search_path={schema_name}")})
        env.start()
        cls.addClassCleanup(env.stop)

    def setUp(self):
        cache = tempfile.TemporaryDirectory()
        self.addCleanup(cache.cleanup)
        self.index_path = cache.name
        self.calls = []
        self.failure = False

        def model_stream(question, **kwargs):
            self.calls.append(kwargs)
            yield "text", {"text": "Partial" if self.failure else f"Answer: {question}"}
            if self.failure:
                raise RuntimeError("Simulated interruption")

        embed = SimpleNamespace(
            passage_embed=lambda texts: (np.ones(1024, dtype=np.float32) for _ in texts),
            query_embed=lambda query: iter([np.ones(1024, dtype=np.float32)]),
        )
        self.enterContext(patch.object(memory, "embedding_model", return_value=embed))
        self.enterContext(patch.object(memory, "qdrant_client", side_effect=lambda: QdrantClient(path=self.index_path)))
        self.enterContext(patch.object(api, "stream_agent_events", side_effect=model_stream))
        self.enterContext(patch.object(api, "tracer", NoOpTracer()))

        original = api.app.dependency_overrides.copy()
        def restore_dependencies():
            api.app.dependency_overrides.clear()
            api.app.dependency_overrides.update(original)

        self.addCleanup(restore_dependencies)

        def fake_domain(credentials=api.Depends(api.bearer)):
            identity = ALICE if credentials.credentials == "test-alice" else BORIS
            return SimpleNamespace(get_identity=lambda: identity)

        api.app.dependency_overrides[api.get_domain_client] = fake_domain

    def send(self, client, question, dialog_id=None, auth=AUTH):
        payload = {"question": question}
        if dialog_id:
            payload["dialog_id"] = dialog_id
        response = client.post("/chat", headers=auth, json=payload)
        self.assertEqual(response.status_code, 200)
        events = {}
        for block in response.text.strip().split("\n\n"):
            event, data = block.splitlines()
            events[event[7:]] = json.loads(data[6:])
        return events["start"], events["finish"]

    def test_persistent_history_and_error(self):
        with TestClient(api.app) as client:
            start, end = self.send(client, "first")
            dialog_id = start["dialog_id"]
            self.assertEqual(end["status"], "completed")
            self.failure = True
            broken, end = self.send(client, "failed", dialog_id)
            self.assertEqual(end["status"], "error")
            status = client.get(f"/requests/{broken['request_id']}", headers=AUTH).json()
            self.assertEqual(status["status"], "error")

        with TestClient(api.app) as client:
            self.failure = False
            self.send(client, "third", dialog_id)
            self.assertEqual(
                self.calls[-1]["history"],
                [{"role": "user", "content": "first"}, {"role": "assistant", "content": "Answer: first"}],
            )
            turns = client.get(f"/dialogs/{dialog_id}", headers=AUTH).json()["turns"]
            self.assertEqual([turn["question"] for turn in turns], ["first", "third"])
            self.assertEqual(client.get(f"/dialogs/{dialog_id}", headers=OTHER).status_code, 404)
            self.assertEqual(client.get(f"/requests/{start['request_id']}", headers=OTHER).status_code, 404)
            self.assertEqual(client.post("/chat", headers=OTHER, json={
                "question": "foreign", "dialog_id": dialog_id,
            }).status_code, 404)

    def test_memory_versions_isolation_and_rebuild(self):
        with TestClient(api.app) as client:
            first, _ = self.send(client, "first dialog")
            fact = client.post("/memory", headers=AUTH, json={"text": "Prefers Ubuntu"}).json()
            self.assertTrue(fact["indexed"])
            fact_id = fact["fact_id"]
            self.assertEqual(fact["version"], 1)

        with TestClient(api.app) as client:
            second, _ = self.send(client, "Which OS?", auth=AUTH)
            self.assertNotEqual(first["dialog_id"], second["dialog_id"])
            self.assertEqual(self.calls[-1]["memory"], ["Prefers Ubuntu"])
            self.send(client, "Which OS?", auth=OTHER)
            self.assertEqual(self.calls[-1]["memory"], [])
            self.assertEqual(client.put(f"/memory/{fact_id}", headers=OTHER, json={"text": "foreign"}).status_code, 404)
            with patch.object(memory, "upsert", side_effect=OSError("index unavailable")):
                edited = client.put(f"/memory/{fact_id}", headers=AUTH, json={"text": "Prefers Fedora"}).json()
            self.assertEqual(edited["version"], 2)
            self.assertFalse(edited["indexed"])
            self.assertEqual(client.get("/memory", headers=AUTH, params={"query": "OS"}).json(), [])
            self.assertEqual(memory.rebuild(), 1)
            facts = client.get("/memory", headers=AUTH, params={"query": "OS"}).json()
            self.assertEqual([row["text"] for row in facts], ["Prefers Fedora"])
            self.assertTrue(client.delete(f"/memory/{fact_id}", headers=AUTH).json()["deleted"])
            self.assertEqual(memory.rebuild(), 0)
            self.send(client, "Which OS?")
            self.assertEqual(self.calls[-1]["memory"], [])

    def test_same_dialog_conflict_and_recovery(self):
        with TestClient(api.app) as client:
            dialog_id = client.post("/dialogs", headers=AUTH).json()["dialog_id"]
            running = dialogs.ChatRun(ALICE, dialog_id, "will be cancelled")
            try:
                self.assertEqual(client.get(f"/requests/{running.request_id}", headers=AUTH).json()["status"], "running")
                self.assertEqual(client.post("/chat", headers=AUTH, json={
                    "question": "parallel", "dialog_id": dialog_id,
                }).status_code, 409)
                self.send(client, "separate dialog")
            finally:
                # A dead process drops the database session without saving a final state.
                running.db.close()
            self.assertEqual(client.get(f"/requests/{running.request_id}", headers=AUTH).json()["status"], "cancelled")
            self.send(client, "retry", dialog_id)

    def test_client_disconnect_does_not_store_partial_answer(self):
        with TestClient(api.app) as client:
            run = dialogs.ChatRun(ALICE, None, "unfinished")

            def events():
                yield api.sse_event("text", {"text": "partial"})

            async def fail_on_body(message):
                if message["type"] == "http.response.body":
                    raise OSError("client disconnected")

            async def disconnected():
                response = api.ChatResponse(events(), run)
                await response({"type": "http", "asgi": {"spec_version": "2.4"}}, None, fail_on_body)

            with self.assertRaises(ClientDisconnect):
                asyncio.run(disconnected())
            self.assertEqual(client.get(f"/requests/{run.request_id}", headers=AUTH).json()["status"], "cancelled")
            self.assertEqual(client.get(f"/dialogs/{run.dialog_id}", headers=AUTH).json()["turns"], [])


    def test_chat_key_replays_and_conflicts(self):
        with TestClient(api.app) as client:
            auth = {**AUTH, "Idempotency-Key": "reliability-key"}
            first, _ = self.send(client, "original", auth=auth)
            repeated, _ = self.send(client, "original", auth=auth)
            self.assertTrue(repeated["replayed"])
            self.assertEqual(first["request_id"], repeated["request_id"])
            self.assertEqual(len(self.calls), 1)
            self.assertEqual(client.post("/chat", headers=auth, json={"question": "different"}).status_code, 409)
            other, _ = self.send(client, "different", auth={**OTHER, "Idempotency-Key": "reliability-key"})
            self.assertNotEqual(first["request_id"], other["request_id"])
