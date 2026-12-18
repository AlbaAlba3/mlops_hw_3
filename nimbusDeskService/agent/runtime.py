import json
import os
from contextlib import contextmanager
from threading import BoundedSemaphore, Event
from time import monotonic, sleep

import httpx


PROFILES = {"baseline": "", "candidate": (
    "Перед числовым ответом сопоставь тариф, единицы измерения и актуальную версию источника. "
    "Для общей нормы используй документацию, для фактического тарифа организации используй HTTP API."
)}
DEADLINE_SECONDS = float(os.getenv("CHAT_DEADLINE_SECONDS", "90"))
MAX_PARALLEL = int(os.getenv("CHAT_MAX_PARALLEL", "4"))
MODEL_MAX_PARALLEL = int(os.getenv("MODEL_MAX_PARALLEL", "1"))
model_slots = BoundedSemaphore(MODEL_MAX_PARALLEL)
MAX_MODEL_CALLS = 8
MAX_INPUT_CHARS = 18000
MAX_OUTPUT_TOKENS = 1024
MAX_ATTEMPTS = 2


class BudgetError(RuntimeError):
    pass


class ModelBudget:
    def __init__(self):
        self.cancelled = Event()
        self.terminal_status = "cancelled"
        self.first_text = None
        self.deadline = monotonic() + DEADLINE_SECONDS
        self.calls = self.retries = 0
        self.prompt_tokens = self.completion_tokens = 0
        self.usage_reports = 0
        self.tools = []
        self.hits = []
        self.memory_ids = []
        self.memory_context = []
        self.selected_chunks = []
        self.used_citations = []
        self.model_wait_seconds = self.model_execution_seconds = 0.0
        self.profile = os.getenv("AGENT_CONFIG", "baseline")
        if self.profile not in PROFILES:
            raise ValueError(f"Unknown AGENT_CONFIG: {self.profile}")

    def remaining(self):
        remaining = self.deadline - monotonic()
        if remaining <= 0 or self.cancelled.is_set():
            raise BudgetError("Истёк срок выполнения запроса")
        return remaining

    @contextmanager
    def model_slot(self):
        started = monotonic()
        try:
            while not model_slots.acquire(timeout=min(0.1, self.remaining())):
                pass
        finally:
            self.model_wait_seconds += monotonic() - started
        started = monotonic()
        try:
            self.remaining()
            yield
        finally:
            self.model_execution_seconds += monotonic() - started
            model_slots.release()

    def before_call(self, llm, payload):
        if len(json.dumps(payload, ensure_ascii=False)) > MAX_INPUT_CHARS:
            raise BudgetError("Превышен размер входа модели")
        if self.calls >= MAX_MODEL_CALLS:
            raise BudgetError("Превышен лимит обращений к модели")
        self.calls += 1
        # The same client is used by existing test doubles and the sync iterator.
        if isinstance(llm, httpx.Client):
            llm.timeout = httpx.Timeout(min(30, self.remaining()))
        else:
            self.remaining()

    def retry(self, exc, attempt):
        temporary = isinstance(exc, (httpx.TimeoutException, httpx.NetworkError)) or (
            isinstance(exc, httpx.HTTPStatusError)
            and (exc.response.status_code == 429 or exc.response.status_code >= 500)
        )
        self.remaining()
        if not temporary or attempt + 1 >= MAX_ATTEMPTS or self.calls >= MAX_MODEL_CALLS:
            return False
        delay = 0.2
        if isinstance(exc, httpx.HTTPStatusError):
            try:
                delay = max(delay, float(exc.response.headers.get("Retry-After", delay)))
            except ValueError:
                pass
        if delay >= self.remaining():
            return False
        self.retries += 1
        sleep(delay)
        return True

    def observe(self, packet):
        usage = packet.get("usage")
        if usage and isinstance(usage.get("prompt_tokens"), int) and isinstance(usage.get("completion_tokens"), int):
            self.usage_reports += 1
            self.prompt_tokens += usage["prompt_tokens"]
            self.completion_tokens += usage["completion_tokens"]

    def metrics(self):
        return {
            "config": self.profile, "model_calls": self.calls, "retries": self.retries,
            "prompt_tokens_reported": self.prompt_tokens if self.usage_reports else None,
            "completion_tokens_reported": self.completion_tokens if self.usage_reports else None,
            "usage_reports": self.usage_reports,
            "tools": self.tools, "retrieval_hits": self.hits, "memory_ids": self.memory_ids,
            "selected_chunks": self.selected_chunks, "used_citations": self.used_citations,
            "memory_context": self.memory_context,
            "model_wait_seconds": self.model_wait_seconds,
            "model_execution_seconds": self.model_execution_seconds,
        }
