import asyncio
import unittest
from contextlib import contextmanager, nullcontext
from threading import BoundedSemaphore, Event
from time import monotonic
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx

from nimbusDeskService.agent import engine
from nimbusDeskService.agent.runtime import BudgetError, ModelBudget


URL = "http://model.test/v1"
REQUEST = httpx.Request("POST", URL)


class ReliabilityTest(unittest.TestCase):
    def test_planner_retries_429_503_and_timeout(self):
        for first in (httpx.Response(429, request=REQUEST), httpx.Response(503, request=REQUEST),
                      httpx.ReadTimeout("timeout", request=REQUEST)):
            with self.subTest(first=first), patch("nimbusDeskService.agent.runtime.sleep"):
                transport = Mock()
                transport.post.side_effect = [first, httpx.Response(
                    200, json={"choices": [{"message": {}}]}, request=REQUEST,
                )]
                budget = ModelBudget()
                engine.plan(transport, URL, {"model": "fixture", "messages": []}, budget)
                self.assertEqual((budget.calls, budget.retries), (2, 1))

    def test_stream_failure_after_first_text_does_not_retry(self):
        @contextmanager
        def fake_stream(*args, **kwargs):
            def lines():
                yield 'data: {"choices":[{"delta":{"content":"partial"}}]}'
                raise httpx.ReadTimeout("timeout")
            yield SimpleNamespace(raise_for_status=lambda: None, iter_lines=lines)

        budget = ModelBudget()
        llm = Mock(stream=fake_stream)
        with patch.object(engine, "httpx", SimpleNamespace(
            Client=lambda **kwargs: nullcontext(llm), HTTPError=httpx.HTTPError,
        )):
            output = engine.stream_completion([], URL, "mock", budget)
            self.assertEqual(next(output), "partial")
            with self.assertRaises(httpx.ReadTimeout):
                next(output)
            self.assertEqual((budget.calls, budget.retries), (1, 0))

    def test_model_queue_wait_stops_at_deadline(self):
        slots = BoundedSemaphore(1)
        slots.acquire()
        budget = ModelBudget()
        budget.deadline = monotonic() + 0.05
        with patch("nimbusDeskService.agent.runtime.model_slots", slots):
            with self.assertRaises(BudgetError), budget.model_slot():
                self.fail("Model execution should not start")
        self.assertGreater(budget.model_wait_seconds, 0)
        self.assertEqual(budget.model_execution_seconds, 0)
        slots.release()
        self.assertTrue(slots.acquire(blocking=False))

    def test_limits_and_visible_text(self):
        budget = ModelBudget()
        budget.deadline = 0
        with self.assertRaises(BudgetError):
            budget.before_call(Mock(), {})
        self.assertEqual("".join(engine.visible_text(["<th", "ink>hidden</th", "ink>OK"])), "OK")



class ResponseDeadlineTest(unittest.IsolatedAsyncioTestCase):
    async def test_blocked_worker_does_not_delay_terminal_event(self):
        from nimbusDeskService.agent.api import ChatResponse

        blocked = Event()
        closed = Event()
        async def send(message):
            if message["type"] == "http.response.body":
                outputs.append(message["body"])

        def events():
            blocked.wait(2)
            yield "late text"

        outputs = []
        budget = ModelBudget()
        budget.deadline = monotonic() + 0.1
        run = Mock(request_id="request-id", replay=None)
        response = ChatResponse(events(), run, closed.set, budget)
        try:
            await asyncio.wait_for(
                response({"type": "http", "asgi": {"spec_version": "2.4"}}, None, send), 1,
            )
            self.assertIn(b"budget_exceeded", b"".join(outputs))
            self.assertNotIn(b"late text", b"".join(outputs))
            self.assertFalse(closed.is_set())
        finally:
            blocked.set()
        self.assertTrue(await asyncio.to_thread(closed.wait, 1))
        run.finish.assert_called_once_with("error")
