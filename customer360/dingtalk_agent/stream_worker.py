from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol

from .ai_card import AiCardSession, CardRateLimiter, DingTalkAiCardClient
from .card_stream import CardStream, ReplyCards
from .access_notifications import AccessNotificationWorker
from .codex_app_server import CodexAppServer
from .codex_runner import CodexRunError, CodexRunner
from .config import AgentSettings
from .dingtalk_api import DingTalkRobotClient
from .dingtalk_files import DingTalkFileClient, FileDestination
from .file_service import FileRequest, FileService, IncomingAttachment, parse_message
from .intelligence_client import (
    AccessResolution,
    IntelligenceClient,
    IntelligenceClientError,
    RetrievalAccess,
)
from .models import StructuredReply
from .state import EventState


LOGGER = logging.getLogger(__name__)
CardSender = Callable[[StructuredReply], Awaitable[None]]
CardObserver = Callable[[dict], None]
CardStarter = Callable[[CardObserver], Awaitable[AiCardSession]]


def _failure_reply(error: Exception, settings: AgentSettings) -> StructuredReply:
    # Use the upstream classification; never expose raw diagnostic text to staff.
    code = (error.code or "").casefold() if isinstance(error, CodexRunError) else ""
    if code == "usagelimitexceeded":
        message = "Customer360 has reached its AI service usage limit and can't answer right now."
    elif code == "unauthorized":
        message = "Customer360 can't connect to its AI service. Administrator action is needed."
    else:
        message = "I couldn't complete that request. Please try again shortly."
    contact = settings.support_contact_name
    if settings.support_contact_url:
        contact = f"[{contact}]({settings.support_contact_url})"
    return StructuredReply("Request failed", f"{message}\n\nPlease reach out to {contact} for help.")


class StreamingCard(Protocol):
    async def progress(self, content: str) -> None: ...

    async def update(self, content: str) -> None: ...

    async def finish(self, content: str) -> None: ...

    async def fail(self, content: str) -> None: ...


@dataclass(frozen=True)
class StreamEnvelope:
    message_id: str
    conversation_id: str
    conversation_type: str
    sender_id: str
    sender_staff_id: str
    content: str
    attachments: tuple[IncomingAttachment, ...] = ()
    quoted_content: str = ""
    sender_name: str = ""
    message_created_at_ms: int | None = None
    handler_received_at_ms: int | None = None
    handler_received_clock: float | None = None
    background_event: dict | None = None

    def incoming_timing(self, processing_clock: float) -> dict:
        source_delay = (
            self.handler_received_at_ms - self.message_created_at_ms
            if self.handler_received_at_ms is not None and self.message_created_at_ms is not None
            else None
        )
        return {
            "message_created_at_ms": self.message_created_at_ms,
            "handler_received_at_ms": self.handler_received_at_ms,
            "source_to_handler_ms": source_delay,
            "source_clock_ahead": source_delay is not None and source_delay < 0,
            "handler_to_processing_ms": (
                round((processing_clock - self.handler_received_clock) * 1000)
                if self.handler_received_clock is not None else None
            ),
        }


@dataclass(frozen=True)
class AuthorizationDecision:
    allowed: bool
    status: str
    access: RetrievalAccess | None = None
    message: str = ""


