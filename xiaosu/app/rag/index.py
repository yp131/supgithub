"""Store active document revisions, vectors, and import state in SQLite."""

import math
import sqlite3
import struct
from collections.abc import Callable
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Literal
from uuid import uuid4

from app.process_lock import ProcessLockBusy, process_lock

from .embeddings import EmbeddingProvider, normalize
from .ingest import MAX_SOURCE_BYTES, DocumentFormat, DocumentImportError, document_format, read_document
from .markdown import Paragraph, split_markdown, split_text


@dataclass(frozen=True)
class Source:
    chunk_id: str
    name: str
    revision: str
    paragraph: Paragraph


@dataclass(frozen=True)
class Hit:
    source: Source
    score: float


@dataclass(frozen=True)
class IndexedDocument:
    name: str
    revision: str
    chunks: int
    changed: bool


@dataclass(frozen=True)
class DocumentEntry:
    name: str
    format: DocumentFormat
    status: Literal["pending", "indexed", "failed"]
    revision: str | None
    chunks: int
    error: str | None


def open_db(path: Path, *, read_only: bool = False) -> sqlite3.Connection:
    target = path.resolve().as_uri() + "?mode=ro" if read_only else path
    db = sqlite3.connect(target, uri=read_only, timeout=2)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    return db


def source_from_row(row: sqlite3.Row) -> Source:
    return Source(
        row["id"], row["name"], row["revision"],
        Paragraph(row["heading"], row["text"], row["start_offset"], row["end_offset"],
                  row["first_line"], row["last_line"]),
    )


