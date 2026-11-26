"""DingTalk subscription, callback normalization, and acknowledgement."""

import asyncio
import json
import logging
import sqlite3
from dataclasses import dataclass

from dingtalk_stream import (
    AckMessage,
    CallbackHandler,
    CallbackMessage,
    ChatbotMessage,
    Credential,
    DingTalkStreamClient,
)

from .inbox import Inbox, InboxFull, ReplyTarget
from .reply import is_session_webhook


logger = logging.getLogger(__name__)
ACK_TIMEOUT_SECONDS = 2


@dataclass(frozen=True)
class Receipt:
    code: int
    message: str
    request_id: str | None = None


def text_field(data: dict, name: str) -> str:
    value = data.get(name)
    return value.strip() if isinstance(value, str) else ""


class XiaosuBot(CallbackHandler):
    def __init__(self, inbox: Inbox):
        super().__init__()
        self.inbox = inbox

    async def accept(self, data: object, delivery_id: str) -> Receipt:
        if not isinstance(data, dict) or not text_field(data, "msgtype"):
            return Receipt(AckMessage.STATUS_BAD_REQUEST, "invalid_payload")
        if data["msgtype"] != "text":
            return Receipt(AckMessage.STATUS_OK, "OK")
        if not isinstance(data.get("text"), dict):
            return Receipt(AckMessage.STATUS_BAD_REQUEST, "invalid_text")

        question = text_field(data["text"], "content")
        if not question:
            return Receipt(AckMessage.STATUS_OK, "OK")
        url = text_field(data, "sessionWebhook")
        if not is_session_webhook(url):
            return Receipt(AckMessage.STATUS_BAD_REQUEST, "invalid_webhook")
        now = self.inbox.clock()
        try:
            expiry_ms = data.get("sessionWebhookExpiredTime")
            expiry = now + 300 if expiry_ms is None else int(expiry_ms) / 1000
        except (TypeError, ValueError, OverflowError):
            return Receipt(AckMessage.STATUS_BAD_REQUEST, "invalid_webhook_expiry")

        staff_id = text_field(data, "senderStaffId")
        try:
            request_id, created = await asyncio.to_thread(
                self.inbox.accept,
                text_field(data, "msgId") or delivery_id,
                text_field(data, "chatbotCorpId"),
                text_field(data, "conversationId"),
                text_field(data, "senderId") or staff_id,
                question,
                ReplyTarget(url, staff_id, expiry, text_field(data, "conversationType")),
            )
        except InboxFull:
            logger.warning("inbox_full")
            return Receipt(AckMessage.STATUS_SYSTEM_EXCEPTION, "inbox_full")
        except sqlite3.Error:
            logger.error("inbox_accept_storage_error")
            return Receipt(AckMessage.STATUS_SYSTEM_EXCEPTION, "storage_error")

        logger.info("message_received request_id=%s duplicate=%s", request_id, not created)
        return Receipt(AckMessage.STATUS_OK, "OK", request_id)


class XiaosuStreamClient(DingTalkStreamClient):
    def __init__(self, credential: Credential, inbox: Inbox):
        # SDK 0.24 logs the raw connection ticket at INFO and response bodies on errors.
        super().__init__(credential, logger=logging.Logger("dingtalk_stream", logging.CRITICAL + 1))
        self.receiver = XiaosuBot(inbox)
        self.register_callback_handler(ChatbotMessage.TOPIC, self.receiver)

    async def run_stream(self) -> None:
        task = asyncio.create_task(self.start())
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            task.cancel()
            await asyncio.sleep(0)
            # SDK 0.24 treats the first cancellation as a reconnect and sleeps.
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            raise

    def open_connection(self):
        try:
            connection = super().open_connection()
        except ValueError:
            connection = None
        if not isinstance(connection, dict) or not connection.get("endpoint") or not connection.get("ticket"):
            logger.warning("stream_ticket_unavailable")
            return None
        logger.info("stream_ticket_acquired")
        return connection

    async def route_message(self, frame: dict):
        headers = frame.get("headers")
        if (
            frame.get("type") != CallbackMessage.TYPE
            or not isinstance(headers, dict)
            or headers.get("topic") != ChatbotMessage.TOPIC
        ):
            return await super().route_message(frame)

        delivery_id = text_field(headers, "messageId")
        if not delivery_id:
            logger.warning("stream_callback_missing_delivery_id")
            return ""
        socket = self.websocket
        try:
            data = json.loads(frame.get("data", ""))
        except (TypeError, ValueError, RecursionError):
            receipt = Receipt(AckMessage.STATUS_BAD_REQUEST, "invalid_json")
        else:
            receipt = await self.receiver.accept(data, delivery_id)

        ack = AckMessage()
        ack.code = receipt.code
        ack.message = receipt.message
        ack.headers.message_id = delivery_id
        ack.headers.content_type = "application/json"
        ack.data = {"response": None}
        try:
            async with asyncio.timeout(ACK_TIMEOUT_SECONDS):
                await socket.send(json.dumps(ack.to_dict()))
            if receipt.request_id:
                logger.info("message_ack request_id=%s code=%s", receipt.request_id, ack.code)
        except Exception as error:
            logger.warning("stream_ack_failed request_id=%s reason=%s", receipt.request_id, type(error).__name__)
        finally:
            if receipt.request_id:
                try:
                    await asyncio.to_thread(self.receiver.inbox.release, receipt.request_id)
                except sqlite3.Error:
                    logger.error("inbox_release_deferred request_id=%s", receipt.request_id)
        return ""
