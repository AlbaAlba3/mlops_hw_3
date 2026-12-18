import asyncio
import json
import logging
import os
import re
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from threading import BoundedSemaphore
from time import monotonic
from uuid import UUID

import httpx
from anyio import CancelScope, to_thread
from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from opentelemetry.trace import use_span
from pydantic import BaseModel, ConfigDict, Field

from nimbusDeskService.agent.engine import ToolCallLimit, stream_agent_events
from nimbusDeskService.agent.routing import replacement_text
from nimbusDeskService.agent.telemetry import stage, tracer
from nimbusDeskService.agent.runtime import BudgetError, MAX_PARALLEL, MODEL_MAX_PARALLEL, ModelBudget
from nimbusDeskService.api.client.nimbusDeskClient import NimbusDeskClient
from nimbusDeskService.api.domain.schemas import TicketConfirmation
from nimbusDeskService.db import dialogs, memory


@asynccontextmanager
async def lifespan(app):
    await to_thread.run_sync(dialogs.migrate)
    yield


app = FastAPI(title="NimbusDesk Agent", lifespan=lifespan)
bearer = HTTPBearer(auto_error=False)
logger = logging.getLogger(__name__)
slots = BoundedSemaphore(MAX_PARALLEL)
stream_workers = ThreadPoolExecutor(max_workers=MAX_PARALLEL)


class ChatRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    question: str = Field(min_length=1, max_length=4000)
    dialog_id: UUID | None = None