class DatabaseAuthorizer:
    """Resolve direct users and trusted groups through the intelligence service."""

    def __init__(
        self,
        *,
        intelligence: IntelligenceClient,
        corp_id: str,
        access_url: str,
    ) -> None:
        self.intelligence = intelligence
        self.corp_id = corp_id
        self.access_url = access_url

    async def authorize(self, event: StreamEnvelope, *, check_chat: bool = True) -> AuthorizationDecision:
        if event.conversation_type == "2":
            sender = None
            if event.background_event is None:
                if not event.sender_staff_id.strip():
                    return AuthorizationDecision(False, "identity_missing", message="DingTalk did not provide an employee identity for this request.")
                sender = await asyncio.to_thread(
                    self.intelligence.resolve_dingtalk_access, corp_id=self.corp_id,
                    staff_id=event.sender_staff_id, display_name=event.sender_name or None)
                if check_chat and not sender.chat_enabled:
                    return self._reports_only()
            try:
                access = await asyncio.to_thread(
                    self.intelligence.issue_group_access, self.corp_id, event.conversation_id)
            except IntelligenceClientError as error:
                if "group_reports_only:" in str(error):
                    return AuthorizationDecision(False, "group_reports_only", message="This group receives Customer360 reports only. Interactive questions are not enabled here.")
                return AuthorizationDecision(False, "group_not_approved", message=(
                    "This group is not approved or its access could not be verified. "
                    "Contact the Customer360 administrator."))
            from dataclasses import replace
            access = replace(access, permissions=sender.access.permissions
                             if sender is not None and sender.access is not None else frozenset())
            return AuthorizationDecision(True, "active", access=access)
        if event.conversation_type != "1":
            return AuthorizationDecision(
                False,
                "unsupported_conversation",
                message="Customer360 is available in direct chats and approved groups only.",
            )
        staff_id = event.sender_staff_id.strip()
        if not staff_id:
            return AuthorizationDecision(
                False,
                "identity_missing",
                message="DingTalk did not provide an employee identity for this request.",
            )
        resolution = await asyncio.to_thread(
            self.intelligence.resolve_dingtalk_access,
            corp_id=self.corp_id,
            staff_id=staff_id,
            display_name=event.sender_name or None,
        )
        if check_chat and not resolution.chat_enabled and event.background_event is None:
            return self._reports_only()
        if resolution.status == "active" and resolution.access is not None:
            return AuthorizationDecision(True, "active", access=resolution.access)
        return AuthorizationDecision(
            False,
            resolution.status,
            message=self._access_message(resolution),
        )

    @staticmethod
    def _reports_only() -> AuthorizationDecision:
        return AuthorizationDecision(False, "reports_only", message=(
            "Your Customer360 account currently receives reports and recommendations only. "
            "Interactive chat is not enabled for your account. "
            "Please contact your Customer360 administrator if you need assistance."))

    def _access_message(self, resolution: AccessResolution) -> str:
        link = f"[Open the Customer360 access form]({self.access_url})"
        if resolution.status == "pending":
            return "Your Customer360 access request is pending approval. " + link
        if resolution.status == "suspended":
            return "Your Customer360 access is suspended. Contact the Customer360 administrator."
        if resolution.status == "expired":
            return "Your Customer360 access has expired. Contact the Customer360 administrator."
        return "You do not currently have access to Customer360. " + link


class MinuteRateLimiter:
    def __init__(self, limit: int) -> None:
        self.limit = limit
        self._events: dict[str, deque[float]] = defaultdict(deque)

    def accept(self, identity: str, *, now: float | None = None) -> bool:
        timestamp = time.monotonic() if now is None else now
        events = self._events[identity]
        while events and events[0] <= timestamp - 60:
            events.popleft()
        if len(events) >= self.limit:
            return False
        events.append(timestamp)
        return True


