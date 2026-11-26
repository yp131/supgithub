import errno
import io
import json
import os
import socket
import ssl
from unittest import TestCase
from unittest.mock import MagicMock, Mock, patch
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler

from dingtalk_adapter.inbox import ChatInput, Job, ReplyTarget
from dingtalk_adapter.reply import DingTalkReply, SendResult
from dingtalk_adapter.worker import InboxWorker


HOST = "oapi.dingtalk.com"
URL = f"https://{HOST}/robot/sendBySession?token=fixture-webhook-secret"
REQUEST_ID = "8" * 32
TARGET = ReplyTarget(URL, "fixture-staff", 60)
TEXT = "fixture-private-text"
LOGGER = "dingtalk_adapter.reply"


class DingTalkReplyTests(TestCase):
    def send(self, opener, target=TARGET, request_id=REQUEST_ID):
        sender = DingTalkReply(open_request=opener, clock=lambda: 1)
        with self.assertLogs(LOGGER, level="INFO") as logs:
            result = sender.send(target, TEXT, request_id=request_id)
        self.assertEqual(len(logs.output), 1)
        self.assertNotIn(URL, logs.output[0])
        self.assertNotIn("fixture-webhook-secret", logs.output[0])
        self.assertNotIn(TEXT, logs.output[0])
        return result, logs.output[0]

    def test_open_failures_preserve_unknown_without_retry(self):
        cases = [
            URLError(socket.gaierror(socket.EAI_NONAME, URL)),
            URLError(ConnectionRefusedError(errno.ECONNREFUSED, URL)),
            URLError(ssl.SSLError(ssl.SSL_ERROR_SSL, URL)),
            URLError(TimeoutError(errno.ETIMEDOUT, URL)),
        ]
        cases[1].reason.winerror = 10061
        for error in cases:
            with self.subTest(cause=type(error.reason).__name__):
                opener = Mock(side_effect=error)
                result, log = self.send(opener)
                self.assertEqual(result, SendResult("unknown", "network_or_timeout"))
                opener.assert_called_once()
                self.assertIn(f"request_id={REQUEST_ID} host={HOST}", log)
                self.assertIn("failure_stage=open_response", log)
                self.assertIn(f"exception_type=URLError cause_type={type(error.reason).__name__}", log)
                self.assertIn(f"errno={error.reason.errno}", log)
                self.assertIn(f"winerror={getattr(error.reason, 'winerror', None)}", log)
                self.assertIn("http_status=None errcode=None", log)
                self.assertIn("read_ms=None", log)

    def test_read_timeout_reports_body_stage_and_received_status(self):
        connection = MagicMock()
        response = connection.__enter__.return_value
        response.status = 200
        response.read.side_effect = TimeoutError(errno.ETIMEDOUT, URL)
        opener = Mock(return_value=connection)
        result, log = self.send(opener)
        self.assertEqual(result, SendResult("unknown", "network_or_timeout"))
        opener.assert_called_once()
        response.read.assert_called_once_with(65_537)
        self.assertIn("failure_stage=read_body", log)
        self.assertNotIn("failure_stage=open_response", log)
        self.assertIn("http_status=200", log)
        self.assertRegex(log, r"total_ms=\d+\.\d+ read_ms=\d+\.\d+")

    def test_http_429_preserves_retry_after_without_retrying_inside_sender(self):
        error = HTTPError(URL, 429, URL, {"Retry-After": "4"}, io.BytesIO(b"fixture-private-response"))
        opener = Mock(side_effect=error)
        result, log = self.send(opener)
        self.assertEqual(result, SendResult("retry", "http_429", 4))
        opener.assert_called_once()
        self.assertIn("failure_stage=open_response", log)
        self.assertIn("exception_type=HTTPError", log)
        self.assertIn("http_status=429 errcode=None", log)
        self.assertNotIn("fixture-private-response", log)

    def test_business_code_and_success_preserve_result_and_request_body(self):
        for code, expected in (("310000", SendResult("failed", "business_rejected")), (0, SendResult("sent"))):
            with self.subTest(code=code):
                connection = MagicMock()
                response = connection.__enter__.return_value
                response.status = 200
                response.read.return_value = json.dumps({"errcode": code, "errmsg": "fixture-private-response"}).encode()
                opener = Mock(return_value=connection)
                result, log = self.send(opener)
                self.assertEqual(result, expected)
                opener.assert_called_once()
                request = opener.call_args.args[0]
                self.assertEqual(request.get_method(), "POST")
                self.assertEqual(opener.call_args.kwargs, {"timeout": 5})
                self.assertEqual(json.loads(request.data), {
                    "msgtype": "text", "text": {"content": TEXT}, "at": {"atUserIds": ["fixture-staff"]},
                })
                self.assertIn(f"http_status=200 errcode={code}", log)
                self.assertIn("failure_stage=business_response" if code else "failure_stage=None", log)
                self.assertNotIn("fixture-private-response", log)

    def test_invalid_target_and_request_id_are_not_emitted(self):
        target = ReplyTarget("https://fixture-private-host.test/robot/sendBySession?key=fixture-leak", "", 60)
        opener = Mock()
        result, log = self.send(opener, target, request_id="fixture-private-request")
        self.assertEqual(result, SendResult("failed", "invalid_webhook"))
        opener.assert_not_called()
        self.assertIn("request_id=None host=None", log)
        self.assertIn("failure_stage=validate_target", log)
        for private in ("fixture-private-request", "fixture-private-host", "fixture-leak"):
            self.assertNotIn(private, log)

    def test_worker_correlates_sender_log_and_keeps_unknown_terminal(self):
        inbox = Mock()
        opener = Mock(side_effect=TimeoutError())
        sender = DingTalkReply(open_request=opener, clock=lambda: 1)
        job = Job("sending", ChatInput(REQUEST_ID, "", "", "", "", ""), TARGET, TEXT, 1, 1)
        with self.assertLogs(LOGGER, level="INFO") as logs:
            InboxWorker(inbox, sender)._send(job)
        self.assertIn(f"request_id={REQUEST_ID}", logs.output[0])
        inbox.finish_sending.assert_called_once_with(REQUEST_ID, "send_unknown", "network_or_timeout", delay=0)
        opener.assert_called_once()

    def test_startup_logs_the_constructed_openers_routes_and_redacts_userinfo(self):
        proxy = "http://fixture-user:fixture-password@proxy.example.test:7890"
        with patch.dict(os.environ, {"https_proxy": proxy, "no_proxy": "api.dingtalk.com"}):
            with self.assertLogs(LOGGER, level="INFO") as logs:
                sender = DingTalkReply()
            handler, = (h for h in sender.open_request.__self__.handlers if isinstance(h, ProxyHandler))
            self.assertEqual(handler.proxies["https"], proxy)
            self.assertEqual(sender._route("api.dingtalk.com"), ("direct", True))
            self.assertEqual(sender._route(HOST), ("proxy", False))
        log, = logs.output
        self.assertIn("proxy_host=proxy.example.test proxy_port=7890", log)
        self.assertIn("'api.dingtalk.com': ('direct', True)", log)
        self.assertIn("'oapi.dingtalk.com': ('proxy', False)", log)
        self.assertRegex(log, r"proxy_config_at=\d{4}-\d\d-\d\dT")
        for private in ("fixture-user", "fixture-password", proxy):
            self.assertNotIn(private, log)