def list_documents(path: Path) -> list[DocumentEntry]:
    if not path.exists():
        return []
    with closing(open_db(path, read_only=True)) as db:
        db.execute("BEGIN")
        tables = {row["name"] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        if not {"documents", "chunks"} <= tables:
            return []
        active = {row["name"]: row for row in db.execute(
            """
            SELECT d.name, d.revision, COUNT(c.id) AS chunks
            FROM documents d LEFT JOIN chunks c USING(revision)
            GROUP BY d.name, d.revision
            """
        )}
        attempts = {}
        if "document_imports" in tables:
            attempts = {row["name"]: row for row in db.execute("SELECT name, status, error FROM document_imports")}
    entries = []
    for name in sorted(active.keys() | attempts.keys()):
        document = active.get(name)
        attempt = attempts.get(name)
        entries.append(DocumentEntry(
            name, document_format(name), attempt["status"] if attempt else "indexed",
            document["revision"] if document else None, document["chunks"] if document else 0,
            attempt["error"] if attempt else None,
        ))
    return entries


class KnowledgeIndex:
    parse_version = "markdown-paragraphs-v1"

    def __init__(self, path: Path, embedder: EmbeddingProvider):
        self.embedder = embedder
        self.signature = f"{embedder.signature}/{self.parse_version}"
        self.vector = struct.Struct(f"<{embedder.dimensions}f")
        path = path.resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(open_db(path)) as db, db:
            # A missing file's aliases may resolve fully only after SQLite creates it.
            self.path = path.resolve(strict=True)
            # executescript can commit a transaction opened before the script.
            db.executescript(
                """
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS documents (
                    name TEXT PRIMARY KEY, revision TEXT UNIQUE NOT NULL, digest TEXT NOT NULL,
                    signature TEXT NOT NULL, source TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS chunks (
                    id TEXT PRIMARY KEY, revision TEXT NOT NULL REFERENCES documents(revision) ON DELETE CASCADE,
                    heading TEXT NOT NULL, text TEXT NOT NULL,
                    start_offset INTEGER NOT NULL, end_offset INTEGER NOT NULL,
                    first_line INTEGER NOT NULL, last_line INTEGER NOT NULL, vector BLOB NOT NULL
                );
                CREATE INDEX IF NOT EXISTS chunk_revision ON chunks(revision);
                CREATE TABLE IF NOT EXISTS document_imports (
                    name TEXT PRIMARY KEY, attempt_id TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('pending', 'failed')),
                    error TEXT
                );
                CREATE TABLE IF NOT EXISTS knowledge_meta (key TEXT PRIMARY KEY);
                """
            )
        self._recover_imports()

    @contextmanager
    def _attempt_lock(self, attempt_id: str):
        # Each attempt ID is used once. Releasing it permits startup recovery.
        path = self.path.with_name(f"{self.path.name}.{attempt_id}.lock")
        acquired = False
        try:
            with process_lock(path):
                acquired = True
                yield
        finally:
            if acquired:
                with suppress(OSError):
                    path.unlink(missing_ok=True)

    def _recover_imports(self) -> None:
        with self.write() as db:
            pending = db.execute("SELECT attempt_id FROM document_imports WHERE status = 'pending'").fetchall()
            for row in pending:
                attempt_id = row["attempt_id"]
                try:
                    with self._attempt_lock(attempt_id):
                        db.execute(
                            "UPDATE document_imports SET status = 'failed', error = 'document_import_interrupted' "
                            "WHERE attempt_id = ? AND status = 'pending'",
                            (attempt_id,),
                        )
                except ProcessLockBusy:
                    continue

    @contextmanager
    def write(self):
        with closing(open_db(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    @staticmethod
    def name_for(name: str) -> str:
        if not name or len(name) > 150 or any(char in name for char in "/\\\r\n\0"):
            raise DocumentImportError("invalid_document_name")
        document_format(name)
        return name

    def upsert(self, name: str, source: str) -> IndexedDocument:
        return self._import_document(name, lambda: source)

    def upsert_file(self, path: Path) -> IndexedDocument:
        return self._import_document(path.name, lambda: read_document(path))

    def _import_document(self, name: str, read: Callable[[], str]) -> IndexedDocument:
        name = self.name_for(name)
        attempt_id = uuid4().hex
        with self._attempt_lock(attempt_id):
            return self._run_import(name, read, attempt_id)

    def _run_import(self, name: str, read: Callable[[], str], attempt_id: str) -> IndexedDocument:
        with self.write() as db:
            db.execute(
                """
                INSERT INTO document_imports (name, attempt_id, status) VALUES (?, ?, 'pending')
                ON CONFLICT(name) DO UPDATE SET attempt_id = excluded.attempt_id, status = 'pending', error = NULL
                """,
                (name, attempt_id),
            )
        try:
            return self._index_document(name, read(), attempt_id)
        except Exception as error:
            code = str(error) if isinstance(error, DocumentImportError) else "document_indexing_failed"
            with self.write() as db:
                db.execute(
                    "UPDATE document_imports SET status = 'failed', error = ? WHERE name = ? AND attempt_id = ?",
                    (code, name, attempt_id),
                )
            if isinstance(error, DocumentImportError):
                raise
            raise DocumentImportError(code) from error

    @staticmethod
    def _finish_import(db: sqlite3.Connection, name: str, attempt_id: str, expected: str | None) -> None:
        observed = db.execute("SELECT revision FROM documents WHERE name = ?", (name,)).fetchone()
        removed = db.execute(
            "DELETE FROM document_imports WHERE name = ? AND attempt_id = ? AND status = 'pending'",
            (name, attempt_id),
        )
        if not removed.rowcount or (observed["revision"] if observed else None) != expected:
            raise DocumentImportError("document_changed_during_indexing_retry")

    def _index_document(self, name: str, source: str, attempt_id: str) -> IndexedDocument:
        source = source.replace("\r\n", "\n").replace("\r", "\n")
        if not source.strip() or len(source.encode("utf-8")) > MAX_SOURCE_BYTES:
            raise DocumentImportError("empty_or_oversize_document")
        digest = sha256(source.encode("utf-8")).hexdigest()
        with closing(open_db(self.path)) as db:
            current = db.execute("SELECT * FROM documents WHERE name = ?", (name,)).fetchone()
            previous = [] if current is None else db.execute(
                "SELECT * FROM chunks WHERE revision = ?", (current["revision"],)
            ).fetchall()
        expected = current["revision"] if current is not None else None
        if current is not None and current["signature"] == self.signature and current["digest"] == digest:
            with self.write() as db:
                self._finish_import(db, name, attempt_id, expected)
            return IndexedDocument(name, current["revision"], len(previous), False)

        split = split_markdown if document_format(name) == "markdown" else split_text
        paragraphs = split(source)
        if not paragraphs:
            raise DocumentImportError("document_has_no_searchable_text")
        cached = {}
        if current is not None and current["signature"] == self.signature:
            cached = {(row["heading"], row["text"]): row["vector"] for row in previous}
        missing = list(dict.fromkeys(
            (paragraph.heading, paragraph.text) for paragraph in paragraphs
            if (paragraph.heading, paragraph.text) not in cached
        ))
        vectors = self.embedder.embed([f"{heading}\n{text}" for heading, text in missing]) if missing else []
        for key, values in zip(missing, vectors, strict=True):
            cached[key] = self.vector.pack(*normalize(values, self.embedder.dimensions))

        revision = uuid4().hex
        with self.write() as db:
            self._finish_import(db, name, attempt_id, expected)
            db.execute("DELETE FROM documents WHERE name = ?", (name,))
            db.execute(
                "INSERT INTO documents VALUES (?, ?, ?, ?, ?)",
                (name, revision, digest, self.signature, source),
            )
            db.executemany(
                "INSERT INTO chunks VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (uuid4().hex, revision, part.heading, part.text, part.start, part.end,
                     part.first_line, part.last_line, cached[(part.heading, part.text)])
                    for part in paragraphs
                ],
            )
        return IndexedDocument(name, revision, len(paragraphs), True)

    def delete(self, name: str) -> bool:
        name = self.name_for(name)
        with self.write() as db:
            document = db.execute("DELETE FROM documents WHERE name = ?", (name,)).rowcount
            attempt = db.execute("DELETE FROM document_imports WHERE name = ?", (name,)).rowcount
            return bool(document or attempt)

    def seed_sample(self, path: Path) -> None:
        marker = "sample_seeded"
        with closing(open_db(self.path)) as db:
            if db.execute("SELECT 1 FROM knowledge_meta WHERE key = ?", (marker,)).fetchone():
                return
            exists = db.execute("SELECT 1 FROM documents WHERE name = ?", (path.name,)).fetchone()
        if not exists:
            self.upsert_file(path)
        with self.write() as db:
            db.execute("INSERT OR IGNORE INTO knowledge_meta VALUES (?)", (marker,))

    def preview(self, chunk_id: str) -> tuple[Source, str] | None:
        with closing(open_db(self.path)) as db:
            row = db.execute(
                "SELECT c.*, d.name, d.source FROM chunks c JOIN documents d USING(revision) WHERE c.id = ?",
                (chunk_id,),
            ).fetchone()
        return (source_from_row(row), row["source"]) if row else None

    def search(self, query: str, *, threshold: float, limit: int = 2) -> list[Hit]:
        with closing(open_db(self.path)) as db:
            rows = db.execute(
                "SELECT c.*, d.name FROM chunks c JOIN documents d USING(revision) WHERE d.signature = ?",
                (self.signature,),
            ).fetchall()
        if not rows:
            return []
        (raw,) = self.embedder.embed([query], query=True)
        vector = normalize(raw, self.embedder.dimensions)
        hits = []
        for row in rows:
            score = math.fsum(x * y for x, y in zip(vector, self.vector.unpack(row["vector"]), strict=True))
            if score >= threshold:
                hits.append(Hit(source_from_row(row), score))
        return sorted(hits, key=lambda hit: (-hit.score, hit.source.paragraph.start))[:limit]
