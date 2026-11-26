import json
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from textwrap import dedent
from unittest import TestCase
from unittest.mock import Mock, patch

from app import knowledge_cli
from app.rag.index import KnowledgeIndex, list_documents, open_db


class KnowledgeSchemaTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name) / "knowledge.sqlite3"
        self.embedder = Mock(dimensions=2, signature="schema-fixture", embed=Mock(return_value=[(1.0, 0.0)]))

    def tables(self):
        with closing(open_db(self.db, read_only=True)) as db:
            return {row["name"] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}

    def cli_list(self):
        with (
            patch.object(sys, "argv", ["knowledge", "list"]),
            patch.object(knowledge_cli, "knowledge_path", return_value=self.db),
            patch.object(knowledge_cli, "load_index") as load_index,
            redirect_stdout(StringIO()) as stdout,
        ):
            self.assertEqual(knowledge_cli.main(), 0)
        load_index.assert_not_called()
        return json.loads(stdout.getvalue())

    def test_list_during_first_initialization_reads_no_partial_schema(self):
        script = dedent("""\
            import sys
            from pathlib import Path
            from unittest.mock import Mock, patch

            from app.rag import index

            open_db = index.open_db

            def pause_before_chunks(statement):
                if statement.lstrip().startswith("CREATE TABLE IF NOT EXISTS chunks"):
                    print("before chunks", flush=True)
                    sys.stdin.buffer.read(1)

            def open_with_trace(path):
                db = open_db(path)
                db.set_trace_callback(pause_before_chunks)
                return db

            with patch.object(index, "open_db", side_effect=open_with_trace):
                index.KnowledgeIndex(Path(sys.argv[1]), Mock(dimensions=2, signature="schema-fixture"))
            """)
        project = Path(__file__).resolve().parents[1]
        with (
            subprocess.Popen(
                [sys.executable, "-B", "-c", script, str(self.db)], cwd=project,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8",
            ) as worker,
            ThreadPoolExecutor(max_workers=1) as output,
        ):
            try:
                ready = output.submit(worker.stdout.readline)
                self.assertEqual(ready.result(timeout=10), "before chunks\n")
                before = self.db.read_bytes()
                self.assertEqual(self.cli_list(), [])
                self.assertEqual(self.tables(), set())
                self.assertEqual(self.db.read_bytes(), before)

                _, stderr = worker.communicate(input="x", timeout=10)
                self.assertEqual(worker.returncode, 0, stderr)
            finally:
                if worker.poll() is None:
                    if not worker.stdin.closed:
                        worker.stdin.close()
                    try:
                        worker.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        worker.kill()
                        worker.wait(timeout=5)

        self.assertEqual(self.tables(), {"documents", "chunks", "document_imports", "knowledge_meta"})
        self.assertEqual(self.cli_list(), [])
        index = KnowledgeIndex(self.db, self.embedder)
        imported = index.upsert("policy.txt", "Vacation policy.")
        self.assertEqual(self.cli_list(), [{
            "name": "policy.txt", "format": "txt", "status": "indexed",
            "revision": imported.revision, "chunks": 1, "error": None,
        }])

    def test_list_leaves_a_preexisting_partial_schema_unchanged(self):
        with closing(open_db(self.db)) as db, db:
            db.execute("CREATE TABLE documents (name TEXT PRIMARY KEY)")
        before = self.db.read_bytes()
        self.assertEqual(self.cli_list(), [])
        self.assertEqual(self.tables(), {"documents"})
        self.assertEqual(self.db.read_bytes(), before)

    def test_initialization_rolls_back_ddl_on_error(self):
        def authorize(action, table, *_):
            if action == sqlite3.SQLITE_CREATE_TABLE and table == "knowledge_meta":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        def open_with_failure(path):
            db = open_db(path)
            db.set_authorizer(authorize)
            return db

        with patch("app.rag.index.open_db", side_effect=open_with_failure):
            with self.assertRaises(sqlite3.DatabaseError):
                KnowledgeIndex(self.db, self.embedder)

        self.assertEqual(self.tables(), set())
        self.assertEqual(list_documents(self.db), [])
        KnowledgeIndex(self.db, self.embedder)
        self.assertEqual(self.tables(), {"documents", "chunks", "document_imports", "knowledge_meta"})
