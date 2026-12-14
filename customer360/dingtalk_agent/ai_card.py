from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import socket
import time
import urllib.error
import urllib.request
import uuid
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any


LOGGER = logging.getLogger(__name__)

AI_CARD_FRAME_GAP_SECONDS = 0.5
AI_CARD_REPAIR_DELAY_SECONDS = 3.0


class AiCardError(RuntimeError):
    pass


class CardNotSentError(AiCardError):
    """Connection establishment failed before an HTTP request could be sent."""


class CardRateLimitError(AiCardError):
    def __init__(self, retry_after: float = 2.0) -> None:
        super().__init__("DingTalk temporarily rate-limited a card operation.")
        self.retry_after = retry_after


class CardRateLimiter:
    """Shared by the worker's card clients; wait only on load or server backoff.

    Twenty starts per rolling second is our conservative budget, not an assertion
    about the account's DingTalk quota. All access runs on the worker event loop.
    """

    def __init__(self, max_calls: int = 20, period: float = 1.0) -> None:
        if max_calls < 1 or not math.isfinite(period) or period <= 0:
            raise ValueError("Card rate budget must be positive and finite.")
        self.max_calls = max_calls
        self.period = period
        self._starts: deque[float] = deque()
        self._blocked_until = 0.0

    def defer(self, seconds: float) -> None:
        self._blocked_until = max(self._blocked_until, time.monotonic() + seconds)

    async def acquire(self) -> None:
        deadline = time.monotonic() + 30.0
        while True:
            now = time.monotonic()
            while self._starts and self._starts[0] <= now - self.period:
                self._starts.popleft()
            ready_at = self._blocked_until
            if len(self._starts) >= self.max_calls:
                ready_at = max(ready_at, self._starts[0] + self.period)
            if ready_at <= now:
                # No await between checking and consuming the shared budget.
                self._starts.append(now)
                return
            if ready_at > deadline:
                raise CardRateLimitError(ready_at - now)
            await asyncio.sleep(ready_at - now)


def resolve_template_id(value: str | None) -> str:
    template_id = (value or "").strip()
    return template_id


@dataclass
class AiCardSession:
    client: "DingTalkAiCardClient"
    out_track_id: str
    inputting: bool = False
    process_query_key: str | None = None
    conversation_id: str | None = None

    async def recall(self) -> None:
        """Recall this exact delivered message, never guess from outTrackId."""
        if not self.process_query_key:
            raise AiCardError("Card delivery receipt is unavailable for recall.")
        payload = {"robotCode": str(self.client.dingtalk_client.credential.client_id),
                   "processQueryKeys": [self.process_query_key]}
        path = "/v1.0/robot/otoMessages/batchRecall"
        if self.conversation_id:
            path = "/v1.0/robot/groupMessages/recall"
            payload["openConversationId"] = self.conversation_id
        result = await self.client._call("POST", path, payload)
        if (not isinstance(result, Mapping) or result.get("failedResult")
                or self.process_query_key not in result.get("successResult", [])):
            raise AiCardError("DingTalk did not confirm card recall.")

    async def progress(self, content: str) -> None:
        """Replace temporary commentary through the non-streaming text field."""
        if self.inputting:
            return
        await self.client._set_flow_status(
            self.out_track_id, flow_status="2", content="",
            static_content=normalize_for_card(content), update_by_key=True,
        )

    async def update(self, content: str) -> None:
        normalized = normalize_for_card(content)
        if not self.inputting:
            await self.client._set_flow_status(
                self.out_track_id,
                flow_status="2",
                content=normalized,
                update_by_key=False,
            )
            self.inputting = True
        await self.client._streaming_update(
            self.out_track_id,
            content=normalized,
            finalize=False,
            is_error=False,
        )

    async def finish(self, content: str) -> None:
        normalized = normalize_for_card(content)
        if not self.inputting:
            await self.client._set_flow_status(
                self.out_track_id,
                flow_status="2",
                content=normalized,
                update_by_key=False,
            )
            self.inputting = True
        await self.client._streaming_update(
            self.out_track_id,
            content=normalized,
            finalize=True,
            is_error=False,
        )
        await asyncio.sleep(AI_CARD_FRAME_GAP_SECONDS)
        await self.client._set_flow_status(
            self.out_track_id,
            flow_status="3",
            content=normalized,
            update_by_key=True,
        )
        asyncio.create_task(self.client._repair(self.out_track_id, normalized))

    async def fail(self, content: str) -> None:
        """Finalize a visible failure response instead of collapsing the card."""
        normalized = normalize_for_card(content)
        await self.client._streaming_update(
            self.out_track_id,
            content=normalized,
            finalize=True,
            is_error=False,
        )
        await self.client._set_flow_status(
            self.out_track_id,
            flow_status="3",
            content=normalized,
            update_by_key=True,
        )


