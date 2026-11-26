import asyncio
import json
import sqlite3
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, Mock, patch
from urllib.request import Request, urlopen

from dingtalk_stream import AckMessage, ChatbotMessage, Credential

from dingtalk_adapter.inbox import Inbox
from dingtalk_adapter.reply import DingTalkReply
from dingtalk_adapter.stream import XiaosuStreamClient
from dingtalk_adapter.worker import InboxWorker
from scripts.probe_model import NoRedirect, make_sender, probe


USAGE = {"prompt_tokens": 21, "completion_tokens": 6, "total_tokens": 27}


def sse(data):
    value = data if isinstance(data, str) else json.dumps(data)
    return f"data: {value}\n\n".encode("utf-8")


class ModelProbeTests(TestCase):
    def test_validates_an_automatic_tool_call_and_terminal_stream_usage(self):
        message = {
            "tool_calls": [
                {
                    "id": "test-call",
                    "type": "function",
                    "function": {"name": "get_employee", "arguments": '{"employee_id":"001"}'},
                }
            ]
        }
        decision = BytesIO(json.dumps({"choices": [{"message": message}], "usage": USAGE}).encode())
        events = BytesIO(
            sse({"choices": [{"delta": {"content": "模拟"}}]})
            + sse({"choices": [{"delta": {"content": "研发部"}}]})
            + sse({"choices": [], "usage": USAGE})
            + sse("[DONE]")
        )
        send = Mock(side_effect=[decision, events])

        results = probe(send, "fixture-model")

        self.assertEqual(send.call_args_list[0].args[0]["tool_choice"], "auto")
        self.assertEqual(send.call_args_list[1].args[0]["messages"][-1]["tool_call_id"], "test-call")
        for key in ("function_calling", "tool_arguments", "streaming"):
            self.assertEqual(results[key], "passed")
        self.assertEqual(results["non_stream_usage"], USAGE)
        self.assertEqual(results["stream_usage"], USAGE)

    def test_wrong_tool_arguments_and_truncated_stream_do_not_pass(self):
        decision = BytesIO(
            b'{"choices":[{"message":{"tool_calls":[{"function":'
            b'{"name":"get_employee","arguments":"{\\"employee_id\\":1}"}}]}}]}'
        )
        delta = {"choices": [{"delta": {"content": "partial"}}]}
        send = Mock(side_effect=[decision, BytesIO(sse(delta) * 2)])

        results = probe(send, "fixture-model")

        self.assertEqual(results["function_calling"], "passed")
        self.assertEqual(results["tool_arguments"], "failed")
        self.assertEqual(results["streaming"], "failed")
        self.assertIsNone(results["stream_usage"])

    def test_rejects_public_plain_http_and_redirects(self):
        with self.assertRaisesRegex(ValueError, "invalid_model_endpoint"):
            make_sender("http://example.test/v1", "fixture")
        self.assertTrue(callable(make_sender("http://127.0.0.1:11434/v1", None)))
        self.assertIsNone(
            NoRedirect().redirect_request(None, None, 302, None, {}, "https://other.example")
        )


