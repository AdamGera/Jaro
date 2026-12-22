"""Tap to capture or save, and hold to draw on a portable desktop."""

import asyncio
from contextlib import suppress
import logging
import os
import sqlite3
from pathlib import Path
import subprocess
from time import monotonic

from fastapi import HTTPException

from managed_preferences import ManagedFeatureError
from portable_capture import CaptureError

logger = logging.getLogger(__name__)
HOLD_SECONDS = .3


class ScreenshotShortcut:
    """A global binding only opens a picker. Capture remains in the owned workspace."""
    def __init__(self, state, action, dispatch):
        self.state, self.action, self.dispatch = state, action, dispatch

    def tap(self):
        if self.state.draining or self.state.screenshot_pending or self.state.portable_screencast:
            return False
        try:
            self.dispatch(self.state, self.action)
            return True
        except (HTTPException, ManagedFeatureError):
            return False

    def edge(self, down):
        return down and self.tap()

    def release(self, *, cancel=False):
        pass


class ScreenshotBindings:
    """Acquire both global chords transactionally. Never steal an occupied chord."""
    def __init__(self, state, factory):
        self.history = state.portable_dictation.history
        self.control = asyncio.Lock()
        self.bindings = [factory(state.screenshot_actions[key]) for key in ("menu", "direct")]
        self.message = ""

    @property
    def enabled(self):
        return all(binding.status()["enabled"] for binding in self.bindings)

    async def restore(self):
        try:
            if await asyncio.to_thread(self.history.screenshot_shortcuts):
                await self.configure(True, store=False)
        except (CaptureError, OSError, ValueError, sqlite3.Error) as error:
            self.message = str(error)

    async def configure(self, enabled, *, store=True):
        async with self.control:
            await self._configure(enabled, store=store)

    async def _configure(self, enabled, *, store):
        if enabled and not self.enabled:
            try:
                for index, binding in enumerate(self.bindings, 1):
                    await binding.configure(enabled=True, shortcut=f"Ctrl+Shift+{index}", store=False)
                if store:
                    await asyncio.to_thread(self.history.save_screenshot_shortcuts, True)
            except BaseException:
                await self.close()
                raise
        elif not enabled:
            if store:
                await asyncio.to_thread(self.history.save_screenshot_shortcuts, False)
            await self.close()
        self.message = ""

    async def close(self):
        for binding in self.bindings:
            await binding.close()


class AnnotationShortcut:
    def __init__(self, state, start, finish):
        self.state = state
        self.start = start
        self.finish = finish
        self.pressed = None
        self.hold = None
        self.pen = None
        self.action = None
        self.save_requested = None
        self.feedback = ""
        self.saved = None

    def edge(self, down):
        if not down:
            self.release()
            return
        if self.state.draining or self.pressed or (self.action and not self.action.done()):
            return False
        take = self.state.portable_screencast
        if take and (take.saving or take.phase not in ("recording", "recorded", "cancelled")):
            return False
        self.feedback = ""
        self.pressed = (take, monotonic())
        if take and take.phase == "recording":
            self.hold = asyncio.create_task(self.draw_after_hold(take))
        return True

    def tap(self):
        if not self.edge(True):
            return False
        self.release()
        return True

    def save_now(self, take):
        if (self.state.draining or take is not self.state.portable_screencast
                or take.phase not in ("recording", "recorded")):
            return False
        if take.saving or self.save_requested is take:
            return True
        # The recorder flushes the pen during Stop. A departing shortcut
        # gesture can clean up in parallel without holding up the save.
        self.release(cancel=True)
        self.save_requested = take
        self.action = asyncio.create_task(
            self.complete(take, True, None, None, finish_only=True, previous=self.action),
        )
        return True

    def release(self, *, cancel=False):
        if self.pressed is None:
            return
        take, pressed_at = self.pressed
        self.pressed = None
        hold, self.hold = self.hold, None
        pen, self.pen = self.pen, None
        tap = not cancel and (hold is None or monotonic() - pressed_at < HOLD_SECONDS)
        if hold:
            hold.cancel()
        if tap and take is not None and take.phase in ("recording", "recorded"):
            self.save_requested = take
        self.action = asyncio.create_task(self.complete(take, tap, hold, pen))

    async def draw_after_hold(self, take):
        await asyncio.sleep(HOLD_SECONDS)
        if self.state.draining or take is not self.state.portable_screencast or take.phase != "recording" or take.saving:
            return
        pen = take.pen
        if pen.active or take.stopped or take.started is None:
            return
        self.pen = pen
        try:
            await pen.open(take.started, take.region)
        except CaptureError as error:
            self.feedback = str(error)

    async def complete(self, take, tap, hold, pen, *, finish_only=False, previous=None):
        try:
            if hold:
                await asyncio.gather(hold, return_exceptions=True)
            if pen:
                await pen.close()
            if not tap or self.state.draining:
                return
            current = self.state.portable_screencast
            cancelled = take is not None and take.phase == "cancelled"
            if take is not current and not (cancelled and current is None):
                return
            if take is None or cancelled:
                if not finish_only:
                    await self.start(take)
            elif not take.saving and take.phase in ("recording", "recorded"):
                await self.finish(take)
                self.saved = take.draft.key
        except (CaptureError, ManagedFeatureError) as error:
            self.feedback = str(error)
        except HTTPException as error:
            self.feedback = str(error.detail)
        except OSError:
            logger.exception("The annotation shortcut could not complete.")
            self.feedback = "Could not complete the screen recording."
        finally:
            if previous is not None:
                await asyncio.gather(previous, return_exceptions=True)
            if tap and self.save_requested is take:
                self.save_requested = None

    async def close(self):
        self.release(cancel=True)
        if self.action:
            await asyncio.gather(self.action, return_exceptions=True)