class DingTalkAiCardClient:
    """Deliver the compatible streaming AI card as the application robot."""

    def __init__(
        self,
        dingtalk_client: Any,
        *,
        template_id: str,
        api_base: str = "https://api.dingtalk.com",
        request_timeout_seconds: float = 15.0,
        on_operation: Callable[[dict], None] | None = None,
        rate_limiter: CardRateLimiter | None = None,
    ) -> None:
        self.dingtalk_client = dingtalk_client
        self.template_id = resolve_template_id(template_id)
        self.api_base = api_base.rstrip("/")
        self.request_timeout_seconds = request_timeout_seconds
        self.on_operation = on_operation
        self.rate_limiter = rate_limiter or CardRateLimiter()

    async def start(self, incoming: Any, *, out_track_id: str | None = None,
                    initial_markdown: str | None = None,
                    mention_targets: dict[str, str] | None = None) -> AiCardSession:
        if not self.template_id:
            raise AiCardError("No DingTalk AI-card template is configured.")
        out_track_id = out_track_id or "customer360_" + str(uuid.uuid4())
        conversation_type = str(incoming.conversation_type or "")
        if mention_targets and conversation_type != "2":
            raise AiCardError("Mentions require a group card.")
        payload: dict[str, object] = {
            "cardTemplateId": self.template_id,
            "outTrackId": out_track_id,
            "cardData": {"cardParamMap": {"config": '{"autoLayout":true}'}},
            "callbackType": "STREAM",
            "imGroupOpenSpaceModel": {"supportForward": True},
            "imRobotOpenSpaceModel": {"supportForward": True},
            "userIdType": 1,
        }
        if initial_markdown is not None:
            if not initial_markdown.strip():
                raise AiCardError("Cannot deliver an empty completed card.")
            payload["cardData"] = {"cardParamMap": _card_content_params("3", "", initial_markdown)}
        robot_code = str(self.dingtalk_client.credential.client_id)
        if conversation_type == "2":
            conversation_id = str(incoming.conversation_id or "")
            if not conversation_id:
                raise AiCardError("Group AI-card delivery is missing a conversation ID.")
            payload.update(
                {
                    "openSpaceId": "dtv1.card//IM_GROUP." + conversation_id,
                    "imGroupOpenDeliverModel": {"robotCode": robot_code,
                        **({"atUserIds": mention_targets} if mention_targets else {})},
                }
            )
        elif conversation_type == "1":
            staff_id = str(incoming.sender_staff_id or "")
            if not staff_id:
                raise AiCardError("Direct AI-card delivery is missing a staff ID.")
            payload.update(
                {
                    "openSpaceId": "dtv1.card//IM_ROBOT." + staff_id,
                    "imRobotOpenDeliverModel": {
                        "spaceType": "IM_ROBOT",
                        "robotCode": robot_code,
                        "extension": {"dynamicSummary": "true"},
                    },
                }
            )
        else:
            raise AiCardError(f"Unsupported DingTalk conversation type: {conversation_type}")

        result = await self._call(
            "POST", "/v1.0/card/instances/createAndDeliver", payload, check_result=True
        )
        body = result.get("result", {}) if isinstance(result, Mapping) else {}
        rows = body.get("deliverResults", []) if isinstance(body, Mapping) else []
        keys = [row.get("carrierId") for row in rows
                if isinstance(row, Mapping) and row.get("success") is True and row.get("carrierId")]
        return AiCardSession(client=self, out_track_id=out_track_id,
                             process_query_key=keys[0] if len(keys) == 1 else None,
                             conversation_id=str(incoming.conversation_id) if conversation_type == "2" else None)

    async def _streaming_update(
        self,
        out_track_id: str,
        *,
        content: str,
        finalize: bool,
        is_error: bool,
    ) -> None:
        await self._call(
            "PUT",
            "/v1.0/card/streaming",
            {
                "outTrackId": out_track_id,
                "guid": str(uuid.uuid4()),
                "key": "msgContent",
                "content": content,
                "isFull": True,
                "isFinalize": finalize,
                "isError": is_error,
            },
        )

    async def _set_flow_status(
        self,
        out_track_id: str,
        *,
        flow_status: str,
        content: str,
        update_by_key: bool,
        static_content: str = "",
    ) -> None:
        payload: dict[str, object] = {
            "outTrackId": out_track_id,
            "cardData": {
                "cardParamMap": _card_content_params(flow_status, content, static_content),
            },
        }
        if update_by_key:
            payload["cardUpdateOptions"] = {"updateCardDataByKey": True}
        await self._call("PUT", "/v1.0/card/instances", payload)

    async def _repair(self, out_track_id: str, content: str) -> None:
        await asyncio.sleep(AI_CARD_REPAIR_DELAY_SECONDS)
        try:
            await self._set_flow_status(
                out_track_id,
                flow_status="3",
                content=content,
                update_by_key=True,
            )
        except Exception:
            LOGGER.debug("DingTalk AI-card repair update failed", exc_info=True)

    async def update_status(self, out_track_id: str, markdown: str) -> None:
        """Replace a complete business-status snapshot and require API acceptance."""
        result = await self._call("PUT", "/v1.0/card/instances", {
            "outTrackId": out_track_id,
            "cardData": {"cardParamMap": _card_content_params("3", "", markdown)},
            "cardUpdateOptions": {"updateCardDataByKey": True},
        })
        if not isinstance(result, Mapping) or result.get("success") is not True or result.get("result") is not True:
            raise AiCardError("DingTalk did not confirm the status-card update.")

    async def _call(
        self,
        method: str,
        path: str,
        payload: Mapping[str, object],
        *,
        check_result: bool = False,
    ) -> object:
        started = time.perf_counter()
        status = "succeeded"
        error_type = None
        attempts = 0
        try:
            while True:
                await self.rate_limiter.acquire()
                attempts += 1
                try:
                    return await asyncio.to_thread(
                        self._call_sync, method, path, payload, check_result,
                    )
                except CardNotSentError:
                    if attempts >= 3:
                        raise
                    await asyncio.sleep(2 ** attempts)
                except CardRateLimitError as error:
                    # Retry only explicit rejections, preserving the payload/guid.
                    # Timeouts have unknown remote outcomes and are not replayed.
                    self.rate_limiter.defer(error.retry_after)
                    if attempts >= 3 or error.retry_after > 30:
                        raise
        except asyncio.CancelledError:
            status = "cancelled"
            error_type = "CancelledError"
            raise
        except Exception as error:
            status = "failed"
            error_type = type(error).__name__
            raise
        finally:
            if self.on_operation is not None:
                try:
                    params = payload.get("cardData", {}).get("cardParamMap", {})
                    self.on_operation({
                        "method": method,
                        "path": path,
                        "flow_status": params.get("flowStatus"),
                        "finalize": payload.get("isFinalize", False),
                        "duration_ms": round((time.perf_counter() - started) * 1000),
                        "status": status,
                        "error_type": error_type,
                        "attempts": attempts,
                    })
                except Exception:
                    LOGGER.warning("Unable to record card operation timing", exc_info=True)

    def _call_sync(
        self,
        method: str,
        path: str,
        payload: Mapping[str, object],
        check_result: bool,
    ) -> object:
        token = self.dingtalk_client.get_access_token()
        if not token:
            raise AiCardError("DingTalk did not return an application access token.")
        request = urllib.request.Request(
            self.api_base + path,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            method=method,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "x-acs-dingtalk-access-token": token,
            },
        )
        try:
            with urllib.request.urlopen(
                request, timeout=self.request_timeout_seconds
            ) as response:
                raw = response.read(1 << 20).decode("utf-8", errors="replace")
        except urllib.error.HTTPError as error:
            detail = error.read(4096).decode("utf-8", errors="replace")
            try:
                body = json.loads(detail)
            except json.JSONDecodeError:
                body = {}
            code = str(body.get("code", "")) if isinstance(body, dict) else ""
            if error.code == 429 or (error.code == 403 and "QpsLimit" in code):
                try:
                    retry_after = float(error.headers.get("Retry-After", "2"))
                except (TypeError, ValueError):
                    retry_after = 2.0
                if not math.isfinite(retry_after) or retry_after < 0:
                    retry_after = 2.0
                raise CardRateLimitError(retry_after) from error
            raise AiCardError(
                f"DingTalk card API {method} {path} returned HTTP {error.code}."
            ) from error
        except urllib.error.URLError as error:
            if isinstance(error.reason, (socket.gaierror, ConnectionRefusedError)):
                raise CardNotSentError("DingTalk connection could not be established; request was not sent.") from error
            raise AiCardError(
                f"DingTalk card API {method} {path} could not be reached."
            ) from error
        try:
            result: object = json.loads(raw) if raw else {}
        except json.JSONDecodeError as error:
            raise AiCardError("DingTalk card API returned invalid JSON.") from error
        if check_result and _contains_delivery_failure(result):
            raise AiCardError("DingTalk rejected the AI-card delivery target.")
        if check_result and path == "/v1.0/card/instances/createAndDeliver":
            body = result.get("result") if isinstance(result, Mapping) else None
            rows = body.get("deliverResults") if isinstance(body, Mapping) else None
            if (not isinstance(result, Mapping) or result.get("success") is not True or not isinstance(rows, list)
                    or len(rows) != 1 or not isinstance(rows[0], Mapping)
                    or rows[0].get("success") is not True or not rows[0].get("carrierId")):
                raise AiCardError("DingTalk did not provide an explicit destination delivery receipt; outcome is unconfirmed.")
        return result


