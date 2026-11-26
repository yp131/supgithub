"""Run two synthetic Chat Completions requests and print only capability results."""

import json
import os
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


TOOL = {
    "type": "function",
    "function": {
        "name": "get_employee",
        "description": "Look up the department of a synthetic employee by their employee ID.",
        "parameters": {
            "type": "object",
            "properties": {"employee_id": {"type": "string"}},
            "required": ["employee_id"],
            "additionalProperties": False,
        },
    },
}
QUESTION = {"role": "user", "content": "员工 001 是哪个部门的？请查询当前的模拟员工记录。"}
EXPECTED_ARGS = {"employee_id": "001"}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def make_sender(base_url, api_key, *, timeout=15):
    endpoint = urlsplit(base_url)
    loopback = endpoint.hostname in {"localhost", "127.0.0.1", "::1"}
    if (
        not endpoint.hostname
        or endpoint.username is not None
        or endpoint.password is not None
        or endpoint.query
        or endpoint.fragment
        or (endpoint.scheme != "https" and not (endpoint.scheme == "http" and loopback))
        or (not loopback and not api_key)
    ):
        raise ValueError("invalid_model_endpoint")

    opener = build_opener(NoRedirect())
    url = base_url.rstrip("/") + "/chat/completions"
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    def send(payload):
        request = Request(url, json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
        return opener.open(request, timeout=timeout)

    return send


def get_usage(data):
    usage = data.get("usage")
    if not isinstance(usage, dict):
        return None
    keys = ("prompt_tokens", "completion_tokens", "total_tokens")
    if any(type(usage.get(key)) is not int or usage[key] < 0 for key in keys):
        return None
    return {key: usage[key] for key in keys}


def parse_stream(response):
    chunks = 0
    usage = None
    ended = False
    for raw_line in response:
        line = raw_line.decode("utf-8").strip()
        if not line.startswith("data:"):
            continue
        value = line[5:].strip()
        if value == "[DONE]":
            ended = True
            break
        item = json.loads(value)
        if item.get("error"):
            raise ValueError("stream_error")
        usage = get_usage(item) or usage
        for choice in item.get("choices", []):
            if choice.get("delta", {}).get("content"):
                chunks += 1
    return chunks, usage, ended


def error_label(error):
    if isinstance(error, HTTPError):
        return f"http_{error.code}"
    if isinstance(error, (URLError, OSError)):
        return "network_or_timeout"
    return "invalid_provider_response"


def probe(send, model):
    results = {
        "function_calling": "failed",
        "tool_arguments": "failed",
        "streaming": "failed",
        "non_stream_usage": None,
        "stream_usage": None,
    }
    messages = [QUESTION]
    synthesis = [{"role": "user", "content": "用中文写两句简短的模拟入职欢迎语。"}]
    try:
        with send({"model": model, "messages": messages, "tools": [TOOL], "tool_choice": "auto"}) as response:
            data = json.load(response)
        results["non_stream_usage"] = get_usage(data)
        message = data["choices"][0]["message"]
        calls = message.get("tool_calls") or []
        if len(calls) == 1 and calls[0]["function"]["name"] == TOOL["function"]["name"]:
            results["function_calling"] = "passed"
            if json.loads(calls[0]["function"]["arguments"]) == EXPECTED_ARGS:
                results["tool_arguments"] = "passed"
                synthesis = [
                    *messages,
                    {"role": "assistant", "content": message.get("content"), "tool_calls": calls},
                    {
                        "role": "tool",
                        "tool_call_id": calls[0]["id"],
                        "content": '{"employee_id":"001","department":"模拟研发部"}',
                    },
                ]
    except (OSError, ValueError, KeyError, IndexError, TypeError) as error:
        results["decision_error"] = error_label(error)

    try:
        with send(
            {
                "model": model,
                "messages": synthesis,
                "stream": True,
                "stream_options": {"include_usage": True},
            }
        ) as response:
            count, usage, ended = parse_stream(response)
        results["text_chunks"] = count
        results["stream_usage"] = usage
        if count >= 2 and ended:
            results["streaming"] = "passed"
    except (OSError, ValueError, KeyError, TypeError) as error:
        results["stream_error"] = error_label(error)

    return results


def main():
    base_url = os.getenv("LLM_BASE_URL")
    model = os.getenv("LLM_MODEL")
    if not base_url or not model:
        print(json.dumps({"state": "not_verified", "reason": "missing_LLM_BASE_URL_or_LLM_MODEL"}))
        return 2
    try:
        sender = make_sender(base_url, os.getenv("LLM_API_KEY"))
    except ValueError:
        print(json.dumps({"state": "not_verified", "reason": "invalid_model_endpoint_or_missing_credential"}))
        return 2
    results = probe(sender, model)
    print(json.dumps(results, ensure_ascii=False))
    passed = all(results[key] == "passed" for key in ("function_calling", "tool_arguments", "streaming"))
    return 0 if passed and results["non_stream_usage"] and results["stream_usage"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
