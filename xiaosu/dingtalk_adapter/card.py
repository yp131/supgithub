"""Publish one DingTalk AI card with bounded, checked HTTP calls."""

import logging
import re
import time
from collections.abc import Callable
from uuid import uuid4

import aiohttp

from .inbox import Job


OPENAPI = "https://api.dingtalk.com"
CARD_FIELD = "content"
logger = logging.getLogger(__name__)


def _error_field(value: object) -> str:
    return value if isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_.-]{1,90}", value) else "-"


class CardRejected(Exception):
    """No card was delivered."""


class CardUnknown(Exception):
    """A card may already be visible."""


class DingTalkCards:
    def __init__(self, app_key: str, app_secret: str, template_id: str):
        self.app_key = app_key
        self._secret = app_secret
        self.template_id = template_id
        self._token = ""
        self._token_until = 0.0

    async def _call(self, method: str, path: str, payload: dict, *, token: str = "") -> dict:
        headers = {"x-acs-dingtalk-access-token": token} if token else {}
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5), trust_env=True) as session:
                async with session.request(
                    method, OPENAPI + path, json=payload, headers=headers, allow_redirects=False,
                ) as response:
                    request_id = payload.get("outTrackId", "-")
                    if response.status >= 300:
                        try:
                            body = await response.json(content_type=None)
                        except (aiohttp.ClientError, ValueError):
                            body = None
                        fields = body if isinstance(body, dict) else {}
                        logger.warning(
                            "card_http_error request_id=%s path=%s finalize=%s http=%s code=%s ding_request_id=%s",
                            request_id, path, payload.get("isFinalize"), response.status,
                            _error_field(fields.get("code")),
                            _error_field(fields.get("requestId") or fields.get("requestid")),
                        )
                        if response.status in (400, 401, 403, 404, 422, 429):
                            raise CardRejected(f"http_{response.status}")
                        raise CardUnknown(f"http_{response.status}")
                    body = await response.json(content_type=None)
                    if not isinstance(body, dict):
                        raise CardUnknown("invalid_card_response")
                    if (
                        body.get("success") is False or body.get("result") is False
                        or body.get("code", 0) not in (0, "0", "OK")
                    ):
                        raise CardRejected("card_business_rejected")
                    if request_id != "-":
                        logger.info(
                            "card_api_accepted request_id=%s path=%s finalize=%s http=%s",
                            request_id, path, payload.get("isFinalize"), response.status,
                        )
                    return body
        except (aiohttp.ClientError, TimeoutError, ValueError):
            raise CardUnknown("card_network_or_protocol_error") from None

    async def _access_token(self) -> str:
        if self._token and time.monotonic() < self._token_until:
            return self._token
        try:
            data = await self._call(
                "POST", "/v1.0/oauth2/accessToken", {"appKey": self.app_key, "appSecret": self._secret},
            )
            token, expiry = data["accessToken"], int(data.get("expireIn", 300))
            if not isinstance(token, str) or not token:
                raise ValueError("empty_token")
        except (CardRejected, CardUnknown, ValueError, TypeError, KeyError):
            raise CardRejected("card_token_unavailable") from None
        self._token, self._token_until = token, time.monotonic() + max(0, expiry - 30)
        return token

    async def start(self, job: Job, mark_started: Callable[[], None]) -> str:
        destination = {}
        if job.target.conversation_type == "2" and job.chat.chat_id:
            destination = {
                "openSpaceId": f"dtv1.card//IM_GROUP.{job.chat.chat_id}",
                "imGroupOpenDeliverModel": {"robotCode": self.app_key},
                "imGroupOpenSpaceModel": {"supportForward": False},
            }
        elif job.target.conversation_type == "1" and job.target.staff_id:
            destination = {
                "openSpaceId": f"dtv1.card//IM_ROBOT.{job.target.staff_id}",
                "imRobotOpenDeliverModel": {"spaceType": "IM_ROBOT"},
                "imRobotOpenSpaceModel": {"supportForward": False},
            }
        if not destination:
            raise CardRejected("card_destination_unavailable")
        token = await self._access_token()
        card_id = job.chat.request_id
        mark_started()
        data = await self._call("POST", "/v1.0/card/instances/createAndDeliver", {
            "cardTemplateId": self.template_id, "outTrackId": card_id, "callbackType": "STREAM",
            "cardData": {"cardParamMap": {"flowStatus": "1", CARD_FIELD: ""}}, **destination,
        }, token=token)
        results = data.get("result")
        if isinstance(results, dict) and results.get("success") is False:
            raise CardRejected("card_delivery_rejected")
        if isinstance(results, dict) and isinstance(results.get("deliverResults"), list):
            results = results["deliverResults"]
        if isinstance(results, list) and results and all(
            isinstance(row, dict) and row.get("success") is False for row in results
        ):
            raise CardRejected("card_delivery_rejected")
        if not isinstance(results, (dict, list)) or not results:
            raise CardUnknown("card_delivery_not_confirmed")
        return card_id

    async def begin(self, card_id: str, text: str) -> None:
        await self._update(card_id, text, flow_status="2")

    async def write(self, card_id: str, text: str, *, final: bool = False, failed: bool = False) -> None:
        token = await self._access_token()
        await self._call("PUT", "/v1.0/card/streaming", {
            "outTrackId": card_id, "guid": str(uuid4()), "key": CARD_FIELD, "content": text,
            "isFull": True, "isFinalize": final, "isError": failed,
        }, token=token)

    async def finish(self, card_id: str, text: str, *, failed: bool = False) -> None:
        await self._update(card_id, text, flow_status="5" if failed else "3")

    async def _update(self, card_id: str, text: str, *, flow_status: str) -> None:
        token = await self._access_token()
        await self._call("PUT", "/v1.0/card/instances", {
            "outTrackId": card_id,
            "cardData": {"cardParamMap": {"flowStatus": flow_status, CARD_FIELD: text}},
            "cardUpdateOptions": {"updateCardDataByKey": True},
        }, token=token)
