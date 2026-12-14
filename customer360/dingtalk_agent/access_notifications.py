from __future__ import annotations

import asyncio
import logging

from .dingtalk_api import DingTalkRobotClient
from .intelligence_client import AccessNotification, IntelligenceClient


LOGGER = logging.getLogger(__name__)


class AccessNotificationWorker:
    """Deliver access lifecycle messages through the application robot identity."""

    def __init__(
        self,
        *,
        intelligence: IntelligenceClient,
        robot: DingTalkRobotClient,
        min_notification_id: int = 1,
        poll_seconds: int = 5,
        batch_size: int = 20,
        support_contact_name: str = "Customer360 support",
        support_contact_url: str | None = None,
    ) -> None:
        if min_notification_id < 1:
            raise ValueError("Notification minimum ID must be positive.")
        if not 1 <= batch_size <= 100:
            raise ValueError("Notification batch size must be between 1 and 100.")
        self.intelligence = intelligence
        self.robot = robot
        self.min_notification_id = min_notification_id
        self.poll_seconds = poll_seconds
        self.batch_size = batch_size
        self.support_contact_name = support_contact_name
        self.support_contact_url = support_contact_url

    async def deliver_once(self) -> int:
        notifications = await asyncio.to_thread(
            self.intelligence.access_notifications,
            min_notification_id=self.min_notification_id,
            limit=self.batch_size,
        )
        delivered = 0
        for notification in notifications:
            title, markdown = self._message(notification)
            try:
                await asyncio.to_thread(
                    self.robot.send_direct_markdown,
                    staff_id=notification.staff_id,
                    title=title,
                    markdown=markdown,
                )
            except Exception as error:
                LOGGER.exception(
                    "Unable to deliver access notification %d",
                    notification.notification_id,
                )
                try:
                    await asyncio.to_thread(
                        self.intelligence.record_access_notification_delivery,
                        notification.notification_id,
                        delivered=False,
                        error=_safe_error(error),
                    )
                except Exception:
                    LOGGER.exception(
                        "Unable to record failed access notification %d",
                        notification.notification_id,
                    )
                continue
            await asyncio.to_thread(
                self.intelligence.record_access_notification_delivery,
                notification.notification_id,
                delivered=True,
            )
            delivered += 1
            LOGGER.info(
                "Delivered access notification %d through the robot identity",
                notification.notification_id,
            )
        return delivered

    async def run(self) -> None:
        LOGGER.info(
            "Access notification worker is ready from notification ID %d",
            self.min_notification_id,
        )
        while True:
            try:
                delivered = await self.deliver_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.exception("Unable to poll the access notification outbox")
                delivered = 0
            await asyncio.sleep(0 if delivered >= self.batch_size else self.poll_seconds)

    def _message(self, notification: AccessNotification) -> tuple[str, str]:
        if notification.event_type == "access_reports_ready":
            contact = "@" + self.support_contact_name.lstrip("@")
            if self.support_contact_url:
                contact = f"[{contact}]({self.support_contact_url})"
            return (
                "Welcome to Customer360",
                "Report delivery is enabled. Chat is disabled. "
                f"For any inquiries please contact {contact}.",
            )
        if notification.event_type == "access_ready":
            return (
                "Welcome to Customer360",
                "Your Customer360 access has been approved and is now active.\n\n"
                "Reply directly in this chat to ask about an authorized customer, "
                "prepare a call, or review available customer intelligence.\n\n"
                "The bot automatically applies your approved role and data scope.",
            )
        markdown = notification.message.strip()
        if notification.action_url:
            markdown += (
                f"\n\n[Open Customer360 access]({notification.action_url})"
            )
        return notification.title.strip(), markdown


def _safe_error(error: Exception) -> str:
    text = " ".join(str(error).split())
    return (text or error.__class__.__name__)[:1_000]
