"""Persist scoped turns and resolve a short follow-up within its own conversation."""

import json
import re
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from app.rag.index import open_db


@dataclass(frozen=True)
class ConversationKey:
    tenant: str
    conversation: str
    user: str

    def fields(self) -> tuple[str, str, str]:
        return self.tenant, self.conversation, self.user


class ConversationMemory:
    def __init__(self, path: Path):
        self.path = path
        with closing(open_db(path)) as db, db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS chat_turns (
                    request_id TEXT PRIMARY KEY, tenant TEXT NOT NULL, conversation TEXT NOT NULL,
                    user TEXT NOT NULL, question TEXT NOT NULL, effective_question TEXT NOT NULL,
                    status TEXT NOT NULL, answer TEXT NOT NULL, sources TEXT NOT NULL,
                    model TEXT, usage TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE INDEX IF NOT EXISTS turn_scope ON chat_turns(tenant, conversation, user);
                """
            )

    def resolve(self, key: ConversationKey, query: str) -> str:
        short = re.sub(r"[\s!！?？。]", "", query)
        if not re.fullmatch(r"(?:那|请|能不能|可以)?(?:再详细讲讲|再说详细一点|再详细说说|换种方式说|换个说法)", short):
            return query
        if not all(key.fields()):
            return ""
        with closing(open_db(self.path)) as db:
            row = db.execute(
                """
                SELECT effective_question FROM chat_turns
                WHERE tenant = ? AND conversation = ? AND user = ? AND status = 'answered'
                ORDER BY rowid DESC LIMIT 1
                """,
                key.fields(),
            ).fetchone()
        return row["effective_question"] if row else ""

    def save(
        self, request_id: str, key: ConversationKey, query: str, effective_query: str, status: str,
        answer: str, source_ids: list[str], model: str | None, usage: dict[str, int] | None,
    ) -> None:
        with closing(open_db(self.path)) as db, db:
            db.execute(
                """
                INSERT INTO chat_turns(request_id, tenant, conversation, user, question, effective_question,
                                       status, answer, sources, model, usage)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(request_id) DO UPDATE SET status=excluded.status, answer=excluded.answer,
                    sources=excluded.sources, model=excluded.model, usage=excluded.usage
                """,
                (request_id, *key.fields(), query, effective_query, status, answer, json.dumps(source_ids),
                 model, json.dumps(usage) if usage is not None else None),
            )
