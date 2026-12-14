from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .dingtalk_files import FileDestination


class DingTalkApiError(RuntimeError):
    pass


class DingTalkRobotClient:
    """Application-robot Markdown delivery to a verified employee or group."""

    def __init__(
        self,
        *,
        access_token: Callable[[], str],
        robot_code: str,
        timeout_seconds: int = 30,
        opener: Callable[..., object] = urlopen,
    ) -> None:
        self._access_token = access_token
        self.robot_code = robot_code.strip()
        self.timeout_seconds = timeout_seconds
        self._opener = opener
        if not self.robot_code:
            raise ValueError("DingTalk robot code is required.")

    def send_direct_markdown(
        self, *, staff_id: str, title: str, markdown: str
    ) -> dict[str, object]:
        return self.send_markdown(destination=FileDestination('1','',staff_id),title=title,markdown=markdown)

    def send_markdown(self, *, destination: FileDestination, title: str, markdown: str) -> dict[str, object]:
        endpoint,target=destination.payload()
        recipient = destination.staff_id.strip()
        heading = title.strip()
        content = markdown.strip()
        if not heading or not content:
            raise ValueError("DingTalk recipient, title, and Markdown are required.")
        token = str(self._access_token() or "").strip()
        if not token:
            raise DingTalkApiError("DingTalk did not issue an application access token.")
        body = json.dumps(
            {
                "robotCode": self.robot_code,
                **target,
                "msgKey": "sampleMarkdown",
                "msgParam": json.dumps(
                    {"title": heading, "text": content},
                    ensure_ascii=False,
                    separators=(",", ":"),
                ),
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        request = Request(
            "https://api.dingtalk.com"+endpoint,
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "x-acs-dingtalk-access-token": token,
            },
        )
        try:
            with self._opener(request, timeout=self.timeout_seconds) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except HTTPError as error:
            raise DingTalkApiError(
                f"DingTalk robot request failed with HTTP {error.code}."
            ) from error
        except (URLError, TimeoutError, OSError) as error:
            raise DingTalkApiError("DingTalk robot request could not be delivered.") from error
        except (UnicodeError, json.JSONDecodeError) as error:
            raise DingTalkApiError("DingTalk returned an invalid robot response.") from error
        if not isinstance(payload, Mapping):
            raise DingTalkApiError("DingTalk returned an invalid robot response.")
        invalid = payload.get("invalidStaffIdList") or []
        controlled = payload.get("flowControlledStaffIdList") or []
        if recipient in invalid:
            raise DingTalkApiError("DingTalk rejected the notification recipient.")
        if recipient in controlled:
            raise DingTalkApiError("DingTalk rate-limited the notification recipient.")
        if not payload.get("processQueryKey"):
            raise DingTalkApiError("DingTalk did not accept the robot message.")
        return dict(payload)
