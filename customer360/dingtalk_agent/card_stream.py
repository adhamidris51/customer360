from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Awaitable, Callable


LOGGER = logging.getLogger(__name__)


class ReplyCards:
    """Route a turn's messages across follow-ups; one ordered presentation writer.

    An in-flight answer owns its original card until item completion. Steering
    changes only subsequent messages. Commentary remains temporary and static.
    """

    def __init__(self, card, create, delivered):
        self.card = card
        self.create = create
        self.delivered = delivered
        self._epoch = 0
        self._shown_epoch = 0
        self._gates = {}
        self._parents = {}
        self._items = {}
        self._last_answer_epoch = None
        self._queue = deque()
        self._changed = asyncio.Event()
        self._closed = False
        self._answer = ""
        self._progress_text = "Working…"
        self._finished = False
        self._rotation_failed = False
        self._obsolete_progress = []
        self._task = asyncio.create_task(self._run())

    def event(self, event):
        kind = event["event"]
        if kind == "steer_pending" and not self._closed:
            epoch = event["id"]
            self._parents[epoch] = self._epoch
            self._gates[epoch] = asyncio.get_running_loop().create_future()
            self._epoch = epoch
            return
        if kind in {"steer_accepted", "steer_rejected"}:
            gate = self._gates.get(event["id"])
            if gate is not None and not gate.done():
                gate.set_result(kind == "steer_accepted")
            return
        if self._closed:
            return
        item = event["id"]
        if kind == "started":
            self._items[item] = self._epoch
            if event.get("phase") == "final_answer":
                self._last_answer_epoch = self._epoch
            return
        phase = event.get("phase")
        if phase == "commentary" and kind != "completed":
            return
        if phase != "final_answer" and kind != "completed":
            return
        text = event.get("text", "")
        if not text:
            return
        epoch = self._items.get(item, self._epoch)
        frame = (epoch, item, phase, kind, text)
        # Coalesce only snapshots of the same message, never across boundaries.
        if self._queue and self._queue[-1][:3] == frame[:3] and self._queue[-1][3] == "delta":
            self._queue[-1] = frame
        else:
            self._queue.append(frame)
        self._changed.set()

    async def _resolve_epoch(self, epoch):
        while epoch in self._gates:
            if await asyncio.shield(self._gates[epoch]):
                return epoch
            epoch = self._parents[epoch]
        return epoch

    async def _render(self, frame):
        epoch, item, phase, kind, text = frame
        epoch = await self._resolve_epoch(epoch)
        if epoch != self._shown_epoch and not self._rotation_failed:
            old = self.card
            # Never remove old progress before a replacement actually renders.
            try:
                new = await self.create()
            except Exception:
                # Unknown create outcomes are not replayed. Keep the original
                # surface usable and let normal final delivery handle its result.
                LOGGER.warning("Unable to create follow-up card; retaining original", exc_info=True)
                self._rotation_failed = True
                return await self._render(frame)
            self.card = new
            old_answer, old_progress = self._answer, self._progress_text
            self._shown_epoch = epoch
            self._answer = ""
            self._finished = False
            if not old_answer:
                self._obsolete_progress.append((old, old_progress))
            # Commit the new destination before network writes. If its first
            # write fails, final delivery retries this card, never creates a pile.
            await self._render(frame)
            return
        if phase == "commentary":
            if not self._answer:
                await self.card.progress(text)
                self._progress_text = text
                self.delivered("progress")
        else:
            # Even an ambiguous write may have displayed answer text. Never
            # classify that surface as disposable commentary afterward.
            self._answer = text
            if kind == "completed":
                await self.card.finish(text)
                self._finished = True
            else:
                await self.card.update(text)
                self._finished = False
            self._answer = text
            self.delivered("answer")

    async def _retire_progress(self):
        while self._obsolete_progress:
            old, text = self._obsolete_progress.pop(0)
            try:
                await old.recall()
            except Exception:
                LOGGER.warning("Old progress recall failed; closing its indicator", exc_info=True)
                try:
                    await old.finish(text)
                except Exception:
                    LOGGER.warning("Unable to close old progress card", exc_info=True)

    async def _run(self):
        while True:
            await self._changed.wait()
            self._changed.clear()
            while self._queue:
                try:
                    await self._render(self._queue.popleft())
                    await self._retire_progress()
                except Exception:
                    LOGGER.warning("Reply card frame failed; final delivery remains available", exc_info=True)
            if self._closed:
                return

    async def close(self):
        self._closed = True
        self._changed.set()
        try:
            await asyncio.shield(self._task)
        except asyncio.CancelledError:
            await self._task
            raise

    async def finish(self, content):
        await self.close()
        if not self._finished or self._answer != content:
            epoch = self._last_answer_epoch if self._last_answer_epoch is not None else self._epoch
            await self._render((epoch, "terminal", "final_answer", "completed", content))
        await self._retire_progress()

    async def fail(self, content):
        try:
            await self.close()
        finally:
            if not self._finished:
                await self.card.fail(content)


class CardStream:
    """One ordered writer with a single pending frame, never a delta backlog."""

    def __init__(
        self,
        update: Callable[[str], Awaitable[None]],
        delivered: Callable[[str], None],
        *,
        progress: Callable[[str], Awaitable[None]],
    ) -> None:
        self._update = update
        self._progress = progress
        self._delivered = delivered
        self._pending: tuple[str, str] | None = None
        self._changed = asyncio.Event()
        self._closed = False
        self._answer_started = False
        self._task = asyncio.create_task(self._run())

    def progress(self, content: str) -> None:
        if not self._answer_started:
            self._offer("progress", content)

    def answer(self, content: str) -> None:
        if content:
            self._answer_started = True
            self._offer("answer", content)

    def _offer(self, phase: str, content: str) -> None:
        if content and not self._closed:
            self._pending = (phase, content)
            self._changed.set()

    async def close(self) -> None:
        """Discard pending frames, but drain any HTTP write before finalization."""
        self._closed = True
        self._pending = None
        self._changed.set()
        try:
            await asyncio.shield(self._task)
        except asyncio.CancelledError:
            # Cancelling an asyncio wrapper cannot stop a synchronous HTTP write.
            await self._task
            raise

    async def _run(self) -> None:
        while not self._closed:
            await self._changed.wait()
            self._changed.clear()
            if self._closed or self._pending is None:
                continue
            phase, content = self._pending
            self._pending = None
            try:
                writer = self._progress if phase == "progress" else self._update
                await writer(content)
            except Exception:
                # Final delivery still runs even if intermediate streaming fails.
                LOGGER.warning("DingTalk progress/answer frame failed", exc_info=True)
                self._closed = True
                return
            try:
                self._delivered(phase)
            except Exception:
                LOGGER.warning("Unable to record card frame delivery", exc_info=True)
