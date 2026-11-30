"""Present detected call controls without opening the workspace."""

import asyncio
from contextlib import suppress
from dataclasses import dataclass
import logging
import os
from pathlib import Path
import subprocess
from uuid import UUID

from fastapi import HTTPException
from portable_calls import OFFER_ACTIONS, POLICY_ACTIONS, recording_label

logger = logging.getLogger(__name__)
LIVE_CARD_MODES = ("recording", "automatic")
COPY_ACTIONS = (b"copy", b"prompt")
ACTIONS = {
    "offer": tuple(action.encode("ascii") for action in OFFER_ACTIONS),
    "offer-options": tuple(action.encode("ascii") for action in POLICY_ACTIONS),
    "recording": (b"stop", b"open", *COPY_ACTIONS),
    "automatic": (b"stop", b"open", *COPY_ACTIONS),
    "ending": (b"stop", b"keep"),
    "switching": (b"stop", b"keep"),
    "saving": (),
    "finished": (b"open", *COPY_ACTIONS),
}


@dataclass(frozen=True)
class CallControl:
    key: str | UUID
    mode: str
    name: str
    began: float
    can_always: bool = False
    duration: int = 0

    def seconds(self, now):
        if self.mode == "finished":
            return self.duration
        if self.mode == "offer-options":
            return 0
        if self.mode in ("offer", "ending", "switching"):
            return max(1, round(self.began - now))
        return max(0, int(now - self.began))


def current_control(watcher):
    if offer := watcher.visible_offer():
        mode = "offer-options" if offer.choosing else "offer"
        return CallControl(offer.token, mode, recording_label(offer.call), offer.expires,
                           can_always=offer.choosing and offer.call.verified)
    if active := watcher.active:
        if watcher.is_stopping(active):
            mode = "saving"
        elif active.stop_at is not None:
            mode = "switching" if active.ending_reason == "page" else "ending"
            return CallControl(active.id, mode, active.name, active.stop_at)
        else:
            mode = "automatic" if active.automatic else "recording"
        return CallControl(active.id, mode, active.name, active.started)
    return None if watcher.state.portable_recording else watcher.completion_notice


async def act(watcher, control, action, meeting_action=None):
    if action not in ACTIONS[control.mode] or current_control(watcher) != control:
        return False
    try:
        if control.mode in ("offer", "offer-options"):
            # The workspace's session language selection is unavailable here.
            await watcher.answer(control.key, action.decode("ascii"), ())
        elif action == b"keep":
            watcher.keep_recording(control.key)
        elif action == b"open" or action in COPY_ACTIONS:
            if meeting_action is None:
                return False
            await meeting_action(control, action)
        else:
            await watcher.stop(control.key)
        return True
    except (HTTPException, OSError) as failure:
        if control.mode in ("offer", "offer-options") and isinstance(failure, HTTPException) and failure.status_code != 409:
            watcher.message = str(failure.detail)
    return False


async def present(watcher, executable, control, meeting_action=None):
    options = ("always",) if control.can_always else ()
    child = await asyncio.create_subprocess_exec(
        executable, control.mode, control.name, str(control.seconds(watcher.clock())), *options,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )

    async def send_status(status):
        with suppress(BrokenPipeError, ConnectionResetError):
            child.stdin.write(status)
            await child.stdin.drain()

    async def reply_to_copy(action, *, busy=False):
        copied = not busy and await act(watcher, control, action, meeting_action)
        await send_status(action[:1] if copied else action[:1].upper())

    line = b""
    copying = None
    missing_audio = 0
    meter_level = 0
    last_frames = 0
    last_audio = 0
    try:
        while current_control(watcher) == control:
            if control.mode in LIVE_CARD_MODES:
                capture = watcher.state.portable_recording
                if getattr(capture, "key", None) != control.key:
                    capture = None
                unavailable = getattr(capture, "unavailable", ())
                # A single byte shares stdin with the copy acknowledgements: 1 = mic, 2 = system.
                missing = ("mic" in unavailable) + 2 * ("system" in unavailable)
                if missing != missing_audio:
                    missing_audio = missing
                    await send_status(bytes((ord("0") + missing,)))
                frames = getattr(capture, "frames", 0)
                now = watcher.clock()
                if frames != last_frames:
                    last_frames = frames
                    last_audio = now
                level = 0
                if frames and now - last_audio < .75:
                    mic, system = capture.levels or (0., 0.)
                    rms = max(0. if missing & 1 else mic, 0. if missing & 2 else system)
                    if rms >= .005:
                        level = round(14 * rms ** .5)
                if level != meter_level:
                    # '!' through '/' encode the meter without overlapping status or copy replies.
                    meter_level = level
                    await send_status(bytes((ord("!") + level,)))
            try:
                line = (await asyncio.wait_for(child.stdout.readline(), timeout=0.25)).rstrip(b"\r\n")
            except TimeoutError:
                continue
            if line == b"open" and control.mode in LIVE_CARD_MODES:
                await act(watcher, control, line, meeting_action)
                line = b""
                continue
            if line in COPY_ACTIONS and line in ACTIONS[control.mode]:
                if control.mode == "finished":
                    await reply_to_copy(line)
                elif copying and not copying.done():
                    await reply_to_copy(line, busy=True)
                else:
                    copying = asyncio.create_task(reply_to_copy(line))
                line = b""
                continue
            break
    finally:
        if copying:
            copying.cancel()
            await asyncio.gather(copying, return_exceptions=True)
        child.stdin.close()
        try:
            await asyncio.wait_for(child.wait(), timeout=3)
        except TimeoutError:
            with suppress(ProcessLookupError, *((PermissionError,) if os.name == "nt" else ())):
                child.kill()
            await child.wait()
    if child.returncode:
        logger.info("Desktop call controls were unavailable. The call remains accessible in the workspace.")
        return b""
    return line


async def watch_desktop_calls(watcher, meeting_action):
    helper = Path(os.environ.get("JARO_CALL_SURFACE", ""))
    if not helper.is_absolute() or not helper.is_file():
        return
    shown = None
    actions = set()
    try:
        while True:
            control = current_control(watcher)
            if control is None or control == shown:
                shown = control
                await asyncio.sleep(.25)
                continue
            shown = control
            try:
                if control.mode == "finished" and watcher.clock() - control.began >= 15:
                    continue
                action = await present(watcher, helper, control, meeting_action)
                if control.mode == "finished":
                    await act(watcher, control, action, meeting_action)
                    continue
                if control.mode in LIVE_CARD_MODES and action in (b"open-once", b"copy-once", b"prompt-once"):
                    # A notification action can dismiss the card. Restore its Stop control.
                    action = action.removesuffix(b"-once")
                    shown = None
                if action in ACTIONS[control.mode]:
                    task = asyncio.create_task(act(watcher, control, action, meeting_action))
                    actions.add(task)
                    task.add_done_callback(actions.discard)
            except (OSError, ValueError):
                logger.warning("Could not show the desktop call controls.", exc_info=True)
            finally:
                if control.mode == "finished" and watcher.completion_notice is control:
                    watcher.completion_notice = None
    finally:
        for task in actions:
            task.cancel()
        await asyncio.gather(*actions, return_exceptions=True)
