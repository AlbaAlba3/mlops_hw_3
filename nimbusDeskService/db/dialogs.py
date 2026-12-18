import hashlib
import json
import os
from pathlib import Path
from uuid import uuid4

import psycopg
from fastapi import HTTPException
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb


HISTORY_CHAR_LIMIT = 4000


def connect(**kwargs):
    return psycopg.connect(os.environ["DATABASE_URL"], row_factory=dict_row, **kwargs)


def migrate():
    schema = Path(__file__).with_name("dialogs.sql").read_text(encoding="utf-8-sig")
    with connect() as db:
        db.execute("SELECT pg_advisory_xact_lock(527631904)")
        db.execute(schema)


def owner(identity):
    return identity["tenant_id"], identity["user_id"]


def create_dialog(db, identity):
    return db.execute(
        """
        INSERT INTO dialogs (dialog_id, tenant_id, user_id) VALUES (%s, %s, %s)
        RETURNING dialog_id, created_at
        """,
        (uuid4(), *owner(identity)),
    ).fetchone()


def require_dialog(db, identity, dialog_id):
    dialog = db.execute(
        "SELECT dialog_id, created_at FROM dialogs WHERE dialog_id = %s AND tenant_id = %s AND user_id = %s",
        (dialog_id, *owner(identity)),
    ).fetchone()
    if not dialog:
        raise HTTPException(404, "Диалог не найден")
    return dialog


def completed_turns(db, dialog_id, *, limit):
    rows = db.execute(
        """
        SELECT request_id, question, answer, config, started_at, finished_at FROM dialog_requests
        WHERE dialog_id = %s AND status = 'completed'
        ORDER BY started_at DESC, request_id DESC LIMIT %s
        """,
        (dialog_id, limit),
    ).fetchall()
    return list(reversed(rows))


class ChatRun:
    """Hold a session lock across streaming without keeping a transaction open."""

    def __init__(self, identity, dialog_id, question, key=None, config='baseline'):
        self.db = connect(autocommit=True)
        self.request_id = uuid4()
        self.closed = False
        self.replay = None
        try:
            with self.db.transaction():
                if key:
                    fingerprint = hashlib.sha256(
                        json.dumps([str(dialog_id), question], ensure_ascii=False).encode()
                    ).hexdigest()
                    scope = (*owner(identity), key)
                    self.db.execute(
                        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 1))",
                        (json.dumps(scope),),
                    )
                    existing = self.db.execute(
                        """
                        SELECT k.fingerprint, r.request_id, r.dialog_id, r.status, r.answer, r.proposals, r.config
                        FROM chat_idempotency k JOIN dialog_requests r USING (request_id)
                        WHERE k.tenant_id = %s AND k.user_id = %s AND k.key = %s
                        """,
                        scope,
                    ).fetchone()
                    if existing:
                        if existing["fingerprint"] != fingerprint:
                            raise HTTPException(409, "Ключ уже использован для другого запроса")
                        if existing["status"] == "running":
                            if not self.try_lock(existing["dialog_id"]):
                                raise HTTPException(409, "Запрос уже выполняется")
                            self.db.execute(
                                """
                                UPDATE dialog_requests SET status = 'cancelled', finished_at = now()
                                WHERE request_id = %s AND status = 'running'
                                """, (existing["request_id"],),
                            )
                            existing.update(self.db.execute(
                                "SELECT status, answer, proposals FROM dialog_requests WHERE request_id = %s",
                                (existing["request_id"],),
                            ).fetchone())
                        self.dialog_id = existing["dialog_id"]
                        self.request_id = existing["request_id"]
                        self.replay = existing
                        return
                if dialog_id is None:
                    dialog_id = create_dialog(self.db, identity)["dialog_id"]
                else:
                    require_dialog(self.db, identity, dialog_id)
                self.dialog_id = dialog_id
                if not self.try_lock(dialog_id):
                    raise HTTPException(409, "В этом диалоге уже выполняется запрос")
                self.db.execute(
                    """
                    UPDATE dialog_requests SET status = 'cancelled', finished_at = now()
                    WHERE dialog_id = %s AND status = 'running'
                    """,
                    (dialog_id,),
                )
                self.db.execute(
                    """
                    INSERT INTO dialog_requests (request_id, dialog_id, question, status, config)
                    VALUES (%s, %s, %s, 'running', %s)
                    """,
                    (self.request_id, dialog_id, question, config),
                )
                if key:
                    self.db.execute(
                        "INSERT INTO chat_idempotency VALUES (%s, %s, %s, %s, %s)",
                        (*scope, fingerprint, self.request_id),
                    )
        except BaseException:
            self.db.close()
            raise

    def try_lock(self, dialog_id):
        return self.db.execute(
            "SELECT pg_try_advisory_lock(hashtextextended(%s, 0)) AS acquired", (str(dialog_id),),
        ).fetchone()["acquired"]

    def history(self):
        remaining = HISTORY_CHAR_LIMIT
        messages = []
        for turn in reversed(completed_turns(self.db, self.dialog_id, limit=12)):
            length = len(turn["question"]) + len(turn["answer"])
            if length > remaining:
                break
            messages[:0] = [
                {"role": "user", "content": turn["question"]},
                {"role": "assistant", "content": turn["answer"]},
            ]
            remaining -= length
        return messages

    def latest_proposal(self):
        row = self.db.execute(
            """
            SELECT proposals -> -1 AS proposal
            FROM dialog_requests
            WHERE dialog_id = %s AND proposals <> '[]'::jsonb
            ORDER BY started_at DESC, request_id DESC LIMIT 1
            """,
            (self.dialog_id,),
        ).fetchone()
        return row["proposal"] if row else None

    def record_proposal(self, payload):
        self.db.execute(
            "UPDATE dialog_requests SET proposals = proposals || %s WHERE request_id = %s",
            (Jsonb([payload]), self.request_id),
        )

    def finish(self, status, answer=None):
        self.db.execute(
            """
            UPDATE dialog_requests SET status = %s, answer = %s, finished_at = now()
            WHERE request_id = %s AND status = 'running'
            """,
            (status, answer, self.request_id),
        )

    def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            self.finish("cancelled")
        finally:
            self.db.close()
