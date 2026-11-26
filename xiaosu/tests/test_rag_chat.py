import asyncio
import hmac
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from fastapi import HTTPException

from app.api.sources import source_app
from app.providers.deepseek import ModelDelta, ModelDone, ProviderError
from app.rag.citations import SourceLinks
from app.rag.index import KnowledgeIndex
from app.services.chat import AnswerComplete, AnswerDelta, ChatRequest, ChatService, NO_EVIDENCE
from app.services.memory import ConversationKey, ConversationMemory
from dingtalk_adapter.card import CardUnknown, DingTalkCards
from dingtalk_adapter.inbox import ChatInput, Job, ReplyTarget
from dingtalk_adapter.rag_reply import RagReply


QUESTION = "员工每年有几天年假？"
SAMPLE = Path(__file__).resolve().parents[1] / "sample_data" / "员工手册.md"


class FixtureEmbedding:
    dimensions = 3
    signature = "fixture/3"

    def __init__(self):
        self.calls = []

    def embed(self, texts, *, query=False):
        self.calls.append((list(texts), query))
        vectors = []
        for item in texts:
            if "年假" in item and (query or "全职员工" in item):
                vectors.append((1.0, 0.0, 0.0))
            elif "报销" in item:
                vectors.append((0.0, 1.0, 0.0))
            else:
                vectors.append((0.0, 0.0, 1.0) if query else (0.0, 1.0, 0.0))
        return vectors


