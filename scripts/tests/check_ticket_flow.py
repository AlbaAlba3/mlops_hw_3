import json
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import httpx
import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
from fastapi.testclient import TestClient
from opentelemetry.trace import NoOpTracer

from nimbusDeskService.agent import api as agent_api
from nimbusDeskService.agent import engine
from nimbusDeskService.api import nimbusDeskApi as domain_api
from nimbusDeskService.api.client.nimbusDeskClient import NimbusDeskClient


DRAFT = {"title": "Upload fails", "description": "Reproduction: upload a Team attachment."}


class LocalDomainClient(NimbusDeskClient):
    def _request(self, method, path, *, json=None):
        with TestClient(domain_api.app) as client:
            response = client.request(
                method, path, json=json,
                headers={"Authorization": f"Bearer {self.token}"},
            )
        httpx.Response(
            response.status_code,
            request=httpx.Request(method, self.base_url + path),
            content=response.content,
        ).raise_for_status()
        return response.json()


class TicketFlowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        dsn = os.environ["DATABASE_URL"]
        schema_name = f"ticket_flow_test_{uuid4().hex}"
        schema = sql.Identifier(schema_name)
        with psycopg.connect(dsn) as connection:
            connection.execute(sql.SQL("CREATE SCHEMA {}").format(schema))

        def drop_test_schema():
            with psycopg.connect(dsn) as connection:
                connection.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(schema))

        cls.addClassCleanup(drop_test_schema)
        test_dsn = make_conninfo(dsn, options=f"-c search_path={schema_name}")
        with psycopg.connect(test_dsn) as connection:
            connection.execute(Path("nimbusDeskService/db/init.sql").read_text(encoding="utf-8"))
        settings = patch.dict(os.environ, {"DATABASE_URL": test_dsn})
        settings.start()
        cls.addClassCleanup(settings.stop)

    def setUp(self):
        token_patch = patch.dict(
            domain_api.user_tokens,
            {name: f"test-{name}" for name in ("alice", "anton", "olga", "boris")},
            clear=True,
        )
        token_patch.start()
        self.addCleanup(token_patch.stop)
        self.domain = LocalDomainClient("http://domain.test", "test-alice")

    def headers(self, user="alice"):
        return {"Authorization": f"Bearer test-{user}"}

    def test_sse_proposal_confirm_and_retry(self):
        planned_call = {
            "id": "test-call",
            "type": "function",
            "function": {"name": "propose_ticket", "arguments": json.dumps(DRAFT)},
        }

        @contextmanager
        def fake_stream(*args, **kwargs):
            yield SimpleNamespace(
                raise_for_status=lambda: None,
                iter_lines=lambda: iter([
                    'data: {"choices":[{"delta":{"content":"Draft is ready."}}]}',
                    "data: [DONE]",
                ]),
            )

        llm = SimpleNamespace(
            post=unittest.mock.Mock(side_effect=[
                SimpleNamespace(
                    raise_for_status=lambda: None,
                    json=lambda: {"choices": [{"message": {"tool_calls": [planned_call]}}]},
                ),
                SimpleNamespace(
                    raise_for_status=lambda: None,
                    json=lambda: {"choices": [{"message": {"tool_calls": []}}]},
                ),
            ]),
            stream=fake_stream,
        )

        @contextmanager
        def model_client(**kwargs):
            yield llm

        with (
            patch.object(engine, "httpx", SimpleNamespace(Client=model_client)),
            patch.object(agent_api, "NimbusDeskClient", LocalDomainClient),
            patch.object(agent_api, "tracer", NoOpTracer()),
            TestClient(agent_api.app) as agent,
        ):
            response = agent.post("/chat", json={"question": "Please draft a ticket"}, headers=self.headers())
            self.assertEqual(response.status_code, 200)
            events = {
                name.removeprefix("event: "): json.loads(body.removeprefix("data: "))
                for name, body in (block.splitlines() for block in response.text.strip().split("\n\n"))
            }
            proposal_id = events["proposal"]["proposal_id"]
            self.assertEqual(events["proposal"]["status"], "pending_confirmation")
            self.assertEqual(events["finish"]["status"], "completed")
            path = f"/ticket-proposals/{proposal_id}/confirm"
            with psycopg.connect(os.environ["DATABASE_URL"]) as connection:
                count = connection.execute(
                    "SELECT count(*) FROM tickets WHERE idempotency_key = %s",
                    (f"proposal:{proposal_id}",),
                ).fetchone()[0]
            self.assertEqual(count, 0)
            for user in ("anton", "olga", "boris"):
                self.assertEqual(agent.post(path, headers=self.headers(user)).status_code, 404)

            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(lambda _: agent.post(path, headers=self.headers()), range(2)))
            self.assertTrue(all(result.status_code == 200 for result in results))
            self.assertEqual(results[0].json(), results[1].json())

            ticket_id = results[0].json()["ticket_id"]
            with TestClient(domain_api.app) as domain:
                for user, status in (("alice", 200), ("olga", 200), ("anton", 404), ("boris", 404)):
                    read = domain.get(f"/tickets/{ticket_id}", headers=self.headers(user))
                    self.assertEqual(read.status_code, status)
                    if status == 200:
                        self.assertEqual(read.json()["subject"], DRAFT["title"])
                self.assertIn(domain.post("/tickets", headers=self.headers(), json=DRAFT).status_code, (404, 405))

            with psycopg.connect(os.environ["DATABASE_URL"]) as connection:
                count = connection.execute(
                    "SELECT count(*) FROM tickets WHERE idempotency_key = %s",
                    (f"proposal:{proposal_id}",),
                ).fetchone()[0]
            self.assertEqual(count, 1)

    def test_repeat_after_lost_response_and_edits(self):
        proposal = self.domain.propose_ticket(DRAFT)
        proposal_id = proposal["proposal_id"]
        class DropFirstConfirmationResponse(LocalDomainClient):
            dropped = False

            def _request(self, method, path, *, json=None):
                result = super()._request(method, path, json=json)
                if path.endswith("/confirm") and not self.__class__.dropped:
                    self.__class__.dropped = True
                    raise httpx.ReadTimeout("Simulated response loss after commit")
                return result

        path = f"/ticket-proposals/{proposal_id}/confirm"
        with (
            patch.object(agent_api, "NimbusDeskClient", DropFirstConfirmationResponse),
            TestClient(agent_api.app) as agent,
        ):
            dropped = agent.post(path, headers=self.headers())
            self.assertEqual(dropped.status_code, 503)
            retry = agent.post(path, headers=self.headers())
            self.assertEqual(retry.status_code, 200)
            ticket = retry.json()
            self.assertEqual(ticket, self.domain.confirm_ticket(proposal_id))
        edited = self.domain.propose_ticket({**DRAFT, "title": "Updated draft title"})
        self.assertNotEqual(proposal_id, edited["proposal_id"])
        self.assertEqual(self.domain.get_ticket(ticket["ticket_id"])["subject"], DRAFT["title"])
        with psycopg.connect(os.environ["DATABASE_URL"]) as connection:
            draft_ticket = connection.execute(
                "SELECT ticket_id FROM ticket_proposals WHERE proposal_id = %s",
                (edited["proposal_id"],),
            ).fetchone()[0]
        self.assertIsNone(draft_ticket)

    def test_edit_invalidates_previous_proposal(self):
        old = self.domain.propose_ticket(DRAFT)
        updated = {**DRAFT, "description": "Only report.csv is affected."}
        with TestClient(domain_api.app) as app:
            path = f"/ticket-proposals/{old['proposal_id']}"
            self.assertEqual(app.patch(path, json=updated, headers=self.headers("boris")).status_code, 404)
            newer = app.patch(path, json=updated, headers=self.headers())
            self.assertEqual(newer.status_code, 200)
            self.assertEqual(app.post(path + "/confirm", headers=self.headers()).status_code, 409)
            new_path = f"/ticket-proposals/{newer.json()['proposal_id']}/confirm"
            first = app.post(new_path, headers=self.headers()).json()
            self.assertEqual(app.post(new_path, headers=self.headers()).json(), first)
            self.assertEqual(self.domain.get_ticket(first["ticket_id"])["description"], updated["description"])

    def test_chat_edits_existing_draft(self):
        previous = self.domain.propose_ticket(DRAFT)
        with (
            patch.object(agent_api, "NimbusDeskClient", LocalDomainClient),
            patch.object(agent_api, "tracer", NoOpTracer()),
            TestClient(agent_api.app) as agent,
        ):
            run = agent_api.dialogs.ChatRun({"tenant_id": "aurora", "user_id": "alice"}, None, "draft")
            dialog_id = str(run.dialog_id)
            run.record_proposal(previous)
            run.finish("completed", "draft created")
            run.close()
            with patch.object(agent_api, "stream_agent_events", side_effect=AssertionError):
                response = agent.post("/chat", headers=self.headers(), json={
                    "dialog_id": dialog_id,
                    "question": "Измени текст: проблема только с файлом report.csv; новое обращение пока не отправляй.",
                })
            events = {
                name.removeprefix("event: "): json.loads(body.removeprefix("data: "))
                for name, body in (block.splitlines() for block in response.text.strip().split("\n\n"))
            }
            self.assertEqual(events["finish"]["status"], "completed")
            self.assertEqual(events["proposal"]["description"], "проблема только с файлом report.csv")
            rejected = agent.post(f"/ticket-proposals/{previous['proposal_id']}/confirm", headers=self.headers())
            self.assertEqual(rejected.status_code, 409)

    def test_edit_and_confirmation_cannot_both_succeed(self):
        old = self.domain.propose_ticket(DRAFT)
        path = f"/ticket-proposals/{old['proposal_id']}"
        with TestClient(domain_api.app) as app, ThreadPoolExecutor(max_workers=2) as pool:
            edit = pool.submit(app.patch, path, json={**DRAFT, "description": "Revised"}, headers=self.headers())
            confirm = pool.submit(app.post, path + "/confirm", headers=self.headers())
            self.assertEqual(sorted([edit.result().status_code, confirm.result().status_code]), [200, 409])
