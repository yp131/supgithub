"""Text replies via the short-lived DingTalk session webhook."""

import json
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener, proxy_bypass

from .inbox import ReplyTarget

logger = logging.getLogger(__name__)
DINGTALK_HOSTS = ("api.dingtalk.com", "oapi.dingtalk.com")


@dataclass(frozen=True)
class SendResult:
    kind: Literal["sent", "retry", "failed", "unknown"]
    error: str | None = None
    retry_after: int = 0


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def is_session_webhook(url: str) -> bool:
    try:
        endpoint = urlsplit(url)
        return (
            endpoint.scheme == "https"
            and endpoint.netloc in DINGTALK_HOSTS
            and endpoint.path == "/robot/sendBySession"
            and bool(endpoint.query)
            and not endpoint.fragment
        )
    except ValueError:
        return False


def _proxy_endpoint(proxy: str | None) -> tuple[str | None, int | None]:
    if not proxy:
        return None, None
    try:
        endpoint = urlsplit(proxy if "://" in proxy else "//" + proxy)
        hostname = endpoint.hostname
        if hostname and re.fullmatch(r"[A-Za-z0-9.:-]{1,253}", hostname):
            return hostname, endpoint.port
    except ValueError:
        pass
    return None, None


def _exception_fields(error: Exception | None) -> tuple[str | None, str | None, int | None, int | None]:
    if error is None:
        return None, None, None, None
    cause = error.reason if isinstance(error, URLError) and isinstance(error.reason, BaseException) else error
    return (
        _type_name(error), _type_name(cause),
        _numeric_field(getattr(cause, "errno", None)), _numeric_field(getattr(cause, "winerror", None)),
    )


def _numeric_field(value: object) -> int | None:
    return int(value) if isinstance(value, int) and not isinstance(value, bool) else None


def _type_name(error: BaseException) -> str:
    name = type(error).__name__
    return name if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", name) else "unknown_exception"


@dataclass
class _SendTrace:
    host: str | None = None
    route: tuple[str, bool | None] = ("unknown", None)
    stage: str = "validate_target"
    http_status: int | None = None
    errcode: int | None = None
    read_ms: float | None = None
    error: Exception | None = None


class DingTalkReply:
    def __init__(self, *, open_request=None, clock=time.time):
        self._custom_opener = bool(open_request)
        self._https_proxy = None
        if self._custom_opener:
            self.open_request = open_request
        else:
            opener = build_opener(NoRedirect())
            handler = next((item for item in opener.handlers if isinstance(item, ProxyHandler)), None)
            self._https_proxy = handler.proxies.get("https") if handler else None
            self.open_request = opener.open
        proxy_host, proxy_port = _proxy_endpoint(self._https_proxy)
        logger.info(
            "dingtalk_text_sender_ready proxy_config_at=%s proxy_host=%s proxy_port=%s routes=%s",
            datetime.now(timezone.utc).isoformat(), proxy_host, proxy_port,
            {host: self._route(host) for host in DINGTALK_HOSTS},
        )
        self.clock = clock

    def _route(self, host: str | None) -> tuple[str, bool | None]:
        if host is None or self._custom_opener:
            return "unknown", None
        if not self._https_proxy:
            return "direct", False
        try:
            bypass = proxy_bypass(host)
        except (OSError, ValueError):
            return "unknown", None
        return ("direct" if bypass else "proxy"), bypass

    def send(self, target: ReplyTarget, text: str, *, request_id: str | None = None) -> SendResult:
        started = time.monotonic()
        trace = _SendTrace()
        result = None
        try:
            result = self._send(target, text, trace)
            return result
        except Exception as error:
            trace.error = error
            raise
        finally:
            elapsed = round((time.monotonic() - started) * 1000, 3)
            mode, bypass = trace.route
            error_type, cause_type, errno, winerror = _exception_fields(trace.error)
            logger.info(
                "dingtalk_text_send request_id=%s host=%s proxy_mode=%s proxy_bypass=%s "
                "stage=%s failure_stage=%s result=%s exception_type=%s cause_type=%s errno=%s winerror=%s "
                "http_status=%s errcode=%s total_ms=%s read_ms=%s",
                request_id if isinstance(request_id, str) and re.fullmatch(r"[0-9a-f]{32}", request_id) else None,
                trace.host, mode, bypass, trace.stage, None if result and result.kind == "sent" else trace.stage,
                result.kind if result else None, error_type, cause_type, errno, winerror,
                trace.http_status, trace.errcode, elapsed, trace.read_ms,
            )

    def _send(self, target: ReplyTarget, text: str, trace: _SendTrace) -> SendResult:
        if target.expires_at <= self.clock():
            return SendResult("failed", "webhook_expired")
        if not is_session_webhook(target.url):
            return SendResult("failed", "invalid_webhook")

        trace.host = urlsplit(target.url).netloc
        trace.route = self._route(trace.host)
        payload = {"msgtype": "text", "text": {"content": text}}
        if target.staff_id:
            payload["at"] = {"atUserIds": [target.staff_id]}
        request = Request(
            target.url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            method="POST",
        )
        trace.stage = "open_response"
        try:
            with self.open_request(request, timeout=5) as response:
                trace.http_status = _numeric_field(getattr(response, "status", None))
                trace.stage = "read_body"
                read_started = time.monotonic()
                try:
                    raw = response.read(65_537)
                finally:
                    trace.read_ms = round((time.monotonic() - read_started) * 1000, 3)
        except HTTPError as error:
            trace.error = error
            trace.http_status = _numeric_field(error.code)
            with error:
                if error.code == 429:
                    retry_after = error.headers.get("Retry-After", "") if error.headers else ""
                    seconds = 0
                    if retry_after.isascii() and retry_after.isdecimal() and len(retry_after) <= 6:
                        seconds = int(retry_after)
                    return SendResult("retry", "http_429", seconds)
                if 400 <= error.code < 500 and error.code not in (408, 409):
                    return SendResult("failed", f"http_{error.code}")
                return SendResult("unknown", f"http_{error.code}")
        except (URLError, OSError) as error:
            trace.error = error
            return SendResult("unknown", "network_or_timeout")

        trace.stage = "decode_response"
        try:
            data = json.loads(raw) if len(raw) <= 65_536 else None
        except ValueError as error:
            trace.error = error
            return SendResult("unknown", "invalid_response_json")
        code = data.get("errcode") if isinstance(data, dict) else None
        if isinstance(code, str) and len(code) <= 12:
            digits = code.removeprefix("-")
            if digits.isascii() and digits.isdecimal():
                code = int(code)
        if type(code) is not int:
            return SendResult("unknown", "invalid_response_code")
        trace.errcode = code
        trace.stage = "complete" if code == 0 else "business_response"
        return SendResult("sent") if code == 0 else SendResult("failed", "business_rejected")
