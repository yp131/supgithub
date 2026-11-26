"""Shared Chat Completions wire contract for the probe and production provider."""

import json
from typing import Literal


BASE_URL = "https://api.deepseek.com"
DEFAULT_MODEL = "deepseek-flash"
MODELS = {DEFAULT_MODEL, "deepseek-v4-pro"}


def request(model: str, messages: list[dict], **options) -> dict:
    return {
        "model": model, "messages": messages, "thinking": {"type": "disabled"},
        "max_tokens": 96, **options,
    }


def get_usage(data: dict) -> dict[str, int] | None:
    usage = data.get("usage")
    keys = ("prompt_tokens", "completion_tokens", "total_tokens")
    if not isinstance(usage, dict) or any(type(usage.get(key)) is not int or usage[key] < 0 for key in keys):
        return None
    return {key: usage[key] for key in keys}


def read_event(raw: bytes) -> dict | Literal["done"] | None:
    if not raw.startswith(b"data:"):
        return None
    value = raw[5:].strip()
    if value == b"[DONE]":
        return "done"
    event = json.loads(value)
    if not isinstance(event, dict) or event.get("error"):
        raise ValueError("invalid_stream_event")
    return event
