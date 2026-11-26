"""Verify DeepSeek Chat Completions using only synthetic data."""

import argparse
import json
import os
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from urllib.error import HTTPError, URLError

from app.providers.deepseek_protocol import BASE_URL, DEFAULT_MODEL, MODELS, get_usage, read_event, request

from .probe_model import make_sender


TEXT_MARKER = "DEEPSEEK_PROBE_OK"
TEXT_MESSAGES = [{"role": "user", "content": f"请只返回这段文本：{TEXT_MARKER}"}]
EMPLOYEE = {"employee_id": "001", "department": "合成研发部", "office": "合成海棠园区"}
LOOKUP_MESSAGES = [
    {"role": "system", "content": "员工信息只能从工具取得，禁止猜测。"},
    {"role": "user", "content": "请查员工 001 的 department 和 office，并原样给出这两个字段的值。"},
]
TOOL = {
    "type": "function",
    "function": {
        "name": "get_synthetic_employee",
        "description": "Look up fictional employee fields. Preserve leading zeros in the employee ID.",
        "parameters": {
            "type": "object",
            "properties": {
                "employee_id": {"type": "string", "description": "Three digits, including leading zeros."},
                "fields": {
                    "type": "array",
                    "items": {"type": "string", "enum": ["department", "office"]},
                    "minItems": 2,
                    "maxItems": 2,
                },
            },
            "required": ["employee_id", "fields"],
            "additionalProperties": False,
        },
    },
}
ERRORS = (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError)


@dataclass
class ToolCall:
    call_id: str = ""
    kind: str = ""
    name: str = ""
    arguments: list[str] = field(default_factory=list)

    def merge(self, delta: dict) -> None:
        self.call_id = delta.get("id") or self.call_id
        self.kind = delta.get("type") or self.kind
        function = delta.get("function") or {}
        if function.get("name"):
            self.name += function["name"]
        if function.get("arguments"):
            self.arguments.append(function["arguments"])

    def message(self) -> dict:
        return {
            "id": self.call_id,
            "type": self.kind,
            "function": {"name": self.name, "arguments": "".join(self.arguments)},
        }


@dataclass
class StreamResult:
    text_fragments: list[str] = field(default_factory=list)
    calls: dict[int, ToolCall] = field(default_factory=dict)
    usage: dict[str, int] | None = None
    finish_reason: str | None = None
    ended: bool = False


def read_stream(lines: Iterable[bytes]) -> StreamResult:
    result = StreamResult()
    for raw in lines:
        event = read_event(raw)
        if event is None:
            continue
        if event == "done":
            result.ended = True
            break
        result.usage = get_usage(event) or result.usage
        for choice in event.get("choices") or []:
            delta = choice.get("delta") or {}
            if delta.get("content"):
                result.text_fragments.append(delta["content"])
            for fragment in delta.get("tool_calls") or []:
                index = fragment["index"]
                if type(index) is not int or index < 0:
                    raise ValueError("invalid_tool_index")
                result.calls.setdefault(index, ToolCall()).merge(fragment)
            result.finish_reason = choice.get("finish_reason") or result.finish_reason
    return result


def validate_arguments(call: ToolCall) -> list[str]:
    data = json.loads("".join(call.arguments))
    if not isinstance(data, dict) or data.keys() != {"employee_id", "fields"}:
        raise ValueError("invalid_tool_fields")
    fields = data["fields"]
    if data["employee_id"] != "001" or not isinstance(fields, list) or sorted(fields) != ["department", "office"]:
        raise ValueError("unexpected_tool_arguments")
    return fields


def failure(error: Exception) -> dict:
    if isinstance(error, HTTPError):
        status = error.code
        error.close()
        kind = {401: "authentication", 402: "insufficient_balance", 429: "rate_limited"}.get(
            status, "http_error"
        )
        if status in (408, 504):
            kind = "upstream_timeout"
        return {"status": "failed", "error": kind, "http_status": status}
    cause = error.reason if isinstance(error, URLError) else error
    if isinstance(cause, TimeoutError):
        return {"status": "failed", "error": "client_timeout"}
    if isinstance(error, OSError):
        return {"status": "failed", "error": "network_error"}
    return {"status": "failed", "error": "invalid_response"}