class MockLLM:
    model = "mock"

    def __init__(self, *fragments, error=None, pause=0):
        self.fragments = fragments or ("E", "1\nE2")
        self.error = error
        self.pause = pause
        self.calls = []

    async def stream(self, messages):
        self.calls.append(messages)
        if self.error:
            raise self.error
        if self.pause:
            await asyncio.sleep(self.pause)
        for fragment in self.fragments:
            yield ModelDelta(fragment)
        yield ModelDone({"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14})


class RagChatTests(IsolatedAsyncioTestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name) / "knowledge.sqlite3"
        self.embedding = FixtureEmbedding()
        self.index = KnowledgeIndex(self.db, self.embedding)
        self.index.seed_sample(SAMPLE)
        self.links = SourceLinks("https://sources.example.test", b"synthetic_key")
        self.memory = ConversationMemory(self.db)
        self.user = ConversationKey("tenant", "group", "alice")

    async def ask(self, model, question=QUESTION, user=None, timeout=1):
        service = ChatService(self.index, self.memory, model, self.links, timeout=timeout)
        request = ChatRequest(uuid4().hex, user or self.user, question)
        events = [event async for event in service.stream(request)]
        self.assertIsInstance(events[-1], AnswerComplete)
        return events[:-1], events[-1].result

    def preview(self, citation):
        app = source_app(self.index, self.links)
        endpoint = next(route.endpoint for route in app.routes if route.path == "/sources/{chunk_id}")
        parsed = urlsplit(citation.url)
        query = parse_qs(parsed.query)
        return endpoint(citation.source.chunk_id, int(query["expires"][0]), query["sig"][0])

    async def test_annual_leave_streams_document_sentences_and_records_usage(self):
        model = MockLLM()
        deltas, result = await self.ask(model)

        self.assertEqual(result.status, "answered")
        self.assertIn("10 个工作日带薪年假", result.text)
        self.assertIn("按当年在职月份折算", result.text)
        self.assertEqual(len(deltas), 2)
        self.assertTrue(all(isinstance(event, AnswerDelta) for event in deltas))
        source = result.citations[0].source
        self.assertEqual((source.name, source.paragraph.heading, source.paragraph.first_line), ("员工手册.md", "年假", 9))
        self.assertIn("10 个工作日".encode(), self.preview(result.citations[0]).body)
        self.assertIn(b"id='passage'", self.preview(result.citations[0]).body)
        with closing(sqlite3.connect(self.db)) as db:
            status, usage = db.execute("SELECT status, usage FROM chat_turns").fetchone()
        self.assertEqual(status, "answered")
        self.assertIn('"total_tokens": 14', usage)

    async def test_no_retrieval_refuses_before_model_request(self):
        model = MockLLM()
        deltas, result = await self.ask(model, "火星公转周期是多少？")
        self.assertEqual((deltas, result.status, result.text, result.citations), ([], "refused", NO_EVIDENCE, ()))
        self.assertEqual(model.calls, [])

    async def test_model_cannot_supply_its_own_source_id_or_url(self):
        model = MockLLM("E999\nhttps://invalid.example/source")
        deltas, result = await self.ask(model)
        self.assertEqual((deltas, result.status, result.citations), ([], "invalid_evidence", ()))
        self.assertNotIn("invalid.example", result.text)

    async def test_removed_document_cannot_answer_or_render_old_link(self):
        model = MockLLM()
        _, first = await self.ask(model)
        self.assertTrue(self.index.delete("员工手册.md"))
        self.index.seed_sample(SAMPLE)
        _, second = await self.ask(model, "再详细讲讲")
        self.assertEqual(second.status, "refused")
        self.assertEqual(len(model.calls), 1)
        with self.assertRaises(HTTPException) as failure:
            self.preview(first.citations[0])
        self.assertEqual(failure.exception.status_code, 404)

    async def test_same_name_replaces_revision_and_reuses_unchanged_vectors(self):
        model = MockLLM()
        _, first = await self.ask(model)
        self.embedding.calls.clear()
        content = SAMPLE.read_text(encoding="utf-8")
        self.assertFalse(self.index.upsert(SAMPLE.name, content).changed)
        self.assertEqual(self.embedding.calls, [])
        self.assertTrue(self.index.upsert(SAMPLE.name, content.replace("10 个工作日", "12 个工作日")).changed)
        self.assertEqual(len(self.embedding.calls[0][0]), 1)
        _, second = await self.ask(model)
        self.assertIn("12 个工作日", second.text)
        self.assertNotEqual(first.citations[0].source.revision, second.citations[0].source.revision)
        self.assertIsNone(self.index.preview(first.citations[0].source.chunk_id))

    async def test_provider_failure_and_timeout_get_distinct_final_results(self):
        _, failure = await self.ask(MockLLM(error=ProviderError("deepseek_http_401")))
        _, timeout = await self.ask(MockLLM(pause=1), timeout=0.01)
        self.assertEqual((failure.status, timeout.status), ("error", "timeout"))
        self.assertEqual(failure.citations, ())
        self.assertNotIn("401", failure.text)

    async def test_followup_stays_inside_user_and_group(self):
        model = MockLLM()
        await self.ask(model)
        _, alice = await self.ask(model, "换种方式说")
        _, bob = await self.ask(model, "换种方式说", ConversationKey("tenant", "group", "bob"))
        _, other_group = await self.ask(model, "换种方式说", ConversationKey("tenant", "elsewhere", "alice"))
        self.assertEqual((alice.status, bob.status, other_group.status), ("answered", "refused", "refused"))
        self.assertEqual(len(model.calls), 2)

    async def test_signature_is_required_for_source_preview(self):
        _, result = await self.ask(MockLLM())
        source = result.citations[0].source
        app = source_app(self.index, self.links)
        endpoint = next(route.endpoint for route in app.routes if route.path == "/sources/{chunk_id}")
        expiry = int(parse_qs(urlsplit(result.citations[0].url).query)["expires"][0])
        with self.assertRaises(HTTPException) as failure:
            endpoint(source.chunk_id, expiry, "0" * 64)
        self.assertEqual(failure.exception.status_code, 404)

    def test_public_preview_rejects_previous_base_and_legacy_signatures(self):
        source = self.index.search(QUESTION, threshold=0.63)[0].source
        secret = b"synthetic_key"
        now = 1_700_000_000
        self.links = SourceLinks("https://sources.example.test", secret, clock=lambda: now)
        local = SourceLinks("http://127.0.0.1:8765", secret, clock=lambda: now)
        expired = SourceLinks("https://sources.example.test", secret, clock=lambda: now - 3601)
        current = self.links.citation(source)
        query = parse_qs(urlsplit(current.url).query)
        expiry = int(query["expires"][0])
        signature = query["sig"][0]
        legacy_key = hmac.digest(secret, b"xiaosu/source-preview/v1", "sha256")
        legacy = hmac.digest(legacy_key, f"{source.chunk_id}:{expiry}".encode(), "sha256").hex()
        tampered = ("0" if signature[0] != "0" else "1") + signature[1:]
        candidates = {
            "previous_base": local.citation(source),
            "legacy": replace(current, url=current.url.replace(signature, legacy)),
            "expired": expired.citation(source),
            "tampered": replace(current, url=current.url.replace(signature, tampered)),
        }

        self.assertEqual(self.preview(current).status_code, 200)
        for case, citation in candidates.items():
            with self.subTest(case=case):
                with self.assertRaises(HTTPException) as failure:
                    self.preview(citation)
                self.assertEqual(failure.exception.status_code, 404)

    async def test_card_stream_error_finishes_the_existing_card_with_the_answer(self):
        for fail_at in ("delta", "final"):
            with self.subTest(fail_at=fail_at):
                service = ChatService(self.index, self.memory, MockLLM(), self.links, timeout=1)
                cards = DingTalkCards("synthetic_key", "synthetic_secret", "synthetic_template")
                incoming = ChatInput(uuid4().hex, "message", "tenant", "group", "alice", QUESTION)
                job = Job("processing", incoming, ReplyTarget("", "alice", 0, "2"), "", 1, 0)
                mark_started = Mock()

                async def respond(method, path, payload, *, token=""):
                    if path.endswith("accessToken"):
                        return {"accessToken": "synthetic_token", "expireIn": 300}
                    if path.endswith("createAndDeliver"):
                        self.assertEqual(payload["cardData"]["cardParamMap"]["flowStatus"], "1")
                        return {"result": [{"success": True}]}
                    if path.endswith("streaming") and payload["isFinalize"] == (fail_at == "final"):
                        raise CardUnknown("http_500")
                    return {"result": True}

                with patch.object(cards, "_call", side_effect=respond) as call, patch(
                    "dingtalk_adapter.rag_reply.sleep", new_callable=AsyncMock,
                ):
                    reply = await RagReply(service, cards)(job, mark_started)

                mark_started.assert_called_once_with()
                self.assertEqual((reply.status, reply.sent.kind), ("answered", "sent"))
                method, path, payload = call.call_args.args
                self.assertEqual((method, path), ("PUT", "/v1.0/card/instances"))
                self.assertEqual(payload["outTrackId"], incoming.request_id)
                params = payload["cardData"]["cardParamMap"]
                self.assertEqual(params["flowStatus"], "3")
                self.assertIn("10 个工作日带薪年假", params["content"])
                self.assertIn("https://sources.example.test/sources/", params["content"])