class DingTalkWireTests(IsolatedAsyncioTestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "inbox.sqlite3"
        self.inbox = Inbox(self.path)
        self.posts = []
        self.reply_body = b'{"errcode":0}'
        self.reply_status = 200
        self.reply_headers = {}
        test = self

        class Webhook(BaseHTTPRequestHandler):
            def do_POST(self):
                test.posts.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(test.reply_status)
                self.send_header("Content-Type", "application/json")
                for name, value in test.reply_headers.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(test.reply_body)

            def log_message(self, format, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Webhook)
        thread = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(thread.join, 1)
        self.addCleanup(self.server.shutdown)
        self.client = XiaosuStreamClient(Credential("fixture-app", "fixture-secret"), self.inbox)
        self.client.websocket = AsyncMock()
        self.worker = InboxWorker(self.inbox, DingTalkReply(open_request=self.open_local))

    def open_local(self, request, *, timeout):
        return urlopen(
            Request(
                f"http://127.0.0.1:{self.server.server_port}/reply",
                data=request.data, headers=dict(request.header_items()), method="POST",
            ),
            timeout=timeout,
        )

    async def drain(self):
        while await self.worker.run_once():
            pass

    def state(self):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute("SELECT phase, send_error FROM inbox").fetchone()

    def acknowledgements(self):
        return [json.loads(call.args[0]) for call in self.client.websocket.send.await_args_list]

    def callback(self, delivery_id):
        return {
            "type": "CALLBACK",
            "headers": {"topic": ChatbotMessage.TOPIC, "messageId": delivery_id},
            "data": json.dumps(
                {
                    "msgtype": "text",
                    "text": {"content": " ping "},
                    "msgId": "gate-message",
                    "senderStaffId": "fixture-employee",
                    "sessionWebhook": "https://oapi.dingtalk.com/robot/sendBySession?session=fixture",
                }
            ),
        }

    async def test_stream_route_posts_once_and_serializes_both_acknowledgements(self):
        await self.client.route_message(self.callback("delivery-1"))
        await self.client.route_message(self.callback("delivery-2"))
        self.assertEqual(self.posts, [])
        await self.drain()

        self.assertEqual(len(self.posts), 1)
        self.assertEqual(self.posts[0]["text"]["content"], "pong")
        self.assertEqual(self.posts[0]["at"]["atUserIds"], ["fixture-employee"])
        acknowledgements = self.acknowledgements()
        self.assertEqual([ack["code"] for ack in acknowledgements], [AckMessage.STATUS_OK] * 2)
        self.assertEqual(
            [ack["headers"]["messageId"] for ack in acknowledgements], ["delivery-1", "delivery-2"]
        )

    async def test_ack_waits_for_commit_and_processing_waits_for_ack(self):
        ack_started = asyncio.Event()
        allow_ack = asyncio.Event()

        async def send_ack(data):
            self.assertEqual(self.state(), ("received", None))
            ack_started.set()
            await allow_ack.wait()

        self.client.websocket.send.side_effect = send_ack
        delivery = asyncio.create_task(self.client.route_message(self.callback("delivery-1")))
        try:
            await asyncio.wait_for(ack_started.wait(), 1)
            self.assertFalse(await self.worker.run_once())
            self.assertEqual(self.posts, [])
        finally:
            allow_ack.set()
            await delivery
        await self.drain()
        self.assertEqual(self.state(), ("sent", None))

    async def test_nonzero_business_code_is_recorded_as_delivery_failure(self):
        self.reply_body = b'{"errcode":123,"errmsg":"fixture error"}'
        await self.client.route_message(self.callback("delivery-1"))
        await self.drain()
        await self.client.route_message(self.callback("delivery-2"))
        await self.drain()

        self.assertEqual(len(self.posts), 1)
        self.assertEqual(self.state(), ("send_failed", "business_rejected"))
        self.assertEqual(self.acknowledgements()[0]["code"], AckMessage.STATUS_OK)

    async def test_malformed_webhook_reply_is_unknown_and_keeps_ack_intact(self):
        self.reply_body = b"not JSON"
        await self.client.route_message(self.callback("delivery-1"))
        await self.drain()
        await self.client.route_message(self.callback("delivery-2"))
        await self.drain()

        self.assertEqual(len(self.posts), 1)
        self.assertEqual(self.state(), ("send_unknown", "invalid_response_json"))
        self.assertEqual([ack["code"] for ack in self.acknowledgements()], [AckMessage.STATUS_OK] * 2)

    async def test_malformed_callback_json_returns_bad_request_without_persistence(self):
        await self.client.route_message({**self.callback("delivery-1"), "data": "{bad json"})
        self.assertEqual(self.acknowledgements()[0]["code"], AckMessage.STATUS_BAD_REQUEST)
        self.assertIsNone(self.state())

    async def test_missing_commit_returns_failure_ack(self):
        with patch.object(self.inbox, "accept", side_effect=sqlite3.OperationalError("locked")):
            await self.client.route_message(self.callback("delivery-1"))
        self.assertEqual(self.acknowledgements()[0]["code"], AckMessage.STATUS_SYSTEM_EXCEPTION)
        self.assertIsNone(self.state())

    async def test_lost_ack_does_not_drop_durable_job(self):
        self.client.websocket.send.side_effect = ConnectionError("fixture")
        await self.client.route_message(self.callback("delivery-1"))
        await self.drain()
        self.assertEqual(self.state(), ("sent", None))

    async def test_actual_http_rate_limit_is_retryable(self):
        self.reply_status = 429
        self.reply_headers = {"Retry-After": "4"}
        await self.client.route_message(self.callback("delivery-1"))
        await self.drain()
        self.assertEqual(self.state(), ("ready", "http_429"))
        self.assertEqual(len(self.posts), 1)

    async def test_send_timeout_records_unknown_without_resending(self):
        self.worker.sender.open_request = Mock(side_effect=TimeoutError)
        await self.client.route_message(self.callback("delivery-1"))
        await self.drain()
        await self.client.route_message(self.callback("delivery-2"))
        await self.drain()

        self.assertEqual(self.state(), ("send_unknown", "network_or_timeout"))
        self.worker.sender.open_request.assert_called_once()

    async def test_expired_reply_target_is_not_used(self):
        frame = self.callback("delivery-1")
        payload = json.loads(frame["data"])
        payload["sessionWebhookExpiredTime"] = 1000
        await self.client.route_message({**frame, "data": json.dumps(payload)})
        await self.drain()

        self.assertEqual(self.state(), ("send_failed", "webhook_expired"))
        self.assertEqual(self.posts, [])

    async def test_stream_runner_stops_when_sdk_retries_first_cancellation(self):
        started = asyncio.Event()
        ended = asyncio.Event()

        async def sdk_start():
            started.set()
            try:
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    await asyncio.sleep(10)
            finally:
                ended.set()

        with patch.object(self.client, "start", sdk_start):
            runner = asyncio.create_task(self.client.run_stream())
            await asyncio.wait_for(started.wait(), 1)
            runner.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(runner, 1)
        self.assertTrue(ended.is_set())