class MemoryFact(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    text: str = Field(min_length=1, max_length=800)


def sse_event(name: str, data: dict) -> str:
    return f"event: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def get_domain_client(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
) -> NimbusDeskClient:
    if credentials is None:
        raise HTTPException(
            status_code=401,
            detail="Нужен Bearer-токен",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return NimbusDeskClient(
        base_url=os.getenv("NIMBUSDESK_URL", "http://127.0.0.1:8001"),
        token=credentials.credentials,
    )


def get_identity(client: NimbusDeskClient = Depends(get_domain_client)):
    try:
        return client.get_identity()
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 401:
            raise HTTPException(
                401, "Недействительный токен", headers={"WWW-Authenticate": "Bearer"},
            ) from exc
        raise HTTPException(502, "Ошибка проверки токена в NimbusDesk") from exc
    except httpx.RequestError as exc:
        raise HTTPException(503, "API NimbusDesk недоступен") from exc


@app.post("/dialogs", status_code=201)
def create_dialog(identity: dict = Depends(get_identity)):
    with dialogs.connect() as db:
        return dialogs.create_dialog(db, identity)


@app.get("/dialogs")
def list_dialogs(identity: dict = Depends(get_identity)):
    with dialogs.connect() as db:
        return db.execute(
            """
            SELECT dialog_id, created_at FROM dialogs WHERE tenant_id = %s AND user_id = %s
            ORDER BY created_at DESC LIMIT 100
            """,
            dialogs.owner(identity),
        ).fetchall()


@app.get("/dialogs/{dialog_id}")
def get_dialog(dialog_id: UUID, identity: dict = Depends(get_identity)):
    with dialogs.connect() as db:
        dialog = dialogs.require_dialog(db, identity, dialog_id)
        return {**dialog, "turns": dialogs.completed_turns(db, dialog_id, limit=100)}


@app.get("/requests/{request_id}")
def get_request(request_id: UUID, identity: dict = Depends(get_identity)):
    with dialogs.connect() as db:
        params = (request_id, *dialogs.owner(identity))
        row = db.execute(
            """
            SELECT r.request_id, r.dialog_id, r.status, r.started_at, r.finished_at
            FROM dialog_requests r JOIN dialogs d USING (dialog_id)
            WHERE r.request_id = %s AND d.tenant_id = %s AND d.user_id = %s
            """,
            params,
        ).fetchone()
        if not row:
            raise HTTPException(404, "Запрос не найден")
        if row["status"] == "running" and db.execute(
            "SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0)) AS acquired",
            (str(row["dialog_id"]),),
        ).fetchone()["acquired"]:
            row = db.execute(
                """
                UPDATE dialog_requests SET status = 'cancelled', finished_at = now()
                WHERE request_id = %s AND status = 'running'
                RETURNING request_id, dialog_id, status, started_at, finished_at
                """,
                (request_id,),
            ).fetchone() or db.execute(
                "SELECT request_id, dialog_id, status, started_at, finished_at FROM dialog_requests WHERE request_id = %s",
                (request_id,),
            ).fetchone()
        return row


@app.post("/memory", status_code=201)
def create_fact(payload: MemoryFact, identity: dict = Depends(get_identity)):
    return memory.save(identity, payload.text)


@app.get("/memory")
def relevant_facts(
    query: str = Query(min_length=1, max_length=4000),
    identity: dict = Depends(get_identity),
):
    return memory.search(identity, query)


@app.put("/memory/{fact_id}")
def update_fact(fact_id: UUID, payload: MemoryFact, identity: dict = Depends(get_identity)):
    return memory.save(identity, payload.text, fact_id)


@app.delete("/memory/{fact_id}")
def delete_fact(fact_id: UUID, identity: dict = Depends(get_identity)):
    return memory.delete(identity, fact_id)


@app.post("/ticket-proposals/{proposal_id}/confirm", response_model=TicketConfirmation)
def confirm_ticket(proposal_id: UUID, client: NimbusDeskClient = Depends(get_domain_client)):
    try:
        return client.confirm_ticket(str(proposal_id))
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        if status == 401:
            raise HTTPException(401, "Недействительный токен", headers={"WWW-Authenticate": "Bearer"}) from exc
        if status == 404:
            raise HTTPException(404, "Черновик обращения не найден") from exc
        if status == 409:
            raise HTTPException(409, "Черновик заменён. Подтвердите новый черновик.") from exc
        raise HTTPException(502, "Не удалось подтвердить обращение. Повторите подтверждение.") from exc
    except httpx.RequestError as exc:
        raise HTTPException(503, "API NimbusDesk недоступен. Повторите подтверждение.") from exc


class ChatResponse(StreamingResponse):
    def __init__(self, events, run, release=None, budget=None):
        self.budget = budget
        self.pending = None
        self.timed_out = False
        self.release = release
        self.events = events
        self.run = run
        super().__init__(self.iter_events(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})

    async def iter_events(self):
        while True:
            if self.budget is None:
                event = await to_thread.run_sync(next, self.events, None)
            else:
                self.pending = stream_workers.submit(next, self.events, None)
                try:
                    event = await asyncio.wait_for(
                        asyncio.shield(asyncio.wrap_future(self.pending)),
                        timeout=max(0, self.budget.deadline - monotonic()),
                    )
                except TimeoutError:
                    self.timed_out = True
                    self.budget.terminal_status = "budget_exceeded"
                    yield sse_event("finish", {
                        "request_id": str(self.run.request_id), "status": "error",
                        "code": "budget_exceeded", "message": "Истёк срок выполнения запроса",
                    })
                    return
            if event is None:
                return
            yield event

    def close(self):
        try:
            self.events.close()
            if self.timed_out and self.run.replay is None:
                self.run.finish("error")
        finally:
            try:
                self.run.close()
            finally:
                if self.release:
                    self.release()

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            if self.budget is not None:
                self.budget.cancelled.set()
            if self.pending is not None and not self.pending.done():
                self.pending.add_done_callback(lambda future: self.close())
            else:
                with CancelScope(shield=True):
                    await to_thread.run_sync(self.close)


@app.get("/experiment")
def experiment():
    return {
        "config": ModelBudget().profile, "model": os.getenv("MODEL_NAME", "Qwen/Qwen3-8B-AWQ"),
        "chat_max_parallel": MAX_PARALLEL, "model_max_parallel": MODEL_MAX_PARALLEL,
    }


@app.post("/chat")
def chat(
    payload: ChatRequest,
    client: NimbusDeskClient = Depends(get_domain_client),
    identity: dict = Depends(get_identity),
    key: str | None = Header(default=None, alias="Idempotency-Key", min_length=1, max_length=128),
) -> StreamingResponse:
    budget = ModelBudget()
    started = monotonic()
    if not slots.acquire(blocking=False):
        raise HTTPException(429, "Достигнут лимит параллельных запросов", headers={"Retry-After": "1"})
    try:
        run = dialogs.ChatRun(identity, payload.dialog_id, payload.question, key, budget.profile)
    except BaseException:
        slots.release()
        raise
    request_id = str(run.request_id)

    def events() -> Iterator[str]:
        yield sse_event("start", {
            "request_id": request_id, "dialog_id": str(run.dialog_id),
            "replayed": run.replay is not None, "config": run.replay["config"] if run.replay else budget.profile,
        })
        if run.replay is not None:
            budget.terminal_status = "replayed"
            for proposal in run.replay["proposals"]:
                yield sse_event("proposal", proposal)
            if run.replay["answer"]:
                yield sse_event("text", {"text": run.replay["answer"]})
            yield sse_event("finish", {"request_id": request_id, "status": run.replay["status"], "replayed": True})
            return
        first_text = None
        answer = []
        try:
            description = replacement_text(payload.question)
            if description is not None:
                previous = run.latest_proposal()
                if previous and description:
                    budget.remaining()
                    draft = client.replace_ticket(previous["proposal_id"], {
                        "title": previous["title"], "description": description,
                    })
                    events = iter([
                        ("proposal", draft),
                        ("text", {"text": f"Черновик обновлён. Подтвердите новый черновик {draft['proposal_id']}."}),
                    ])
                else:
                    events = iter([("text", {"text": "Для правки нужен черновик в этом диалоге и новое описание."})])
            else:
                with stage("dialog.history") as span:
                    history = run.history()
                    span.set_attribute("dialog.messages", len(history))
                budget.remaining()
                with stage("memory.search") as span:
                    facts = memory.search(identity, payload.question)
                    span.set_attribute("memory.found", len(facts))
                budget.remaining()
                texts = []
                remaining = memory.MEMORY_CHAR_LIMIT
                for fact in facts:
                    if len(fact["text"]) > remaining:
                        break
                    texts.append(fact["text"])
                    budget.memory_ids.append(str(fact["fact_id"]))
                    budget.memory_context.append({
                        "fact_id": str(fact["fact_id"]), "version": fact["version"],
                    })
                    remaining -= len(fact["text"])
                events = stream_agent_events(
                    payload.question,
                    model_url=os.getenv("MODEL_URL", "http://127.0.0.1:8000/v1"),
                    model_name=os.getenv("MODEL_NAME", "Qwen/Qwen3-8B-AWQ"),
                    domain_client=client,
                    history=history,
                    memory=texts,
                    budget=budget,
                )
            for event, data in events:
                budget.remaining()
                if event == "proposal":
                    run.record_proposal(data)
                if event == "text":
                    answer.append(data["text"])
                    if first_text is None and data["text"].strip():
                        first_text = monotonic() - started
                        budget.first_text = first_text
                yield sse_event(event, data)
            budget.remaining()
            stored_answer = re.sub(r"<think>.*?</think>", "", "".join(answer), flags=re.S).strip()
            if not stored_answer:
                raise RuntimeError("Model returned no answer")
            budget.used_citations = re.findall(r"\[([a-zA-Z0-9_-]+ v\d+)\]", stored_answer)
            with stage("dialog.persist", request_status="completed"):
                run.finish("completed", stored_answer)
            budget.terminal_status = "completed"
        except Exception as exc:
            with stage("dialog.persist", request_status="error"):
                run.finish("error")
            if budget.terminal_status != "budget_exceeded":
                budget.terminal_status = type(exc).__name__
            logger.error("Ошибка запроса %s (%s)", request_id, type(exc).__name__)
            failure = {"request_id": request_id, "status": "error", "message": "Не удалось завершить ответ."}
            if isinstance(exc, ToolCallLimit):
                failure.update(code="tool_call_limit", message=str(exc))
            elif isinstance(exc, BudgetError):
                failure.update(code="budget_exceeded", message=str(exc))
            elif isinstance(exc, httpx.HTTPError):
                failure.update(code="model_unavailable", message="Модель временно недоступна.")
            failure["metrics"] = metrics(budget, started, first_text)
            yield sse_event("finish", failure)
            return
        yield sse_event("finish", {
            "request_id": request_id, "status": "completed",
            "metrics": metrics(budget, started, first_text),
        })

    def traced_events() -> Iterator[str]:
        span = tracer.start_span("chat.stream")
        span.set_attribute("nimbusdesk.request_id", request_id)
        span.set_attribute("nimbusdesk.profile", budget.profile)
        span.set_attribute("chat.question_chars", len(payload.question))
        iterator = events()
        try:
            while True:
                with use_span(span, end_on_exit=False):
                    event = next(iterator, None)
                if event is None:
                    break
                yield event
        finally:
            iterator.close()
            span.set_attribute("chat.status", budget.terminal_status)
            span.set_attribute("chat.elapsed_seconds", monotonic() - started)
            span.set_attribute("chat.model_calls", budget.calls)
            span.set_attribute("chat.retries", budget.retries)
            span.set_attribute("chat.selected_chunks", budget.selected_chunks)
            span.set_attribute("chat.used_citations", budget.used_citations)
            span.set_attribute("chat.memory_versions", [
                f"{item['fact_id']}:{item['version']}" for item in budget.memory_context
            ])
            if budget.first_text is not None:
                span.set_attribute("chat.ttft_seconds", budget.first_text)
            span.end()

    return ChatResponse(traced_events(), run, slots.release, budget)


def metrics(budget, started, first_text):
    return {**budget.metrics(), "ttft_seconds": first_text, "elapsed_seconds": monotonic() - started}
