"""Cancellable asynchronous DeepSeek SSE transport."""

from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Protocol

import aiohttp

from .deepseek_protocol import BASE_URL, MODELS, get_usage, read_event, request


@dataclass(frozen=True)
class ModelDelta:
    text: str


@dataclass(frozen=True)
class ModelDone:
    usage: dict[str, int] | None


class ModelProvider(Protocol):
    model: str

    def stream(self, messages: list[dict]) -> AsyncIterator[ModelDelta | ModelDone]: ...


class ProviderError(Exception):
    pass


class DeepSeekProvider:
    def __init__(self, base_url: str, model: str, api_key: str):
        self.base_url = base_url.rstrip("/")
        if self.base_url not in {BASE_URL, BASE_URL + "/v1"} or model not in MODELS or not api_key:
            raise ValueError("invalid_deepseek_settings")
        self.model = model
        self._api_key = api_key

    async def stream(self, messages: list[dict]) -> AsyncIterator[ModelDelta | ModelDone]:
        payload = request(
            self.model, messages, stream=True, stream_options={"include_usage": True}, temperature=0,
        )
        usage = None
        finish = None
        try:
            timeout = aiohttp.ClientTimeout(total=12, connect=5)
            async with aiohttp.ClientSession(timeout=timeout, trust_env=True) as session:
                async with session.post(
                    self.base_url + "/chat/completions", json=payload, allow_redirects=False,
                    headers={"Authorization": f"Bearer {self._api_key}"},
                ) as response:
                    if response.status != 200:
                        raise ProviderError(f"deepseek_http_{response.status}")
                    async for line in response.content:
                        item = read_event(line)
                        if item is None:
                            continue
                        if item == "done":
                            if finish != "stop":
                                raise ProviderError("deepseek_incomplete_answer")
                            yield ModelDone(usage)
                            return
                        usage = get_usage(item) or usage
                        for choice in item.get("choices") or []:
                            delta = choice.get("delta") or {}
                            if delta.get("content"):
                                yield ModelDelta(delta["content"])
                            finish = choice.get("finish_reason") or finish
        except TimeoutError:
            raise
        except (aiohttp.ClientError, ValueError, TypeError, AttributeError) as error:
            raise ProviderError(f"deepseek_{type(error).__name__}") from None
        raise ProviderError("deepseek_stream_ended_early")
