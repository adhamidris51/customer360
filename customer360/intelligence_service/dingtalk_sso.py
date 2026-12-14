from __future__ import annotations

from dataclasses import dataclass
import json
import hashlib
import secrets
import threading
import time
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .models import DingTalkIdentity


class DingTalkSsoError(RuntimeError):
    pass


@dataclass(frozen=True)
class _AppToken:
    value: str
    expires_at: float


class DingTalkSsoClient:
    """Exchange a DingTalk in-app auth code for an immutable staff identity."""

    def __init__(
        self,
        *,
        corp_id: str,
        app_key: str,
        app_secret: str,
        opener: Callable[..., object] = urlopen,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.corp_id = corp_id.strip()
        self.app_key = app_key.strip()
        self._app_secret = app_secret.strip()
        self._opener = opener
        self._clock = clock
        self._token: _AppToken | None = None
        self._lock = threading.Lock()
        self._ticket_lock = threading.Lock()
        self._ticket: _AppToken | None = None
        if not self.corp_id or not self.app_key or not self._app_secret:
            raise ValueError("DingTalk SSO credentials must not be empty.")

    def exchange_code(self, code: str) -> DingTalkIdentity:
        auth_code = str(code).strip()
        if not auth_code:
            raise DingTalkSsoError("DingTalk did not provide an authorization code.")
        token = self._access_token()
        payload = self._request_json(
            "https://oapi.dingtalk.com/topapi/v2/user/getuserinfo?"
            + urlencode({"access_token": token}),
            method="POST",
            body={"code": auth_code},
        )
        self._require_success(payload, "DingTalk user authentication failed")
        result = payload.get("result")
        if not isinstance(result, dict):
            raise DingTalkSsoError("DingTalk returned no authenticated user.")
        staff_id = str(result.get("userid") or result.get("userId") or "").strip()
        if not staff_id:
            raise DingTalkSsoError("DingTalk returned no staff ID.")
        display_name = str(result.get("name") or "").strip() or None
        return DingTalkIdentity(
            corp_id=self.corp_id,
            staff_id=staff_id,
            display_name=display_name,
        )

    def employee(self, staff_id: str) -> DingTalkIdentity:
        """Verify a picker-selected employee using this application's corporation."""
        staff_id = staff_id.strip()
        if not staff_id:
            raise DingTalkSsoError("Choose an employee first.")
        payload = self._request_json(
            "https://oapi.dingtalk.com/topapi/v2/user/get?"
            + urlencode({"access_token": self._access_token()}),
            method="POST", body={"userid": staff_id},
        )
        self._require_success(payload, "DingTalk could not verify this employee")
        result = payload.get("result") or {}
        if not isinstance(result, dict) or result.get("userid") != staff_id or not result.get("name"):
            raise DingTalkSsoError("DingTalk returned an unexpected employee identity.")
        return DingTalkIdentity(corp_id=self.corp_id, staff_id=staff_id,
                                display_name=result["name"])

    def _access_token(self) -> str:
        now = self._clock()
        with self._lock:
            if self._token is not None and self._token.expires_at > now + 60:
                return self._token.value
            payload = self._request_json(
                "https://oapi.dingtalk.com/gettoken?"
                + urlencode({"appkey": self.app_key, "appsecret": self._app_secret}),
                method="GET",
            )
            self._require_success(payload, "DingTalk application authentication failed")
            value = str(payload.get("access_token") or "").strip()
            if not value:
                raise DingTalkSsoError("DingTalk returned no application token.")
            expires_in = max(120, int(payload.get("expires_in") or 7200))
            self._token = _AppToken(value, now + expires_in)
            return value

    def jsapi_config(self, url: str) -> dict[str, object]:
        token = self._access_token()
        with self._ticket_lock:
            if self._ticket is None or self._ticket.expires_at <= self._clock() + 60:
                payload = self._request_json(
                    "https://oapi.dingtalk.com/get_jsapi_ticket?"
                    + urlencode({"access_token": token, "type": "jsapi"}),
                    method="GET",
                )
                self._require_success(payload, "DingTalk JSAPI authorization failed")
                ticket = str(payload.get("ticket") or "")
                if not ticket:
                    raise DingTalkSsoError("DingTalk returned no JSAPI ticket.")
                self._ticket = _AppToken(
                    ticket, self._clock() + int(payload.get("expires_in") or 7200)
                )
            ticket = self._ticket.value
        nonce = secrets.token_hex(16)
        timestamp = str(int(self._clock()))
        plain = (
            f"jsapi_ticket={ticket}&noncestr={nonce}&timestamp={timestamp}&url={url}"
        )
        return {
            "corpId": self.corp_id,
            "nonceStr": nonce,
            "timeStamp": timestamp,
            "signature": hashlib.sha1(plain.encode()).hexdigest(),
            "jsApiList": ["chooseChat", "complexChoose"],
        }

    def _request_json(
        self, url: str, *, method: str, body: dict[str, str] | None = None
    ) -> dict[str, object]:
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, separators=(",", ":")).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = Request(url, data=data, headers=headers, method=method)
        try:
            with self._opener(request, timeout=15) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except (
            HTTPError,
            URLError,
            TimeoutError,
            OSError,
            json.JSONDecodeError,
        ) as error:
            raise DingTalkSsoError(
                "DingTalk authentication service is unavailable."
            ) from error
        if not isinstance(payload, dict):
            raise DingTalkSsoError(
                "DingTalk returned an invalid authentication response."
            )
        return payload

    @staticmethod
    def _require_success(payload: dict[str, object], message: str) -> None:
        code = payload.get("errcode")
        if code not in (None, 0, "0"):
            detail = str(payload.get("errmsg") or "request rejected")[:200]
            raise DingTalkSsoError(f"{message}: {detail}")
