import json
import subprocess
import sys
import time
from contextlib import closing, redirect_stderr, redirect_stdout
from dataclasses import asdict
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from textwrap import dedent
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from docx import Document
from fastapi import HTTPException

from app import knowledge_cli
from app.api.sources import source_app
from app.rag.citations import SourceLinks
from app.rag.index import KnowledgeIndex, list_documents, open_db
from app.rag.ingest import DocumentImportError


FORMATS = {"md": "markdown", "txt": "txt", "docx": "docx"}
CONSTANT_PARAGRAPH = "申请须经主管审批。"


class FixtureEmbedding:
    dimensions = 2
    signature = "knowledge-formats-fixture"

    def __init__(self):
        self.calls = []

    def embed(self, texts, *, query=False):
        self.calls.append((list(texts), query))
        return [(1.0, 0.0) if "年假" in text else (0.0, 1.0) for text in texts]


class KnowledgeFormatTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = self.root / "knowledge.sqlite3"
        self.embedding = FixtureEmbedding()
        self.index = KnowledgeIndex(self.db, self.embedding)
        self.links = SourceLinks("https://sources.example.test", b"fixture")
        app = source_app(self.index, self.links)
        self.preview = next(route.endpoint for route in app.routes if route.path == "/sources/{chunk_id}")

    def write_policy(self, extension, days=10):
        path = self.root / f"员工手册.{extension}"
        policy = f"员工年假为 {days} 天。"
        if extension == "docx":
            document = Document()
            document.add_paragraph(policy)
            document.add_paragraph(CONSTANT_PARAGRAPH)
            document.save(path)
        else:
            heading = "# 休假制度\n\n" if extension == "md" else ""
            path.write_text(f"{heading}{policy}\n\n{CONSTANT_PARAGRAPH}\n", encoding="utf-8")
        return path

    def find_leave(self):
        hits = self.index.search("年假", threshold=0.9)
        self.assertEqual(len(hits), 1)
        return hits[0].source

    def get_preview(self, citation):
        values = parse_qs(urlsplit(citation.url).query)
        return self.preview(citation.source.chunk_id, int(values["expires"][0]), values["sig"][0])

    def assert_invalidated(self, citation):
        with self.assertRaises(HTTPException) as failure:
            self.get_preview(citation)
        self.assertEqual(failure.exception.status_code, 404)

    def call_cli(self, *args):
        stdout, stderr = StringIO(), StringIO()
        with patch("sys.argv", ["knowledge", *args]), redirect_stdout(stdout), redirect_stderr(stderr):
            code = knowledge_cli.main()
        return code, json.loads(stdout.getvalue() or stderr.getvalue())

    def test_import_search_and_delete_all_three_formats(self):
        for extension, file_format in FORMATS.items():
            with self.subTest(extension=extension):
                path = self.write_policy(extension)
                imported = self.index.upsert_file(path)
                self.assertEqual([asdict(item) for item in list_documents(self.db)], [{
                    "name": path.name, "format": file_format, "status": "indexed",
                    "revision": imported.revision, "chunks": 2, "error": None,
                }])
                source = self.find_leave()
                self.assertEqual((source.name, source.paragraph.text), (path.name, "员工年假为 10 天。"))
                citation = self.links.citation(source)
                position = {"md": "休假制度 · 第 3 行", "txt": "正文 · 第 1 行", "docx": "正文 · 提取文本第 1 行"}
                self.assertIn(position[extension], citation.label)
                self.assertIn(source.paragraph.text.encode("utf-8"), self.get_preview(citation).body)
                self.assertTrue(self.index.delete(path.name))
                self.assertEqual(list_documents(self.db), [])
                self.assertEqual(self.index.search("年假", threshold=0.9), [])
                self.assert_invalidated(citation)
                with closing(open_db(self.db)) as db:
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0], 0)

    def test_same_name_replacement_only_embeds_changed_paragraphs_and_invalidates_old_links(self):
        for extension in FORMATS:
            with self.subTest(extension=extension):
                path = self.write_policy(extension)
                original = self.index.upsert_file(path)
                old_link = self.links.citation(self.find_leave())
                self.embedding.calls.clear()

                self.write_policy(extension)
                same = self.index.upsert_file(path)
                self.assertFalse(same.changed)
                self.assertEqual(same.revision, original.revision)
                self.assertEqual(self.embedding.calls, [])
                self.assertEqual(self.get_preview(old_link).status_code, 200)

                updated = self.index.upsert_file(self.write_policy(extension, days=12))
                self.assertTrue(updated.changed)
                self.assertNotEqual(updated.revision, original.revision)
                heading = "休假制度" if extension == "md" else ""
                self.assertEqual(self.embedding.calls, [([f"{heading}\n员工年假为 12 天。"], False)])
                self.assertEqual(self.find_leave().paragraph.text, "员工年假为 12 天。")
                self.assert_invalidated(old_link)
                self.assertTrue(self.index.delete(path.name))

    def test_same_stem_with_different_extensions_keeps_separate_revisions(self):
        originals = {
            extension: self.index.upsert_file(self.write_policy(extension)).revision
            for extension in FORMATS
        }
        updated = self.index.upsert_file(self.write_policy("txt", days=14))
        revisions = {entry.format: entry.revision for entry in list_documents(self.db)}
        self.assertEqual(revisions, {
            "markdown": originals["md"], "txt": updated.revision, "docx": originals["docx"],
        })
        self.assertNotEqual(updated.revision, originals["txt"])

    def test_txt_utf8_and_bom_preserve_literal_markdown_markers(self):
        text = "# 年假规则\n~~~\n员工年假为 9 天。\n~~~"
        for encoding in ("utf-8", "utf-8-sig"):
            with self.subTest(encoding=encoding):
                path = self.root / "说明.TXT"
                path.write_text(text, encoding=encoding)
                self.index.upsert_file(path)
                source = self.find_leave()
                self.assertEqual(source.paragraph.text, text)
                self.assertEqual((source.paragraph.heading, source.paragraph.first_line, source.paragraph.last_line),
                                 ("", 1, 4))
                self.assertTrue(self.index.delete(path.name))

    def test_docx_indexes_table_cells_and_keeps_document_order(self):
        path = self.root / "表格.docx"
        document = Document()
        document.add_paragraph("制度简介。")
        table = document.add_table(rows=1, cols=2)
        table.cell(0, 0).text = "年假额度"
        table.cell(0, 1).text = "8 天"
        document.add_paragraph("审批规则。")
        document.save(path)
        self.index.upsert_file(path)

        source = self.find_leave()
        _, stored = self.index.preview(source.chunk_id)
        self.assertEqual(stored, "制度简介。\n\n年假额度\t8 天\n\n审批规则。")
        self.assertEqual(source.paragraph.text, "年假额度\t8 天")
        self.assertEqual(source.paragraph.first_line, 3)
        self.assertIn(b"<mark id='passage'>", self.get_preview(self.links.citation(source)).body)

    def test_empty_and_damaged_files_are_listed_as_failed_and_can_be_deleted(self):
        empty_docx = self.root / "空.docx"
        Document().save(empty_docx)
        files = [
            ("空.md", b"", "empty_or_oversize_document"),
            ("空.txt", b"\xef\xbb\xbf  ", "empty_or_oversize_document"),
            ("乱码.txt", b"\xff", "invalid_utf8"),
            ("损坏.docx", b"not a docx", "invalid_docx"),
            (empty_docx.name, empty_docx.read_bytes(), "empty_or_oversize_document"),
        ]
        for name, contents, error in files:
            with self.subTest(name=name):
                path = self.root / name
                path.write_bytes(contents)
                with self.assertRaisesRegex(DocumentImportError, error):
                    self.index.upsert_file(path)
                entry, = list_documents(self.db)
                self.assertEqual((entry.status, entry.revision, entry.chunks, entry.error),
                                 ("failed", None, 0, error))
                self.assertEqual(self.index.search("年假", threshold=0.9), [])
                self.assertTrue(self.index.delete(name))
                self.assertEqual(list_documents(self.db), [])

    def test_corrupt_replacement_keeps_old_revision_searchable_and_old_link_valid(self):
        path = self.write_policy("docx")
        old = self.index.upsert_file(path)
        old_link = self.links.citation(self.find_leave())
        path.write_bytes(b"broken replacement")

        with self.assertRaisesRegex(DocumentImportError, "invalid_docx"):
            self.index.upsert_file(path)
        failed, = list_documents(self.db)
        self.assertEqual((failed.status, failed.revision, failed.chunks, failed.error),
                         ("failed", old.revision, old.chunks, "invalid_docx"))
        self.assertEqual(self.find_leave().revision, old.revision)
        self.assertEqual(self.get_preview(old_link).status_code, 200)

        same = self.index.upsert_file(self.write_policy("docx"))
        self.assertFalse(same.changed)
        self.assertEqual(list_documents(self.db)[0].status, "indexed")

    def test_embedding_failure_keeps_old_revision_searchable(self):
        original = self.index.upsert_file(self.write_policy("txt"))
        old_link = self.links.citation(self.find_leave())
        with patch.object(self.embedding, "embed", side_effect=RuntimeError("fixture embedding failure")):
            with self.assertRaisesRegex(DocumentImportError, "document_indexing_failed"):
                self.index.upsert_file(self.write_policy("txt", days=11))
        entry, = list_documents(self.db)
        self.assertEqual((entry.status, entry.revision, entry.error),
                         ("failed", original.revision, "document_indexing_failed"))
        self.assertEqual(self.find_leave().paragraph.text, "员工年假为 10 天。")
        self.assertEqual(self.get_preview(old_link).status_code, 200)

    def test_pending_import_finishes_as_indexed_or_failed(self):
        path = self.write_policy("txt")

        def read_pending(_):
            entry, = list_documents(self.db)
            self.assertEqual((entry.status, entry.error), ("pending", None))
            return "员工年假为 11 天。"

        with patch("app.rag.index.read_document", side_effect=read_pending):
            indexed = self.index.upsert_file(path)
        entry, = list_documents(self.db)
        self.assertEqual((entry.status, entry.revision, entry.error), ("indexed", indexed.revision, None))

        def fail_pending(file):
            read_pending(file)
            raise RuntimeError("fixture read failure")

        with patch("app.rag.index.read_document", side_effect=fail_pending):
            with self.assertRaisesRegex(DocumentImportError, "document_indexing_failed"):
                self.index.upsert_file(path)
        entry, = list_documents(self.db)
        self.assertEqual((entry.status, entry.revision, entry.error),
                         ("failed", indexed.revision, "document_indexing_failed"))

    def test_interrupted_replacement_recovers_without_losing_old_evidence(self):
        path = self.write_policy("txt")
        old = self.index.upsert_file(path)
        citation = self.links.citation(self.find_leave())
        with patch("app.rag.index.read_document", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.index.upsert_file(self.write_policy("txt", days=12))
        self.assertEqual(list_documents(self.db)[0].status, "pending")

        self.index = KnowledgeIndex(self.db, self.embedding)
        app = source_app(self.index, self.links)
        self.preview = next(route.endpoint for route in app.routes if route.path == "/sources/{chunk_id}")
        entry, = list_documents(self.db)
        self.assertEqual((entry.status, entry.error, entry.revision, entry.chunks),
                         ("failed", "document_import_interrupted", old.revision, old.chunks))
        self.assertEqual(self.find_leave().revision, old.revision)
        self.assertEqual(self.get_preview(citation).status_code, 200)

        updated = self.index.upsert_file(path)
        self.assertTrue(updated.changed)
        entry, = list_documents(self.db)
        self.assertEqual((entry.status, entry.revision, entry.error), ("indexed", updated.revision, None))
        self.assertEqual(self.find_leave().paragraph.text, "员工年假为 12 天。")
        self.assert_invalidated(citation)

    def test_reopen_leaves_active_process_pending_and_recovers_after_it_exits(self):
        path = self.write_policy("txt")
        script = dedent("""\
            import sys
            from pathlib import Path
            from unittest.mock import Mock, patch

            from app.rag.index import KnowledgeIndex

            index = KnowledgeIndex(Path(sys.argv[1]), Mock(dimensions=2, signature="knowledge-formats-fixture"))
            with patch("app.rag.index.read_document", side_effect=lambda _: sys.stdin.read()):
                index.upsert_file(Path(sys.argv[2]))
            """)
        project = Path(__file__).resolve().parents[1]
        with subprocess.Popen(
            [sys.executable, "-B", "-c", script, str(self.db), str(path)],
            cwd=project, stdin=subprocess.PIPE, stderr=subprocess.PIPE,
        ) as worker:
            try:
                deadline = time.monotonic() + 10
                while not list_documents(self.db) and worker.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.02)
                if worker.poll() is not None:
                    self.fail(worker.stderr.read().decode("utf-8", errors="replace"))
                entry, = list_documents(self.db)
                self.assertEqual(entry.status, "pending")
                KnowledgeIndex(self.db, self.embedding)
                self.assertEqual(list_documents(self.db)[0].status, "pending")
            finally:
                if worker.poll() is None:
                    worker.kill()
                worker.communicate(timeout=5)

        KnowledgeIndex(self.db, self.embedding)
        entry, = list_documents(self.db)
        self.assertEqual((entry.status, entry.error, entry.revision),
                         ("failed", "document_import_interrupted", None))

    def test_deletion_during_pending_import_does_not_resurrect_document(self):
        path = self.write_policy("txt")
        original = self.index.upsert_file(path)
        old_link = self.links.citation(self.find_leave())

        def read_then_delete(_):
            entry, = list_documents(self.db)
            self.assertEqual((entry.status, entry.revision), ("pending", original.revision))
            self.assertEqual(self.find_leave().revision, original.revision)
            self.assertTrue(self.index.delete(path.name))
            return "员工年假为 13 天。"

        with patch("app.rag.index.read_document", side_effect=read_then_delete):
            with self.assertRaisesRegex(DocumentImportError, "document_changed_during_indexing_retry"):
                self.index.upsert_file(path)
        self.assertEqual(list_documents(self.db), [])
        self.assertEqual(self.index.search("年假", threshold=0.9), [])
        self.assert_invalidated(old_link)

    def test_newer_import_is_kept_when_an_older_attempt_finishes_late(self):
        path = self.write_policy("md")

        def read_then_replace(_):
            self.assertEqual(list_documents(self.db)[0].status, "pending")
            self.index.upsert(path.name, "员工年假为 15 天。")
            return "员工年假为 8 天。"

        with patch("app.rag.index.read_document", side_effect=read_then_replace):
            with self.assertRaisesRegex(DocumentImportError, "document_changed_during_indexing_retry"):
                self.index.upsert_file(path)
        self.assertEqual(list_documents(self.db)[0].status, "indexed")
        self.assertEqual(self.find_leave().paragraph.text, "员工年假为 15 天。")

    def test_legacy_markdown_database_lists_and_reuses_the_existing_revision(self):
        path = self.write_policy("md")
        original = self.index.upsert_file(path)
        citation = self.links.citation(self.find_leave())
        with closing(open_db(self.db)) as db, db:
            db.execute("DROP TABLE document_imports")
        legacy_bytes = self.db.read_bytes()

        entry, = list_documents(self.db)
        self.assertEqual((entry.format, entry.status, entry.revision, entry.chunks),
                         ("markdown", "indexed", original.revision, original.chunks))
        self.assertEqual(self.db.read_bytes(), legacy_bytes)
        self.embedding.calls.clear()
        reopened = KnowledgeIndex(self.db, self.embedding)
        updated = reopened.upsert_file(path)
        self.assertFalse(updated.changed)
        self.assertEqual(updated.revision, original.revision)
        self.assertEqual(self.embedding.calls, [])
        self.assertEqual(self.get_preview(citation).status_code, 200)

    def test_cli_import_replace_list_and_delete(self):
        path = self.write_policy("txt")
        with patch.object(knowledge_cli, "load_index", return_value=self.index) as load:
            code, original = self.call_cli("upsert", str(path))
            self.assertEqual(code, 0)
            changed, updated = self.call_cli("upsert", str(self.write_policy("txt", days=14)))
            self.assertEqual(changed, 0)
            self.assertNotEqual(original["revision"], updated["revision"])
            with patch.object(knowledge_cli, "knowledge_path", return_value=self.db):
                code, docs = self.call_cli("list")
            self.assertEqual(code, 0)
            self.assertEqual(docs, [{
                "name": path.name, "format": "txt", "status": "indexed", "revision": updated["revision"],
                "chunks": 2, "error": None,
            }])
            self.assertEqual(load.call_count, 2)
            self.assertEqual(self.call_cli("delete", path.name), (0, {"deleted": True}))
        self.assertEqual(list_documents(self.db), [])

    def test_cli_empty_list_neither_loads_model_nor_creates_database(self):
        missing = self.root / "missing" / "knowledge.sqlite3"
        with (
            patch.object(knowledge_cli, "load_index") as load,
            patch.object(knowledge_cli, "knowledge_path", return_value=missing),
        ):
            self.assertEqual(self.call_cli("list"), (0, []))
        load.assert_not_called()
        self.assertFalse(missing.parent.exists())
