import asyncio
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from dingtalk_stream import AckMessage

from dingtalk_adapter.inbox import Inbox, single_worker
from dingtalk_adapter.reply import SendResult
from dingtalk_adapter.stream import XiaosuBot
from dingtalk_adapter.worker import InboxWorker, ProcessedReply, PROCESS_FAILED_MESSAGE, PROCESS_TIMEOUT_MESSAGE


def text_payload(message_id: str) -> dict:
    return {
        "msgtype": "text",
        "text": {"content": "ping"},
        "msgId": message_id,
        "sessionWebhook": "https://oapi.dingtalk.com/robot/sendBySession?session=fixture",
    }


class XiaosuBotTest(IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "inbox.sqlite3"
        self.now = 100.0
        self.inbox = Inbox(self.path, clock=lambda: self.now)
        self.handler = XiaosuBot(self.inbox)
        self.processor = AsyncMock(return_value="pong")
        self.sender = Mock()
        self.sender.send.return_value = SendResult("sent")
        self.worker = InboxWorker(self.inbox, self.sender, self.processor)

    async def accept(self, message_id="message-1", delivery_id="delivery-1"):
        return await self.handler.accept(text_payload(message_id), delivery_id)

    async def enqueue(self, message_id="message-1", delivery_id="delivery-1"):
        receipt = await self.accept(message_id, delivery_id)
        self.inbox.release(receipt.request_id)
        return receipt

    async def drain(self, worker=None):
        worker = worker or self.worker
        while await worker.run_once():
            pass

    def row(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            return db.execute("SELECT * FROM inbox").fetchone()

    async def test_duplicate_deliveries_send_one_reply_and_ack_both(self) -> None:
        receipts = await asyncio.gather(
            self.enqueue("message-1", "delivery-1"),
            self.enqueue("message-1", "delivery-2"),
        )
        await self.drain()

        self.assertEqual([receipt.code for receipt in receipts], [AckMessage.STATUS_OK] * 2)
        self.assertEqual(receipts[0].request_id, receipts[1].request_id)
        self.processor.assert_awaited_once()
        self.sender.send.assert_called_once()
        self.assertEqual(self.sender.send.call_args.args[1], "pong")

    async def test_separate_messages_with_identical_text_both_receive_replies(self) -> None:
        await self.enqueue("message-1", "delivery-1")
        await self.enqueue("message-2", "delivery-2")
        await self.drain()
        self.assertEqual(self.sender.send.call_count, 2)

    async def test_rejected_send_can_retry_without_reexecuting_business(self) -> None:
        self.sender.send.side_effect = [SendResult("retry", "http_429", 4), SendResult("sent")]
        await self.enqueue()
        await self.drain()
        await self.enqueue(delivery_id="delivery-2")
        self.assertFalse(await self.worker.run_once())
        self.assertEqual(self.row()["phase"], "ready")
        self.now += 4
        await self.drain()
        self.processor.assert_awaited_once()
        self.assertEqual(self.sender.send.call_count, 2)
        self.assertEqual(self.row()["phase"], "sent")

    async def test_accepted_message_recovers_before_ack_release(self) -> None:
        receipt = await self.accept()
        self.assertEqual(self.row()["phase"], "received")
        self.assertFalse(await self.worker.run_once())

        recovered = Inbox(self.path, clock=lambda: self.now)
        recovered.recover()
        worker = InboxWorker(recovered, self.sender, self.processor)
        await self.drain(worker)

        self.assertEqual(self.processor.call_args.args[0].request_id, receipt.request_id)
        self.assertEqual(self.row()["phase"], "sent")
        self.assertEqual(self.row()["reply_url"], "")

    async def test_restart_recovers_processing_but_never_resends_inflight_post(self) -> None:
        await self.enqueue()
        self.assertEqual(self.inbox.claim().phase, "processing")
        self.inbox.recover()
        self.assertTrue(await self.worker.run_once())
        self.assertEqual(self.inbox.claim().phase, "sending")
        self.inbox.recover()

        await self.enqueue(delivery_id="delivery-2")
        self.assertFalse(await self.worker.run_once())
        self.sender.send.assert_not_called()
        self.assertEqual((self.row()["phase"], self.row()["send_error"]), ("send_unknown", "interrupted_send"))
        self.assertEqual(self.row()["reply_url"], "")

    async def test_ready_reply_survives_restart_without_reprocessing(self) -> None:
        await self.enqueue()
        self.assertTrue(await self.worker.run_once())
        self.assertEqual(self.row()["phase"], "ready")

        recovered = Inbox(self.path, clock=lambda: self.now)
        recovered.recover()
        await self.drain(InboxWorker(recovered, self.sender, self.processor))

        self.processor.assert_awaited_once()
        self.sender.send.assert_called_once()
        self.assertEqual(self.row()["phase"], "sent")

    async def test_timeout_retries_once_and_then_delivers_friendly_fallback(self) -> None:
        async def slow_processor(chat):
            await asyncio.Event().wait()

        worker = InboxWorker(self.inbox, self.sender, slow_processor, process_timeout=0.01)
        await self.enqueue()
        await self.drain(worker)
        self.assertEqual(self.row()["process_status"], "model_timeout")
        self.sender.send.assert_not_called()
        self.now += 1
        await self.drain(worker)

        self.assertEqual(self.row()["process_attempts"], 2)
        self.assertEqual(self.row()["process_status"], "model_timeout")
        self.assertEqual(self.sender.send.call_args.args[1], PROCESS_TIMEOUT_MESSAGE)
        self.assertEqual(self.row()["phase"], "sent")

    async def test_processing_error_sends_fallback_and_keeps_failure_status(self) -> None:
        self.processor.side_effect = RuntimeError("private fixture details")
        await self.enqueue()
        await self.drain()
        self.processor.assert_awaited_once()
        self.assertEqual(self.sender.send.call_args.args[1], PROCESS_FAILED_MESSAGE)
        self.assertEqual(self.row()["process_status"], "processing_failed")
        self.assertEqual(self.row()["phase"], "sent")

    async def test_transient_storage_failure_after_post_does_not_resend(self) -> None:
        await self.enqueue()
        self.assertTrue(await self.worker.run_once())
        write = self.inbox.finish_sending
        with patch.object(
            self.inbox, "finish_sending", side_effect=sqlite3.OperationalError("locked")
        ) as finish:
            with self.assertRaises(sqlite3.OperationalError):
                await self.worker.run_once()
            finish.side_effect = write
            await self.drain()
        self.sender.send.assert_called_once()
        self.assertEqual(self.row()["phase"], "sent")

    async def test_delivered_stream_uses_the_real_inbox_transaction_without_plain_resend(self) -> None:
        async def publish(job, mark_started):
            mark_started()
            return ProcessedReply("原文答案", "answered", SendResult("sent"))

        self.worker.stream_processor = publish
        await self.enqueue()
        await self.drain()

        row = self.row()
        self.assertEqual(
            (row["phase"], row["process_status"], row["stream_started"], row["send_attempts"]),
            ("sent", "answered", 1, 1),
        )
        self.sender.send.assert_not_called()

    async def test_second_worker_for_same_database_is_rejected(self) -> None:
        with single_worker(self.path):
            with self.assertRaises(RuntimeError), single_worker(self.path):
                self.fail("second worker acquired the same inbox")
        with single_worker(self.path):
            self.assertTrue(self.path.is_file())
