"""Local durable inbox for one DingTalk installation."""

import os
import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

from app.process_lock import process_lock


@dataclass(frozen=True)
class ChatInput:
    request_id: str
    message_id: str
    tenant_id: str
    chat_id: str
    user_id: str
    text: str = field(repr=False)


@dataclass(frozen=True)
class ReplyTarget:
    url: str = field(repr=False)
    staff_id: str
    expires_at: float
    conversation_type: str = ""


@dataclass(frozen=True)
class Job:
    phase: str
    chat: ChatInput
    target: ReplyTarget
    answer: str = field(repr=False)
    process_attempts: int
    send_attempts: int


class InboxFull(Exception):
    pass


@contextmanager
def single_worker(db_path: Path):
    """Release the process lock automatically if the runner exits or crashes."""
    db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with process_lock(db_path.with_suffix(".lock"), busy_message="同一钉钉收件箱已在使用，请关闭旧进程。"):
        yield


class Inbox:
    ACK_GRACE_SECONDS = 5.0

    def __init__(self, path: Path, *, max_pending: int = 128, clock=time.time):
        self.path = path
        self.max_pending = max_pending
        self.clock = clock
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
        with self._write() as db:
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS inbox (
                    message_id TEXT PRIMARY KEY,
                    request_id TEXT NOT NULL UNIQUE,
                    tenant_id TEXT NOT NULL,
                    chat_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    text TEXT NOT NULL,
                    reply_url TEXT NOT NULL,
                    staff_id TEXT NOT NULL,
                    expires_at REAL NOT NULL,
                    phase TEXT NOT NULL,
                    available_at REAL NOT NULL,
                    process_attempts INTEGER NOT NULL DEFAULT 0,
                    process_status TEXT,
                    answer TEXT NOT NULL DEFAULT '',
                    send_attempts INTEGER NOT NULL DEFAULT 0,
                    send_error TEXT
                )
                """
            )
            db.execute("CREATE INDEX IF NOT EXISTS inbox_due ON inbox (phase, available_at)")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(inbox)")}
            if "conversation_type" not in columns:
                db.execute("ALTER TABLE inbox ADD COLUMN conversation_type TEXT NOT NULL DEFAULT ''")
            if "stream_started" not in columns:
                db.execute("ALTER TABLE inbox ADD COLUMN stream_started INTEGER NOT NULL DEFAULT 0")

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=0.4)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA synchronous = FULL")
        db.execute("PRAGMA secure_delete = ON")
        return db

    @contextmanager
    def _write(self):
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    def accept(
        self, message_id: str, tenant_id: str, chat_id: str, user_id: str, text: str,
        target: ReplyTarget,
    ) -> tuple[str, bool]:
        with self._write() as db:
            existing = db.execute(
                "SELECT request_id FROM inbox WHERE message_id = ?", (message_id,)
            ).fetchone()
            if existing:
                return existing["request_id"], False
            active = db.execute(
                "SELECT COUNT(*) FROM inbox WHERE phase IN ('received', 'pending', 'processing', 'ready', 'sending')"
            ).fetchone()[0]
            if active >= self.max_pending:
                raise InboxFull
            request_id = uuid4().hex
            db.execute(
                """
                INSERT INTO inbox (message_id, request_id, tenant_id, chat_id, user_id, text,
                    reply_url, staff_id, expires_at, phase, available_at, conversation_type)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'received', ?, ?)
                """,
                (
                    message_id, request_id, tenant_id, chat_id, user_id, text,
                    target.url, target.staff_id, target.expires_at, self.clock() + self.ACK_GRACE_SECONDS,
                    target.conversation_type,
                ),
            )
            return request_id, True

    def release(self, request_id: str) -> None:
        with self._write() as db:
            db.execute(
                "UPDATE inbox SET phase = 'pending', available_at = ? "
                "WHERE request_id = ? AND phase = 'received'",
                (self.clock(), request_id),
            )

    def claim(self) -> Job | None:
        with self._write() as db:
            row = db.execute(
                """
                SELECT * FROM inbox
                WHERE phase IN ('received', 'pending', 'ready') AND available_at <= ?
                ORDER BY available_at, rowid LIMIT 1
                """,
                (self.clock(),),
            ).fetchone()
            if row is None:
                return None
            sending = row["phase"] == "ready"
            phase = "sending" if sending else "processing"
            db.execute(
                """
                UPDATE inbox SET phase = ?, process_attempts = process_attempts + ?,
                    send_attempts = send_attempts + ? WHERE request_id = ?
                """,
                (phase, int(not sending), int(sending), row["request_id"]),
            )
            return Job(
                phase,
                ChatInput(
                    row["request_id"], row["message_id"], row["tenant_id"], row["chat_id"],
                    row["user_id"], row["text"],
                ),
                ReplyTarget(row["reply_url"], row["staff_id"], row["expires_at"], row["conversation_type"]),
                row["answer"],
                row["process_attempts"] + int(not sending),
                row["send_attempts"] + int(sending),
            )

    def finish_processing(
        self, request_id: str, status: str, answer: str, *, retry_delay: float | None = None,
    ) -> None:
        phase = "ready" if retry_delay is None else "pending"
        with self._write() as db:
            db.execute(
                """
                UPDATE inbox SET phase = ?, process_status = ?, answer = ?, available_at = ?, stream_started = 0,
                    text = CASE WHEN ? = 'ready' THEN '' ELSE text END,
                    tenant_id = CASE WHEN ? = 'ready' THEN '' ELSE tenant_id END,
                    chat_id = CASE WHEN ? = 'ready' THEN '' ELSE chat_id END,
                    user_id = CASE WHEN ? = 'ready' THEN '' ELSE user_id END
                WHERE request_id = ? AND phase = 'processing'
                """,
                (
                    phase, status, answer, self.clock() + (retry_delay or 0),
                    phase, phase, phase, phase, request_id,
                ),
            )

    def finish_sending(
        self, request_id: str, phase: str, error: str | None, *, delay: float = 0,
    ) -> None:
        with self._write() as db:
            db.execute(
                """
                UPDATE inbox SET phase = ?, send_error = ?, available_at = ?,
                    reply_url = CASE WHEN ? = 'ready' THEN reply_url ELSE '' END,
                    staff_id = CASE WHEN ? = 'ready' THEN staff_id ELSE '' END,
                    answer = CASE WHEN ? = 'ready' THEN answer ELSE '' END
                WHERE request_id = ? AND phase = 'sending'
                """,
                (phase, error, self.clock() + delay, phase, phase, phase, request_id),
            )

    def recover(self) -> tuple[int, int]:
        with self._write() as db:
            resumed = db.execute(
                "UPDATE inbox SET phase = 'pending', available_at = ? "
                "WHERE phase IN ('received', 'processing') AND stream_started = 0",
                (self.clock(),),
            ).rowcount
            unknown = db.execute(
                """
                UPDATE inbox SET phase = 'send_unknown', send_error = 'interrupted_send',
                    reply_url = '', staff_id = '', answer = '', text = '', tenant_id = '', chat_id = '', user_id = ''
                WHERE phase = 'sending' OR (phase = 'processing' AND stream_started = 1)
                """
            ).rowcount
            return resumed, unknown

    def mark_stream_started(self, request_id: str) -> None:
        with self._write() as db:
            changed = db.execute(
                "UPDATE inbox SET stream_started = 1, send_attempts = send_attempts + 1 "
                "WHERE request_id = ? AND phase = 'processing' AND stream_started = 0",
                (request_id,),
            ).rowcount
            if not changed:
                raise sqlite3.OperationalError("stream_outbox_state_unavailable")

    def finish_stream(self, request_id: str, status: str, phase: str, error: str | None) -> None:
        with self._write() as db:
            db.execute(
                """
                UPDATE inbox SET phase = ?, process_status = ?, send_error = ?, reply_url = '', staff_id = '',
                                 answer = '', text = '', tenant_id = '', chat_id = '', user_id = ''
                WHERE request_id = ? AND phase = 'processing' AND stream_started = 1
                """,
                (phase, status, error, request_id),
            )
