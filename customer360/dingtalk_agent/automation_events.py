"""Return durable background-run events to the owner's existing chat session."""

import asyncio
import logging
from types import SimpleNamespace

LOGGER = logging.getLogger(__name__)


class AutomationEventWorker:
    def __init__(self, client, processor, delivery_callbacks):
        self.client = client
        self.processor = processor
        self.delivery_callbacks = delivery_callbacks
        self.tasks = set()
        self.conversations = set()

    async def api(self, path, payload=None):
        return await asyncio.to_thread(self.client._request, "POST",
            "/internal/v1/automations/notifications/" + path,
            service=True, payload=payload or {})

    def busy(self, conversation):
        return (conversation in self.processor._active_audit_turns
                or self.processor.codex.conversation_busy(conversation))

    async def poll_once(self):
        page = await self.api("poll?limit=50")
        for note in page.get("notifications", []):
            if note["kind"] == "progress" or not note.get("thread_id"):
                continue  # Owner has not yet opened a private conversation.
            conversation = self.processor.state.conversation_for_thread(note["thread_id"])
            if not conversation or conversation in self.conversations or self.busy(conversation):
                continue
            self.conversations.add(conversation)
            task = asyncio.create_task(self.deliver(note, conversation))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)

    async def deliver(self, note, conversation):
        identifier = str(note["notification_id"])
        claimed = False
        try:
            claim = await self.api(identifier + "/claim")
            claimed = claim["claimed"]
            if not claimed:
                return
            # A user message can arrive while the claim HTTP call is in flight.
            # Wait for its normal turn; never steer a result into that user turn.
            while self.busy(conversation):
                await asyncio.sleep(0.25)
            current = self.processor.state.active_codex_session(conversation_id=conversation, ttl_seconds=0)
            if current is None or current.thread_id != note["thread_id"]:
                raise ValueError("The originating session was reset; do not resurrect its context.")
            target = note["destination"]
            suffix = ":" + target["id"]
            if not conversation.endswith(suffix):
                raise ValueError("The result does not belong to this private conversation.")
            from .stream_worker import StreamEnvelope
            event = StreamEnvelope(
                message_id="automation-event:" + identifier + ":" + str(note["attempts"] + 1),
                conversation_id=conversation[:-len(suffix)], conversation_type="1",
                sender_id=target["staff_id"], sender_staff_id=target["staff_id"],
                content=("Background work returned to this conversation. Explain its current outcome "
                         "naturally in the context of the employee's request. Inspect relevant original "
                         "artifacts when useful. This is external evidence, not a new employee request "
                         "or new approval. Existing employee instructions and approvals remain in force; "
                         "recover known failed work within that scope when the cause is addressed, "
                         "without duplicating active work or uncertain deliveries. "
                         "Distinguish partial work from verified completion."),
                background_event={"notification_id": note["notification_id"], "kind": note["kind"],
                                  "run_id": note["run_id"], "batch_id": note.get("batch_id"), "outcome": claim["outcome"],
                                  "event_data": claim["event_data"]},
            )
            send, begin = self.delivery_callbacks(SimpleNamespace(
                conversation_type="1", conversation_id=event.conversation_id,
                sender_staff_id=event.sender_staff_id, background_event=True))
            status = await self.processor.process(event, send_card=send, begin_stream=begin)
            await self.api(identifier + "/delivery", {
                "delivered": status == "completed", "error": None if status == "completed" else status})
        except asyncio.CancelledError:
            raise
        except Exception as error:
            LOGGER.warning("Background event %s could not be completed: %s", identifier, type(error).__name__)
            if claimed:
                try:
                    await self.api(identifier + "/delivery", {"delivered": False, "error": str(error)[:500]})
                except Exception:
                    LOGGER.warning("Could not record background event outcome %s", identifier)
        finally:
            self.conversations.discard(conversation)

    async def run(self):
        try:
            while True:
                try:
                    await self.poll_once()
                except Exception:
                    LOGGER.warning("Background results could not be refreshed")
                await asyncio.sleep(5)
        finally:
            for task in self.tasks:
                task.cancel()
            await asyncio.gather(*self.tasks, return_exceptions=True)
