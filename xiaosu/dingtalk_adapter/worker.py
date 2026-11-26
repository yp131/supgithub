"""Process the local inbox independently of the Stream callback."""

import asyncio
import logging
import sqlite3
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from functools import partial
from threading import Event
from typing import Any

from .inbox import ChatInput, Inbox, Job
from .reply import DingTalkReply, SendResult


logger = logging.getLogger(__name__)
PROCESS_TIMEOUT_MESSAGE = "小苏处理超时了，请稍后再试。"
PROCESS_FAILED_MESSAGE = "小苏暂时无法处理这条消息，请稍后再试。"


async def echo_message(chat: ChatInput) -> str:
    # Replace this injected processor with a bridge to ChatService.stream in a later phase.
    return "pong" if chat.text.casefold() == "ping" else f"收到：{chat.text}"


@dataclass(frozen=True)
class ProcessedReply:
    answer: str
    status: str
    sent: SendResult | None = None


class InboxWorker:
    def __init__(
        self,
        inbox: Inbox,
        sender: DingTalkReply,
        processor: Callable[[ChatInput], Coroutine[Any, Any, str]] = echo_message,
        *,
        process_timeout: float = 15,
        stream_processor: Callable[[Job, Callable[[], None]], Awaitable[ProcessedReply]] | None = None,
    ):
        self.inbox = inbox
        self.sender = sender
        self.processor = processor
        self.process_timeout = process_timeout
        self.stream_processor = stream_processor
        self._pending_write: Callable[[], None] | None = None

    async def run(self, stop: Event) -> None:
        while not stop.is_set():
            try:
                worked = await self.run_once()
            except sqlite3.Error:
                logger.error("inbox_storage_error")
                worked = False
            if not worked:
                await asyncio.sleep(0.2)

    async def run_once(self) -> bool:
        if self._pending_write is not None:
            self._flush_pending_write()
            return True
        job = self.inbox.claim()
        if job is None:
            return False
        if job.phase == "processing":
            await self._process(job)
        else:
            self._send(job)
        return True

    def _flush_pending_write(self) -> None:
        write = self._pending_write
        if write is not None:
            write()
            self._pending_write = None

    async def _process(self, job: Job) -> None:
        request_id = job.chat.request_id
        delivery_started = False
        delivery = None

        def mark_started() -> None:
            nonlocal delivery_started
            self.inbox.mark_stream_started(request_id)
            delivery_started = True

        try:
            async with asyncio.timeout(self.process_timeout):
                if self.stream_processor:
                    reply = await self.stream_processor(job, mark_started)
                    answer, status, delivery = reply.answer, reply.status, reply.sent
                else:
                    answer, status = await self.processor(job.chat), "processed"
            if not answer:
                raise ValueError("empty answer")
        except TimeoutError:
            if delivery_started:
                delivery = SendResult("unknown", "card_timeout")
            elif job.process_attempts < 2 and self.inbox.clock() + 1 < job.target.expires_at:
                self._pending_write = partial(
                    self.inbox.finish_processing, request_id, "model_timeout", "", retry_delay=1
                )
                self._flush_pending_write()
                logger.warning("message_process_retry request_id=%s reason=model_timeout", request_id)
                return
            status, answer = "model_timeout", PROCESS_TIMEOUT_MESSAGE
        except Exception:
            status, answer = "processing_failed", PROCESS_FAILED_MESSAGE
            if delivery_started:
                delivery = SendResult("unknown", "card_interrupted")

        if delivery is None:
            self._pending_write = partial(self.inbox.finish_processing, request_id, status, answer)
        else:
            phase = {"sent": "sent", "failed": "send_failed", "unknown": "send_unknown"}[delivery.kind]
            self._pending_write = partial(
                self.inbox.finish_stream, request_id, status, phase, delivery.error,
            )
        self._flush_pending_write()
        logger.info("message_processed request_id=%s status=%s", request_id, status)
        if delivery is not None:
            logger.info("message_delivery request_id=%s status=%s error=%s", request_id, phase, delivery.error)

    def _send(self, job: Job) -> None:
        request_id = job.chat.request_id
        try:
            result = self.sender.send(job.target, job.answer, request_id=request_id)
        except Exception:
            result = SendResult("unknown", "unexpected_sender_error")

        delay = max(2 ** (job.send_attempts - 1), result.retry_after)
        if result.kind == "retry" and job.send_attempts < 3 and self.inbox.clock() + delay < job.target.expires_at:
            phase = "ready"
        elif result.kind == "sent":
            phase = "sent"
        elif result.kind == "unknown":
            phase = "send_unknown"
        else:
            phase = "send_failed"
        self._pending_write = partial(
            self.inbox.finish_sending, request_id, phase, result.error,
            delay=delay if phase == "ready" else 0,
        )
        self._flush_pending_write()
        logger.info("message_delivery request_id=%s status=%s error=%s", request_id, phase, result.error)