def _contains_delivery_failure(value: object) -> bool:
    if isinstance(value, Mapping):
        if value.get("success") is False:
            return True
        return any(_contains_delivery_failure(item) for item in value.values())
    if isinstance(value, list):
        return any(_contains_delivery_failure(item) for item in value)
    return False


def _card_content_params(
    flow_status: str, content: str, static_content: str = "",
) -> dict[str, str]:
    return {
        "flowStatus": flow_status,
        "msgContent": content,
        "staticMsgContent": static_content,
        "sys_full_json_obj": json.dumps({
            "order": ["staticMsgContent"] if static_content else ["msgContent"],
        }),
        "config": '{"autoLayout":true}',
    }

_TABLE_DIVIDER = re.compile(r"^\s*\|?\s*:?-+:?\s*(\|?\s*:?-+:?\s*)+\|?\s*$")
_TABLE_ROW = re.compile(r"^\s*\|?.*\|.*\|?\s*$")
_BLOCK_START = re.compile(
    r"^(\s{0,3}(?:[-*+]|\d+[.)])[ ])|(\s{0,3}\|)|(\s{0,3}#{1,6}\s)|"
    r"(\s{0,3}(?:[-*_])\s*(?:[-*_])\s*(?:[-*_]))"
)
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_QUOTE = re.compile(r"^\s{0,3}>\s?")