def notice_helper():
    helper = Path(os.environ.get("JARO_CALL_SURFACE", ""))
    return helper if helper.is_absolute() and helper.is_file() else None


class ScreenRecordingNotice:
    def __init__(self, shortcut, *, target="", allow_pen=False, required=True):
        self.shortcut = shortcut
        self.target = target
        self.allow_pen = allow_pen
        self.required = required
        self.process = None
        self.reader = None
        self.control_pen = None
        self.pen_action = None
        self.lost = False

    async def show(self, take):
        helper = notice_helper()
        if not helper:
            raise CaptureError("Open the workspace to record the screen. The recording control is unavailable.")
        args = [helper, "screen", "Screen recording", "0"]
        if self.target:
            args.append(self.target)
        if self.allow_pen:
            args.append("pen")
        self.process = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        try:
            async with asyncio.timeout(3):
                if (await self.process.stdout.readline()).strip() != b"ready":
                    raise CaptureError("Could not show the screen recording control.")
        except TimeoutError as error:
            raise CaptureError("Could not show the screen recording control.") from error
        if self.allow_pen:
            self.control_pen = take.pen
            self.control_pen.control_process = self.process.pid
        self.reader = asyncio.create_task(self.watch(take))

    async def watch(self, take):
        try:
            while command := (await self.process.stdout.readline()).strip():
                if command == b"stop":
                    if not self.shortcut.save_now(take):
                        take.request_stop()
                    return
                if (command == b"pen" and self.allow_pen and take.phase == "recording" and not take.stopped
                        and not take.saving and (self.pen_action is None or self.pen_action.done())):
                    self.pen_action = asyncio.create_task(self.toggle_pen(take))
        finally:
            self.detach_pen()
        self.lost = True
        if self.required:
            take.request_stop()

    def detach_pen(self):
        pen, self.control_pen = self.control_pen, None
        if pen is not None and pen.control_process == self.process.pid:
            pen.control_process = None

    async def toggle_pen(self, take):
        self.shortcut.feedback = ""
        try:
            if take.pen.active:
                await take.pen.close()
            else:
                await take.pen.open(take.started, take.region)
        except CaptureError as error:
            self.shortcut.feedback = str(error)

    async def close(self):
        self.detach_pen()
        if self.reader is not None:
            self.reader.cancel()
            await asyncio.gather(self.reader, return_exceptions=True)
        if self.pen_action is not None:
            self.pen_action.cancel()
            await asyncio.gather(self.pen_action, return_exceptions=True)
        if self.process is not None:
            self.process.stdin.close()
            try:
                async with asyncio.timeout(2):
                    await self.process.wait()
            except TimeoutError:
                with suppress(ProcessLookupError):
                    self.process.kill()
                await self.process.wait()