def probe_capabilities(send, model: str) -> dict:
    checks = {
        "text": {"status": "not_verified"},
        "function_calling": {"status": "not_verified"},
        "tool_arguments": {"status": "not_verified"},
        "tool_roundtrip": {"status": "not_verified"},
        "streaming": {"status": "not_verified"},
        "usage": {"status": "not_verified"},
    }
    usage = {}
    try:
        with send(request(model, TEXT_MESSAGES)) as response:
            data = json.load(response)
        usage["text"] = get_usage(data)
        content = data["choices"][0]["message"]["content"]
        checks["text"] = {"status": "verified" if TEXT_MARKER in content else "failed"}
    except ERRORS as error:
        checks["text"] = failure(error)
        if checks["text"]["error"] in {"authentication", "insufficient_balance"}:
            return checks

    options = {"stream": True, "stream_options": {"include_usage": True}}
    synthesis = [{"role": "user", "content": "写两句不同的中文入职欢迎语，每句至少六个字。"}]
    tool_context = False
    try:
        with send(request(model, LOOKUP_MESSAGES, tools=[TOOL], tool_choice="auto", **options)) as response:
            decision = read_stream(response)
        usage["tool"] = decision.usage
    except ERRORS as error:
        checks["function_calling"] = failure(error)
    else:
        call = decision.calls.get(0)
        if (
            decision.ended and decision.finish_reason == "tool_calls" and len(decision.calls) == 1
            and call is not None and call.call_id and call.kind == "function"
            and call.name == TOOL["function"]["name"]
        ):
            checks["function_calling"] = {"status": "verified", "tool": call.name}
            try:
                fields = validate_arguments(call)
            except (ValueError, TypeError):
                checks["tool_arguments"] = {"status": "failed", "error": "invalid_arguments"}
            else:
                checks["tool_arguments"] = {
                    "status": "verified", "employee_id": "001",
                    "fields": fields, "argument_fragments": len(call.arguments),
                }
                synthesis = [
                    *LOOKUP_MESSAGES,
                    {"role": "assistant", "content": None, "tool_calls": [call.message()]},
                    {
                        "role": "tool",
                        "tool_call_id": call.call_id,
                        "content": json.dumps({key: EMPLOYEE[key] for key in fields}, ensure_ascii=False),
                    },
                ]
                tool_context = True
        else:
            checks["function_calling"] = {"status": "failed", "error": "unexpected_tool_call"}

    try:
        started = time.monotonic()
        final_options = {"tools": [TOOL], "tool_choice": "none"} if tool_context else {}
        with send(request(model, synthesis, **options, **final_options)) as response:
            answer = read_stream(response)
        usage["stream"] = answer.usage
        complete = answer.ended and answer.finish_reason == "stop"
        checks["streaming"] = {
            "status": "verified" if complete and len(answer.text_fragments) > 1 else "failed",
            "text_chunks": len(answer.text_fragments),
            "duration_ms": round((time.monotonic() - started) * 1000),
        }
        if tool_context:
            text = "".join(answer.text_fragments)
            used = all(EMPLOYEE[field] in text for field in ("department", "office"))
            checks["tool_roundtrip"] = {"status": "verified" if complete and used else "failed"}
    except ERRORS as error:
        checks["streaming"] = failure(error)
        if tool_context:
            checks["tool_roundtrip"] = dict(checks["streaming"])

    checks["usage"] = {
        "status": "verified" if len(usage) == 3 and all(usage.values()) else "failed",
        "requests": usage,
    }
    return checks


def verify_failure(send, model: str, expected: str) -> dict:
    try:
        with send(request(model, TEXT_MESSAGES)):
            return {"status": "failed", "error": "unexpected_success"}
    except ERRORS as error:
        result = failure(error)
        if result["error"] == expected:
            result["status"] = "verified"
        return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--negative-only", action="store_true", help="Run without an actual API key.")
    arguments = parser.parse_args()

    endpoint = (os.getenv("DEEPSEEK_BASE_URL") or BASE_URL).rstrip("/")
    model = os.getenv("DEEPSEEK_MODEL") or DEFAULT_MODEL
    if endpoint not in {BASE_URL, BASE_URL + "/v1"} or model not in MODELS:
        print(json.dumps({"source": "real_api", "configuration": {"status": "failed", "error": "unsupported_config"}}))
        return 2

    key = os.getenv("DEEPSEEK_API_KEY")
    if arguments.negative_only or not key:
        checks = {
            name: {"status": "not_verified", "reason": "negative_only" if arguments.negative_only else "missing_api_key"}
            for name in ("text", "function_calling", "tool_arguments", "tool_roundtrip", "streaming", "usage")
        }
    else:
        checks = probe_capabilities(make_sender(endpoint, key), model)

    invalid_key = "deepseek-probe-deliberately-invalid"
    checks["invalid_key"] = verify_failure(make_sender(endpoint, invalid_key), model, "authentication")
    checks["timeout"] = verify_failure(make_sender(endpoint, invalid_key, timeout=0.001), model, "client_timeout")
    print(json.dumps({"source": "real_api", "model": model, "checks": checks}, ensure_ascii=False))
    if not key and not arguments.negative_only:
        return 2
    required = ("invalid_key", "timeout") if arguments.negative_only else checks
    return 0 if all(checks[name]["status"] == "verified" for name in required) else 1


if __name__ == "__main__":
    raise SystemExit(main())