class StreamMessageProcessor:
    def __init__(
        self,
        *,
        settings: AgentSettings,
        state: EventState,
        codex: CodexAppServer,
        authorizer: DatabaseAuthorizer,
    ) -> None:
        self.settings = settings
        self.state = state
        self.codex = codex
        self.authorizer = authorizer
        self.rate_limiter = MinuteRateLimiter(settings.user_rate_limit_per_minute)
        self._active_audit_turns: dict[str, str] = {}

    async def process(
        self,
        event: StreamEnvelope,
        *,
        send_card: CardSender,
        begin_stream: CardStarter | None = None,
    ) -> str:
        streaming_card: StreamingCard | None = None
        card_stream: CardStream | None = None
        reply_cards: ReplyCards | None = None
        audit_turn_id: str | None = None
        started_clock = time.perf_counter()
        first_response_ms: int | None = None
        milestones: set[str] = set()

        def record_card(kind: str, payload: dict) -> None:
            self._record_runtime_event(audit_turn_id, kind, {
                **payload,
                "elapsed_ms": round((time.perf_counter() - started_clock) * 1000),
                "reader_receipt_confirmed": False,
            })

        def milestone(name: str) -> None:
            if name not in milestones:
                milestones.add(name)
                record_card("dingtalk/" + name, {})

        def on_delta(content: str) -> None:
            if content:
                milestone("firstAnswerReceived")
                if card_stream is not None:
                    card_stream.answer(content)

        def on_progress(content: str) -> None:
            if content:
                milestone("firstProgressReceived")
                if card_stream is not None:
                    card_stream.progress(content)

        if not event.message_id or not event.conversation_id:
            return "invalid"
        authorization = await self.authorizer.authorize(event)
        decision = (
            authorization
            if isinstance(authorization, AuthorizationDecision)
            else AuthorizationDecision(bool(authorization), "legacy")
        )
        if not decision.allowed:
            if event.background_event is not None:
                return "unauthorized"
            LOGGER.warning("Rejected an unauthorized DingTalk bot request")
            await send_card(
                StructuredReply(
                    "Customer360 reports" if decision.status == "reports_only" else "Access restricted",
                    decision.message
                    or (
                        "You do not currently have access to Customer360. Contact your "
                        "manager or the Customer360 administrator to request access."
                    ),
                )
            )
            return "unauthorized"
        if not self.state.claim(event.message_id):
            return "duplicate"

        try:
            identity = event.sender_staff_id or event.sender_id
            conversation_key = _conversation_key(event, decision.access)
            self.codex.refresh(conversation_id=conversation_key)
            request = event.content if event.background_event is not None else _request_text(event.content, self.settings.triggers)
            if event.attachments and not event.content.strip():
                request = "Please review the attached material."
            file_request = FileRequest(event.message_id, FileDestination(
                event.conversation_type, event.conversation_id, event.sender_staff_id), event.attachments,
                report_run_id=(event.background_event or {}).get("run_id"))
            if request.casefold() in {"/new", "/reset", "/clear"}:
                audit_turn_id = await self._start_usage_audit(event, decision, request)
                await self.codex.reset(conversation_id=conversation_key)
                await send_card(
                    StructuredReply(
                        "New session",
                        "Context was cleared. Your next message starts a fresh session.",
                    )
                )
                self.state.complete(event.message_id)
                await self._complete_usage_audit(
                    audit_turn_id,
                    status="reset",
                    response=StructuredReply(
                        "New session",
                        "Context was cleared. Your next message starts a fresh session.",
                    ),
                    started_clock=started_clock,
                    first_response_ms=round((time.perf_counter() - started_clock) * 1000),
                )
                return "reset"

            if event.background_event is None and not self.rate_limiter.accept(identity):
                audit_turn_id = await self._start_usage_audit(event, decision, request)
                rate_reply = StructuredReply(
                    "Please slow down",
                    "The current limit is five requests per minute per employee. "
                    "Try again shortly.",
                )
                await send_card(
                    rate_reply
                )
                self.state.complete(event.message_id)
                await self._complete_usage_audit(
                    audit_turn_id,
                    status="rate_limited",
                    response=rate_reply,
                    started_clock=started_clock,
                    first_response_ms=round((time.perf_counter() - started_clock) * 1000),
                )
                return "rate_limited"

            steer_if_active = getattr(self.codex, "steer_if_active", None)
            # Attachment messages start their own serialized turn: download/vision
            # preparation must not race an active turn finishing or deleting group scratch.
            if event.background_event is None and decision.access is not None and callable(steer_if_active) and not event.attachments:
                active_audit_turn_id = self._active_audit_turns.get(conversation_key)
                steered = await steer_if_active(
                    conversation_id=conversation_key,
                    request=request,
                    requester_key=identity,
                    scoped_access=decision.access,
                    file_request=file_request,
                )
                if steered:
                    await self._append_usage_message(
                        active_audit_turn_id,
                        event=event,
                        request=request,
                    )
                    self.state.complete(event.message_id)
                    LOGGER.info(
                        "Accepted one DingTalk follow-up into the active Codex turn"
                    )
                    return "steered"

            audit_turn_id = await self._start_usage_audit(event, decision, request)
            if audit_turn_id:
                self._active_audit_turns[conversation_key] = audit_turn_id
            if event.handler_received_at_ms is not None:
                record_card("dingtalk/incomingTiming", event.incoming_timing(started_clock))

            # Human requests get an immediate loading card. Autonomous outcomes are
            # delivered only after an actual answer exists; no empty waiting card.
            if begin_stream is not None and event.background_event is None:
                try:
                    streaming_card = await begin_stream(
                        lambda payload: record_card("dingtalk/cardOperation", payload)
                    )
                    milestone("cardReady")
                    first_response_ms = round(
                        (time.perf_counter() - started_clock) * 1000
                    )
                    if getattr(self.codex, "supports_message_events", False):
                        async def create_followup_card():
                            return await begin_stream(
                                lambda payload: record_card("dingtalk/cardOperation", payload))
                        reply_cards = ReplyCards(streaming_card, create_followup_card,
                            lambda phase: milestone("first" + phase.title() + "Delivered"))
                        streaming_card = reply_cards
                    else:
                        card_stream = CardStream(
                            streaming_card.update,
                            lambda phase: milestone("first" + phase.title() + "Delivered"),
                            progress=streaming_card.progress,
                        )
                except Exception:
                    LOGGER.exception(
                        "Unable to start DingTalk AI card; final delivery will retry"
                    )

            async def refresh_access() -> RetrievalAccess:
                # Renew the already admitted turn's data access. The chat switch
                # blocks new requests; suspension/scope checks still apply here.
                renewed = (await self.authorizer.authorize(event, check_chat=False)
                           if isinstance(self.authorizer, DatabaseAuthorizer)
                           else await self.authorizer.authorize(event))
                if not renewed.allowed or renewed.access is None:
                    raise IntelligenceClientError(
                        "Customer360 access is no longer available for this request."
                    )
                return renewed.access

            if decision.access is not None and isinstance(self.authorizer, DatabaseAuthorizer):
                from .runtime_workspace import RuntimeWorkspace

                root = RuntimeWorkspace(self.settings.runtime_dir).for_access(decision.access).cwd
                from .automation_followup import followup_context, followup_prompt

                received_context = await followup_context(
                    client=self.authorizer.intelligence, root=root, event=event, settings=self.settings,
                )
                request = followup_prompt(received_context, request, background=event.background_event is not None)

            reply = await self.codex.answer(
                conversation_id=conversation_key,
                request=request,
                requester_key=("background:" + event.message_id) if event.background_event is not None else identity,
                prefetched_evidence=None,
                on_delta=on_delta,
                on_progress=on_progress,
                **({"on_message": reply_cards.event} if reply_cards is not None else {}),
                scoped_access=decision.access,
                refresh_access=refresh_access,
                audit_turn_id=audit_turn_id,
                file_request=file_request,
                **({"background_event": event.background_event} if event.background_event is not None else {}),
            )
            milestone("firstAnswerReceived")
            if card_stream is not None:
                await card_stream.close()
            milestone("finalDeliveryStarted")
            if streaming_card is None:
                if first_response_ms is None:
                    first_response_ms = round(
                        (time.perf_counter() - started_clock) * 1000
                    )
                await send_card(reply)
            else:
                try:
                    await streaming_card.finish(reply.markdown)
                except Exception:
                    LOGGER.exception(
                        "Unable to finalize DingTalk AI card; using fallback delivery"
                    )
                    try:
                        await streaming_card.fail("The card could not be completed.")
                    except Exception:
                        LOGGER.debug("Unable to close failed DingTalk AI card", exc_info=True)
                    await send_card(reply)
            milestone("firstAnswerDelivered")
            self._record_runtime_event(audit_turn_id, "dingtalk/replyDelivered", {
                "status": "delivery_call_succeeded", "reader_receipt_confirmed": False})
            self.state.complete(event.message_id)
            await self._complete_usage_audit(
                audit_turn_id,
                status="completed",
                response=reply,
                started_clock=started_clock,
                first_response_ms=first_response_ms,
                tokens=self._take_usage_tokens(audit_turn_id),
            )
            LOGGER.info("Completed one authorized Customer360 request")
            return "completed"
        except asyncio.CancelledError:
            self.state.fail(event.message_id)
            await self._complete_usage_audit(
                audit_turn_id, status="failed", response=None,
                started_clock=started_clock, first_response_ms=first_response_ms,
                error=CodexRunError("The worker request was cancelled.", code="request_cancelled"),
                tokens=self._take_usage_tokens(audit_turn_id),
            )
            if streaming_card is not None:
                try:
                    await streaming_card.fail("This request was stopped before an answer was delivered.")
                except Exception:
                    LOGGER.warning("Unable to finalize a cancelled request card")
            raise
        except Exception as error:
            if card_stream is not None:
                await card_stream.close()
            self.state.fail(event.message_id)
            LOGGER.exception("Customer360 request failed")
            if event.background_event is not None:
                # No scripted assistant reply when an autonomous continuation fails.
                # The durable event remains uncertain; ordinary chat stays usable.
                await self._complete_usage_audit(
                    audit_turn_id, status="failed", response=None, started_clock=started_clock,
                    first_response_ms=first_response_ms, error=error,
                    tokens=self._take_usage_tokens(audit_turn_id))
                return "failed"
            try:
                failure = _failure_reply(error, self.settings)
                if streaming_card is not None:
                    try:
                        await streaming_card.fail(
                            f"## {failure.title}\n\n{failure.markdown}"
                        )
                    except Exception:
                        LOGGER.exception(
                            "Unable to preserve failed AI card; using fallback delivery"
                        )
                        await send_card(failure)
                else:
                    await send_card(failure)
            except Exception as delivery_error:
                self._record_runtime_event(audit_turn_id, "dingtalk/replyDeliveryFailed", {
                    "error_type": type(delivery_error).__name__})
                LOGGER.exception("Unable to deliver the failure card")
            await self._complete_usage_audit(
                audit_turn_id,
                status="failed",
                response=None,
                started_clock=started_clock,
                first_response_ms=first_response_ms,
                error=error,
                tokens=self._take_usage_tokens(audit_turn_id),
            )
            return "failed"
        finally:
            if card_stream is not None:
                await card_stream.close()
            if reply_cards is not None:
                await reply_cards.close()
            if audit_turn_id:
                try:
                    conversation_key
                except UnboundLocalError:
                    pass
                else:
                    if self._active_audit_turns.get(conversation_key) == audit_turn_id:
                        self._active_audit_turns.pop(conversation_key, None)

    def _record_runtime_event(self, audit_turn_id: str | None, kind: str, payload: dict) -> None:
        record = getattr(self.codex, "record_runtime_event", None)
        if callable(record):
            try:
                record(audit_turn_id, kind, payload)
            except Exception:
                LOGGER.warning("Unable to record card runtime event", exc_info=True)

    async def _start_usage_audit(
        self,
        event: StreamEnvelope,
        decision: AuthorizationDecision,
        request: str,
    ) -> str | None:
        access = decision.access
        intelligence = getattr(self.codex, "intelligence", None)
        start = getattr(intelligence, "start_usage_turn", None)
        if access is None or not callable(start):
            return None
        audit_turn_id = "usage-" + uuid.uuid4().hex
        conversation_type = {
            "1": "direct",
            "2": "group",
        }.get(event.conversation_type, "other")
        try:
            await asyncio.to_thread(
                start,
                {
                    "audit_turn_id": audit_turn_id,
                    "principal_id": access.principal_id,
                    "corp_id": str(self.settings.dingtalk_corp_id or "unknown"),
                    "staff_id": event.sender_staff_id or event.sender_id,
                    "display_name": event.sender_name or access.display_name,
                    "role": "background" if event.background_event is not None else access.role,
                    "conversation_type": conversation_type,
                    "conversation_id": event.conversation_id,
                    "source_message_id": event.message_id,
                    "message_text": request,
                    "access_status": decision.status,
                },
            )
        except Exception:
            LOGGER.exception("Unable to start Customer360 usage audit")
            return None
        return audit_turn_id

    async def _append_usage_message(
        self,
        audit_turn_id: str | None,
        *,
        event: StreamEnvelope,
        request: str,
    ) -> None:
        intelligence = getattr(self.codex, "intelligence", None)
        append = getattr(intelligence, "append_usage_message", None)
        if not audit_turn_id or not callable(append):
            return
        try:
            await asyncio.to_thread(
                append,
                audit_turn_id,
                {
                    "source_message_id": event.message_id,
                    "message_text": request,
                    "is_steered": True,
                },
            )
        except Exception:
            LOGGER.exception("Unable to append Customer360 usage message")

    async def _complete_usage_audit(
        self,
        audit_turn_id: str | None,
        *,
        status: str,
        response: StructuredReply | None,
        started_clock: float,
        first_response_ms: int | None,
        error: Exception | None = None,
        tokens: dict[str, int] | None = None,
    ) -> None:
        intelligence = getattr(self.codex, "intelligence", None)
        complete = getattr(intelligence, "complete_usage_turn", None)
        if not audit_turn_id or not callable(complete):
            return
        payload: dict[str, object] = {
            "status": status,
            "response_title": response.title if response else None,
            "response_text": response.markdown if response else None,
            "error_code": type(error).__name__ if error else None,
            "error_text": str(error)[:10_000] if error else None,
            "first_response_ms": first_response_ms,
            "total_latency_ms": round((time.perf_counter() - started_clock) * 1000),
        }
        payload.update(tokens or {})
        try:
            await asyncio.to_thread(complete, audit_turn_id, payload)
        except Exception:
            LOGGER.exception("Unable to complete Customer360 usage audit")

    def _take_usage_tokens(self, audit_turn_id: str | None) -> dict[str, int]:
        take = getattr(self.codex, "take_audit_token_usage", None)
        if not audit_turn_id or not callable(take):
            return {}
        return take(audit_turn_id)


