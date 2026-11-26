import json
import os
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from textwrap import dedent
from unittest import TestCase, skipUnless

from app.rag.index import list_documents


PROJECT = Path(__file__).resolve().parents[1]
WORKER = dedent("""\
    import json
    import sys
    from dataclasses import asdict
    from pathlib import Path
    from unittest.mock import Mock

    sys.path.insert(0, sys.argv[1])
    from app.rag.index import KnowledgeIndex, list_documents

    def embed(texts, *, query=False):
        sys.stdin.buffer.read()
        return [(1.0, 0.0) for _ in texts]

    path = Path(sys.argv[2])
    index = KnowledgeIndex(path, Mock(dimensions=2, signature="path-alias-fixture", embed=embed))
    if sys.argv[3] == "import":
        print(index.upsert("policy.txt", "Vacation policy.").revision)
    else:
        entry, = list_documents(path)
        print(json.dumps(asdict(entry)))
    """)


class KnowledgePathAliasTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = self.root / "knowledge.sqlite3"

    def command(self, path, action):
        return [sys.executable, "-B", "-c", WORKER, str(PROJECT), str(path), action]

    def observe(self, path):
        worker = subprocess.run(
            self.command(path, "observe"), cwd=self.root, capture_output=True,
            encoding="utf-8", timeout=10,
        )
        self.assertEqual(worker.returncode, 0, worker.stderr)
        return json.loads(worker.stdout)

    def wait_for_pending(self, worker):
        deadline = time.monotonic() + 10
        while worker.poll() is None and time.monotonic() < deadline:
            entries = list_documents(self.db)
            if entries and entries[0].status == "pending":
                return
            time.sleep(0.02)
        if worker.poll() is not None:
            _, stderr = worker.communicate(timeout=5)
            self.fail(f"Import worker exited before publishing pending: {stderr}")
        self.fail("Timed out waiting for the import to become pending")

    def assert_alias_keeps_import_alive(self, import_path, observer_path):
        with subprocess.Popen(
            self.command(import_path, "import"), cwd=self.root, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8",
        ) as worker:
            try:
                self.wait_for_pending(worker)
                self.assertTrue((self.root / observer_path).samefile(self.db))
                entry = self.observe(observer_path)
                revision, stderr = worker.communicate(timeout=10)
            finally:
                if worker.poll() is None:
                    worker.kill()
                    worker.communicate(timeout=5)

        final, = list_documents(self.db)
        self.assertEqual(
            (entry["status"], entry["error"], worker.returncode, final.status, final.error),
            ("pending", None, 0, "indexed", None), stderr,
        )
        self.assertEqual(final.revision, revision.strip())
        self.assertEqual(final.chunks, 1)

    def test_absolute_import_with_relative_observer(self):
        self.assert_alias_keeps_import_alive(self.db, Path(self.db.name))

    @skipUnless(os.name == "nt", "Windows filename case alias")
    def test_import_with_uppercase_observer(self):
        self.assert_alias_keeps_import_alive(self.db, self.db.with_name(self.db.name.upper()))

    @skipUnless(os.name == "nt", "Windows trailing-dot alias")
    def test_import_with_trailing_dot_observer(self):
        self.assert_alias_keeps_import_alive(self.db, self.db.with_name(self.db.name + "."))

    @skipUnless(os.name == "nt", "Windows trailing-dot alias")
    def test_database_first_created_via_trailing_dot_alias(self):
        self.assert_alias_keeps_import_alive(self.db.with_name(self.db.name + "."), self.db)

    @skipUnless(os.name == "nt", "Windows trailing-dot alias")
    def test_trailing_dot_observer_recovers_import_after_worker_exit(self):
        alias = self.db.with_name(self.db.name + ".")
        with subprocess.Popen(
            self.command(self.db, "import"), cwd=self.root, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8",
        ) as worker:
            try:
                self.wait_for_pending(worker)
            finally:
                if worker.poll() is None:
                    worker.kill()
                worker.communicate(timeout=5)

        entry = self.observe(alias)
        self.assertEqual((entry["status"], entry["error"], entry["revision"]),
                         ("failed", "document_import_interrupted", None))

    def test_import_with_symlink_observer(self):
        alias = self.root / "alias.sqlite3"
        try:
            alias.symlink_to(self.db.name)
        except OSError as error:
            if os.name == "nt" and error.winerror == 1314:
                self.skipTest("Windows does not grant this process permission to create symlinks")
            raise
        self.assert_alias_keeps_import_alive(self.db, alias)