def normalize_for_card(content: str) -> str:
    return _fix_newlines(_ensure_table_blank_lines(_normalize_line_endings(content)))


def _normalize_line_endings(content: str) -> str:
    return content.replace("\r\n", "\n").replace("\r", "\n")


def _code_lines(lines: list[str]) -> set[int]:
    """Include both fence boundaries; shorter or different fences are code."""
    result: set[int] = set()
    opening = ""
    for index, line in enumerate(lines):
        match = _FENCE.match(line)
        if opening:
            result.add(index)
            if (match and match[1][0] == opening[0]
                    and len(match[1]) >= len(opening) and not match[2].strip()):
                opening = ""
        elif match and not (match[1][0] == "`" and "`" in match[2]):
            opening = match[1]
            result.add(index)
    return result


def _ensure_table_blank_lines(content: str) -> str:
    lines = content.split("\n")
    code_lines = _code_lines(lines)
    output: list[str] = []
    for index, line in enumerate(lines):
        following = lines[index + 1] if index + 1 < len(lines) else ""
        if (
            index > 0
            and index not in code_lines
            and _TABLE_ROW.match(line)
            and "|" in following
            and _TABLE_DIVIDER.match(following)
            and lines[index - 1].strip()
            and not _TABLE_ROW.match(lines[index - 1])
        ):
            output.append("")
        output.append(line)
    return "\n".join(output)


def _fix_newlines(content: str) -> str:
    merged: list[str] = []
    pending_quote: list[str] = []
    lines = content.split("\n")
    code_lines = _code_lines(lines)

    def flush_quote() -> None:
        if pending_quote:
            merged.append("<br>".join(pending_quote))
            pending_quote.clear()

    for index, line in enumerate(lines):
        if index in code_lines:
            flush_quote()
            merged.append(line)
            continue
        if _QUOTE.match(line):
            pending_quote.append(line if not pending_quote else _QUOTE.sub("", line))
        else:
            flush_quote()
            merged.append(line)
    flush_quote()

    output: list[str] = []
    code_lines = _code_lines(merged)
    for index, line in enumerate(merged):
        output.append(line)
        if index < len(merged) - 1:
            following = merged[index + 1]
            keep_newline = (
                index in code_lines
                or index + 1 in code_lines
                or not line
                or not following
                or bool(_BLOCK_START.match(following))
            )
            output.append("\n" if keep_newline else "<br>")
    return "".join(output)