def _conversation_key(
    event: StreamEnvelope, access: RetrievalAccess | None
) -> str:
    if event.conversation_type == "2" or access is None:
        return event.conversation_id
    return f"{event.conversation_id}:{access.principal_id}"


def run_stream_worker(
    *,
    settings: AgentSettings,
    state: EventState,
    runner: CodexRunner,
) -> None:
    try:
        import dingtalk_stream
        from dingtalk_stream.card_instance import MarkdownCardInstance
    except ImportError as error:
        raise RuntimeError("The dingtalk-stream package is required for Stream mode.") from error

    state.initialize()
    required = {
        "CUSTOMER360_DINGTALK_APP_KEY": settings.dingtalk_app_key,
        "CUSTOMER360_DINGTALK_APP_SECRET": settings.dingtalk_app_secret,
        "CUSTOMER360_INTELLIGENCE_API_URL": settings.intelligence_api_url,
        "CUSTOMER360_INTELLIGENCE_SERVICE_TOKEN": settings.intelligence_service_token,
        "CUSTOMER360_DINGTALK_CORP_ID": settings.dingtalk_corp_id,
        "CUSTOMER360_ACCESS_URL": settings.access_url,
    }
    missing = [name for name, value in required.items() if not value]
    if missing:
        raise RuntimeError(
            "Database-backed Stream mode requires: " + ", ".join(missing)
        )
    intelligence = IntelligenceClient(
        base_url=str(settings.intelligence_api_url),
        service_token=str(settings.intelligence_service_token),
        query_timeout_seconds=settings.intelligence_query_timeout_seconds,
    )
    credential = dingtalk_stream.Credential(
        str(settings.dingtalk_app_key), str(settings.dingtalk_app_secret)
    )
    client = dingtalk_stream.DingTalkStreamClient(credential)
    notification_worker = None
    if settings.access_notifications_enabled:
        robot = DingTalkRobotClient(
            access_token=client.get_access_token,
            robot_code=str(settings.dingtalk_robot_code),
        )
        notification_worker = AccessNotificationWorker(
            intelligence=intelligence,
            robot=robot,
            min_notification_id=settings.access_notification_min_id,
            poll_seconds=settings.access_notification_poll_seconds,
            support_contact_name=settings.support_contact_name,
            support_contact_url=settings.support_contact_url,
        )
    codex = CodexAppServer(
        settings.codex_command,
        runner=runner,
        state=state,
        session_ttl_seconds=settings.session_ttl_seconds,
        request_timeout_seconds=settings.codex_request_timeout_seconds,
        intelligence=intelligence,
        files=FileService(DingTalkFileClient(access_token=client.get_access_token,
            robot_code=str(settings.dingtalk_robot_code or settings.dingtalk_app_key)), state),
    )
    authorizer = DatabaseAuthorizer(
        intelligence=intelligence,
        corp_id=str(settings.dingtalk_corp_id),
        access_url=str(settings.access_url),
    )
    processor = StreamMessageProcessor(
        settings=settings,
        state=state,
        codex=codex,
        authorizer=authorizer,
    )

    class Handler(dingtalk_stream.ChatbotHandler):
        def __init__(self) -> None:
            super().__init__()
            self._tasks: set[asyncio.Task[object]] = set()
            self._card_rate_limiter = CardRateLimiter()

        def delivery_callbacks(self, incoming):
            async def send_card(reply: StructuredReply) -> None:
                ai_client = DingTalkAiCardClient(
                    self.dingtalk_client,
                    template_id=settings.card_template_id,
                    rate_limiter=self._card_rate_limiter,
                )
                try:
                    content = f"## {reply.title}\n\n{reply.markdown}"
                    if getattr(incoming, "background_event", False):
                        await ai_client.start(incoming, initial_markdown=content)
                    else:
                        card = await ai_client.start(incoming)
                        await card.finish(content)
                    return
                except Exception:
                    if getattr(incoming, "background_event", False):
                        raise  # An ambiguous background send must not create a duplicate card.
                    LOGGER.exception(
                        "DingTalk AI-card delivery failed; using generic Markdown card"
                    )
                fallback = MarkdownCardInstance(self.dingtalk_client, incoming)
                fallback.set_title_and_logo(reply.title, "")
                card_id = await fallback.async_create_and_deliver_card(
                    fallback.card_template_id,
                    fallback._get_card_data(reply.markdown),
                    at_sender=False,
                    at_all=False,
                    support_forward=True,
                )
                if not card_id:
                    raise RuntimeError("DingTalk did not create the fallback response card.")

            async def begin_stream(on_operation: CardObserver) -> AiCardSession:
                return await DingTalkAiCardClient(
                    self.dingtalk_client,
                    template_id=settings.card_template_id,
                    on_operation=on_operation,
                    rate_limiter=self._card_rate_limiter,
                ).start(incoming)

            return send_card, begin_stream

        async def process(self, callback):
            received_at_ms = time.time_ns() // 1_000_000
            received_clock = time.perf_counter()
            incoming = dingtalk_stream.ChatbotMessage.from_dict(callback.data)
            content, attachments = parse_message(callback.data)
            event = StreamEnvelope(
                message_id=str(incoming.message_id or callback.headers.message_id or ""),
                conversation_id=str(incoming.conversation_id or ""),
                conversation_type=str(incoming.conversation_type or ""),
                sender_id=str(incoming.sender_id or ""),
                sender_staff_id=str(incoming.sender_staff_id or ""),
                content=content,
                attachments=attachments,
                sender_name=str(getattr(incoming, "sender_nick", "") or ""),
                message_created_at_ms=_message_timestamp_ms(incoming.create_at),
                handler_received_at_ms=received_at_ms,
                handler_received_clock=received_clock,
            )

            send_card, begin_stream = self.delivery_callbacks(incoming)

            task = asyncio.create_task(
                processor.process(
                    event,
                    send_card=send_card,
                    begin_stream=begin_stream,
                )
            )
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
            return dingtalk_stream.AckMessage.STATUS_OK, "OK"

    handler = Handler()
    client.register_callback_handler(dingtalk_stream.ChatbotMessage.TOPIC, handler)

    async def serve() -> None:
        await codex.start()
        from .codex_status import report_status
        status_task = asyncio.create_task(report_status(codex, intelligence))
        from .automation_events import AutomationEventWorker
        returns = AutomationEventWorker(intelligence, processor, handler.delivery_callbacks)
        return_task = asyncio.create_task(returns.run())
        notification_task = (
            asyncio.create_task(notification_worker.run())
            if notification_worker is not None
            else None
        )
        LOGGER.info(
            "Customer360 Stream worker is ready; group access is resolved through the API",
        )
        try:
            await client.start()
        finally:
            if notification_task is not None:
                notification_task.cancel()
                await asyncio.gather(notification_task, return_exceptions=True)
            return_task.cancel()
            await asyncio.gather(return_task, return_exceptions=True)
            status_task.cancel()
            await asyncio.gather(status_task, return_exceptions=True)
            await codex.close()

    asyncio.run(serve())


def _message_timestamp_ms(value: object) -> int | None:
    """DingTalk createAt is epoch milliseconds; malformed timing must not reject a message."""
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return None
    try:
        timestamp = int(value)
    except ValueError:
        return None
    return timestamp if 0 < timestamp < 2**63 else None


def _request_text(content: str, triggers: tuple[str, ...]) -> str:
    text = content.strip()
    if not text:
        return "Show the available Customer360 help and example requests."
    extracted = _extract_request(text, triggers)
    return extracted if extracted is not None else text


def _extract_request(content: str, triggers: tuple[str, ...]) -> str | None:
    for trigger in triggers:
        match = re.search(
            rf"^\s*@?{re.escape(trigger)}(?!\w)", content, flags=re.IGNORECASE
        )
        if match:
            request = content[match.end():].lstrip(" \t\r\n:,-—")
            return request or "Show the available Customer360 help and example requests."
    return None
