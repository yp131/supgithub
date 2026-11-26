"""Bridge ChatService events to DingTalk without exposing transport to business code."""

import logging
import time
from asyncio import sleep
from collections.abc import Callable
from contextlib import aclosing

from app.services.chat import AnswerComplete, ChatRequest, ChatResult, ChatService, UNAVAILABLE
from app.services.memory import ConversationKey

from .card import CardRejected, CardUnknown, DingTalkCards
from .inbox import Job
from .reply import SendResult
from .worker import ProcessedReply


logger = logging.getLogger(__name__)
CARD_FRAME_INTERVAL = 0.5


def format_answer(result: ChatResult, *, markdown: bool = False) -> str:
    if not result.citations:
        return result.text
    lines = [result.text, "", "原文出处"]
    for citation in result.citations:
        if markdown:
            label = citation.label.replace("[", "［").replace("]", "］")
            lines.append(f"- [{label}]({citation.url})")
        else:
            lines.extend([citation.label, citation.url])
    return "\n".join(lines)


class RagReply:
    def __init__(self, chat: ChatService, cards: DingTalkCards | None = None):
        self.chat = chat
        self.cards = cards

    async def __call__(self, job: Job, mark_started: Callable[[], None]) -> ProcessedReply:
        incoming = job.chat
        if incoming.text.casefold() == "ping":
            return ProcessedReply("pong", "processed")
        request = ChatRequest(
            incoming.request_id, ConversationKey(incoming.tenant_id, incoming.chat_id, incoming.user_id),
            incoming.text,
        )
        cards = self.cards
        card_id = ""
        delivery_error: str | None = None
        text = ""
        last_update: float | None = None
        result = ChatResult(UNAVAILABLE, "error")
        async with aclosing(self.chat.stream(request)) as events:
            async for event in events:
                if isinstance(event, AnswerComplete):
                    result = event.result
                    break
                text += event.text
                if cards is None or delivery_error:
                    continue
                try:
                    if not card_id:
                        try:
                            card_id = await cards.start(job, mark_started)
                        except CardRejected as error:
                            logger.warning("card_text_fallback request_id=%s reason=%s", incoming.request_id, error)
                            cards = None
                            continue
                        await sleep(CARD_FRAME_INTERVAL)
                        await cards.begin(card_id, text)
                        await sleep(CARD_FRAME_INTERVAL)
                    if last_update is None or time.monotonic() - last_update >= CARD_FRAME_INTERVAL:
                        await cards.write(card_id, text)
                        last_update = time.monotonic()
                except (CardUnknown, CardRejected) as error:
                    delivery_error = str(error)

        answer = format_answer(result)
        if cards is not None and card_id:
            card_answer = format_answer(result, markdown=True)
            failed = result.status != "answered"
            if not delivery_error:
                try:
                    if last_update is not None:
                        remaining = CARD_FRAME_INTERVAL - (time.monotonic() - last_update)
                        if remaining > 0:
                            await sleep(remaining)
                    await cards.write(card_id, card_answer, final=True, failed=failed)
                except (CardUnknown, CardRejected) as error:
                    delivery_error = str(error)
            try:
                await cards.finish(card_id, card_answer, failed=failed)
            except (CardUnknown, CardRejected) as error:
                return ProcessedReply(answer, result.status, SendResult("unknown", str(error)))
            if delivery_error:
                logger.warning(
                    "card_finished_after_stream_error request_id=%s reason=%s", incoming.request_id, delivery_error,
                )
            return ProcessedReply(answer, result.status, SendResult("sent"))
        if delivery_error:
            return ProcessedReply(answer, result.status, SendResult("unknown", delivery_error))
        return ProcessedReply(answer, result.status)
