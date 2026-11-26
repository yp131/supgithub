import json
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch
from uuid import UUID

from aiohttp import web
from aiohttp.test_utils import TestServer
from dingtalk_stream import ChatbotMessage, Credential

from app.rag.citations import Citation
from app.rag.index import Source
from app.rag.markdown import Paragraph
from app.services.chat import AnswerComplete, AnswerDelta, ChatResult
from dingtalk_adapter.card import DingTalkCards
from dingtalk_adapter.inbox import Inbox
from dingtalk_adapter.rag_reply import RagReply
from dingtalk_adapter.reply import SendResult
from dingtalk_adapter.stream import XiaosuStreamClient
from dingtalk_adapter.worker import InboxWorker


CREATE = "/v1.0/card/instances/createAndDeliver"
UPDATE = "/v1.0/card/instances"
STREAM = "/v1.0/card/streaming"
FIRST = "全职员工每年有 10 个工作日带薪年假。"
REST = "\n当年入职按在职月份折算。"
REFERENCE = "https://sources.example.test/sources/fixture?expires=1700003600&sig=fixture#passage"


class DingTalkCardTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "inbox.sqlite3"
        self.inbox = Inbox(self.path)
        self.client = XiaosuStreamClient(Credential("fixture-app", "fixture-secret"), self.inbox)
        self.client.websocket = AsyncMock()
        self.sender = Mock()
        self.sender.send.return_value = SendResult("sent")
        self.requests = []
        self.responses = {}
        self.card_time = 100.0
        self.stream_calls = 0
        self.paths_before_completion = []
        self.answer_interrupted = False

        app = web.Application()
        app.router.add_route("*", "/{path:.*}", self.respond)
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        self.enterContext(patch("dingtalk_adapter.card.OPENAPI", str(server.make_url("/")).rstrip("/")))
        self.enterContext(patch("dingtalk_adapter.rag_reply.time", Mock(monotonic=lambda: self.card_time)))
        self.enterContext(patch("dingtalk_adapter.rag_reply.sleep", self.advance_time))
        cards = DingTalkCards("fixture-app", "fixture-secret", "published-template")
        chat = Mock(stream=self.answers)
        self.worker = InboxWorker(self.inbox, self.sender, stream_processor=RagReply(chat, cards))

    async def advance_time(self, seconds):
        self.card_time += seconds

    async def respond(self, request):
        payload = await request.json()
        if request.path.endswith("accessToken"):
            return web.json_response({"accessToken": "fixture-token", "expireIn": 300})
        self.requests.append((request.method, request.path, payload, self.card_time))
        state = payload.get("cardData", {}).get("cardParamMap", {}).get("flowStatus")
        default_body = {"result": [{"success": True}]} if request.path == CREATE else {"result": True}
        status, body = self.responses.get((request.path, state), self.responses.get(request.path, (200, default_body)))
        return web.json_response(body, status=status)

    async def answers(self, request):
        self.stream_calls += 1
        yield AnswerDelta(FIRST)
        self.card_time += 0.75
        yield AnswerDelta(REST)
        self.paths_before_completion = [path for _, path, _, _ in self.requests]
        if self.answer_interrupted:
            yield AnswerComplete(ChatResult("处理超时，请稍后重试。", "timeout"))
            return
        source = Source("fixture", "员工手册.md", "fixture-revision", Paragraph("年假", FIRST, 0, len(FIRST), 9, 9))
        yield AnswerComplete(ChatResult(FIRST + REST, "answered", (Citation(source, REFERENCE),)))

    async def receive(self, delivery_id):
        await self.client.route_message({
            "type": "CALLBACK",
            "headers": {"topic": ChatbotMessage.TOPIC, "messageId": delivery_id},
            "data": json.dumps({
                "msgtype": "text", "text": {"content": "员工每年有几天年假？"}, "msgId": "same-user-message",
                "conversationId": "fixture-group", "conversationType": "2", "senderStaffId": "fixture-employee",
                "sessionWebhook": "https://oapi.dingtalk.com/robot/sendBySession?session=fixture",
            }),
        })

    async def drain(self):
        while await self.worker.run_once():
            pass

    def state(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            row, = db.execute("SELECT request_id, phase, stream_started, send_error FROM inbox").fetchall()
        return row

    async def test_duplicate_callback_delivers_one_card_with_cumulative_content_and_final_citation(self):
        await self.receive("delivery-1")
        await self.receive("delivery-2")
        self.assertEqual(self.requests, [])
        await self.drain()
        await self.receive("delivery-3")
        await self.drain()

        row = self.state()
        self.assertEqual((row["phase"], row["stream_started"], row["send_error"]), ("sent", 1, None))
        self.assertEqual(self.stream_calls, 1)
        self.sender.send.assert_not_called()
        acks = [json.loads(call.args[0]) for call in self.client.websocket.send.await_args_list]
        self.assertEqual([ack["code"] for ack in acks], [200, 200, 200])
        self.assertEqual(self.paths_before_completion, [CREATE, UPDATE, STREAM, STREAM])
        self.assertEqual([path for _, path, _, _ in self.requests], [CREATE, UPDATE, STREAM, STREAM, STREAM, UPDATE])
        create, begin, first, second, final, finish = self.requests
        for method, path, payload, _ in self.requests:
            self.assertEqual(payload["outTrackId"], row["request_id"])
            self.assertEqual(method, "POST" if path == CREATE else "PUT")
        self.assertEqual(create[2]["cardTemplateId"], "published-template")
        self.assertEqual(create[2]["openSpaceId"], "dtv1.card//IM_GROUP.fixture-group")
        self.assertEqual(create[2]["cardData"]["cardParamMap"], {"flowStatus": "1", "content": ""})
        self.assertEqual(begin[2]["cardData"]["cardParamMap"], {"flowStatus": "2", "content": FIRST})
        self.assertGreaterEqual(begin[3] - create[3], 0.5)
        self.assertGreaterEqual(first[3] - begin[3], 0.5)
        self.assertGreaterEqual(final[3] - second[3], 0.5)
        frames = [first[2], second[2], final[2]]
        self.assertEqual([frame["key"] for frame in frames], ["content"] * 3)
        self.assertEqual([frame["content"] for frame in frames[:2]], [FIRST, FIRST + REST])
        self.assertEqual([frame["isFinalize"] for frame in frames], [False, False, True])
        self.assertTrue(all(frame["isFull"] and not frame["isError"] for frame in frames))
        self.assertEqual(len({UUID(frame["guid"]) for frame in frames}), 3)
        expected = FIRST + REST + f"\n\n原文出处\n- [员工手册.md · 年假 · 第 9 行]({REFERENCE})"
        self.assertEqual(final[2]["content"], expected)
        self.assertEqual(finish[2]["cardData"]["cardParamMap"], {"flowStatus": "3", "content": expected})

    async def test_create_business_rejection_falls_back_to_one_plain_reply(self):
        self.responses[CREATE] = (200, {"code": "invalidTemplate"})
        await self.receive("delivery-1")
        await self.drain()

        self.assertEqual([path for _, path, _, _ in self.requests], [CREATE])
        self.sender.send.assert_called_once()
        self.assertIn(REFERENCE, self.sender.send.call_args.args[1])
        self.assertEqual((self.state()["phase"], self.state()["stream_started"]), ("sent", 0))

    async def test_stream_error_and_rejected_card_update_keep_delivery_unknown(self):
        self.responses[STREAM] = (500, {"code": "unknownError"})
        self.responses[(UPDATE, "3")] = (200, {"code": "invalidState"})
        await self.receive("delivery-1")
        await self.drain()

        row = self.state()
        self.assertEqual((row["phase"], row["send_error"]), ("send_unknown", "card_business_rejected"))
        self.assertEqual([path for _, path, _, _ in self.requests], [CREATE, UPDATE, STREAM, UPDATE])
        self.sender.send.assert_not_called()

    async def test_interrupted_answer_finalizes_the_existing_card_as_failed(self):
        self.answer_interrupted = True
        await self.receive("delivery-1")
        await self.drain()

        _, path, final, _ = self.requests[-2]
        self.assertEqual(path, STREAM)
        self.assertEqual((final["isFull"], final["isFinalize"], final["isError"]), (True, True, True))
        _, path, finish, _ = self.requests[-1]
        self.assertEqual(path, UPDATE)
        self.assertEqual(
            finish["cardData"]["cardParamMap"], {"flowStatus": "5", "content": "处理超时，请稍后重试。"},
        )
        self.sender.send.assert_not_called()
