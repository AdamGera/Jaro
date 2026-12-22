"""Local dictation capture and history shared by the portable desktops."""
import asyncio
from collections import deque
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
import logging
import os
from pathlib import Path
import re
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
import threading
from time import monotonic, time
from uuid import uuid4

from starlette.concurrency import run_in_threadpool

from cleanup_v3 import SpeechCleanupManager, english_only_language, platform_backend
from desktop_clipboard import copy_text
from profile_applications import profile_aliases
from dictation_output import (dictation_vocabulary_aliases, merge_vocabulary, numbers_only, parse_portable_profiles, process,
                              profile_for, rewrite_locally)
from portable_audio_control import AudioPreferences, DictationAudio
from recording_power import keep_awake_until
from portable_capture import BLUETOOTH_CUE_TIMEOUT, SAMPLE_RATE, CaptureEndedBeforeAudio, CaptureError
from portable_dictation_history import DEFAULT
from portable_dictation_sounds import DONE_STYLES, DictationSounds, SoundPreferences
from rumble_model import LANGUAGES

logger = logging.getLogger(__name__)
HISTORY_ERRORS = (OSError, ValueError, sqlite3.Error)
INDICATOR_REFRESH = .08
MICROPHONE_RETRY_DELAY = .15
DONE_DELAY = 2
PASTE_SENT = "Paste shortcut sent."
MAX_PENDING = 8
HISTORY_LANE_LIMIT = 16
HISTORY_RETRY_LIMIT = 2
HISTORY_RETRY_DELAY = .05
QUEUE_FULL = "Finish the queued dictations before starting another."
SENTENCE_WORDS = frozenset("a an and as because but for if nor or so the then though to when while yet".split())


def join_dictation(previous, text):
    sentence_start = previous.rstrip().rstrip("'\")]}").endswith((".", "?", "!"))
    initial = next((index for index, letter in enumerate(text) if letter.isalpha()), None)
    if initial is not None:
        letter = text[initial]
        word = re.match(r"(?:[^\W\d_]|')+", text[initial:]).group()
        if sentence_start:
            text = text[:initial] + letter.upper() + text[initial + 1:]
        elif word.lower() in SENTENCE_WORDS and (len(word) == 1 or not word.isupper()):
            text = text[:initial] + letter.lower() + text[initial + 1:]
    if not previous[-1].isspace() and previous[-1] not in "([{" and not text[0].isspace() and text[0] not in ",.?!;:)]}":
        return " " + text
    return text


@dataclass(frozen=True)
class OutputContext:
    application: str = ""
    host: str = ""
    executable: str = ""
    site_url: str = ""
    terminal: dict | None = None


@dataclass
class _PendingHistoryWrite:
    key: str
    entry: dict
    folder: TemporaryDirectory | None
    path: Path | None
    printed: bool
    generation: int


@dataclass
class _PendingHistoryClear:
    generation: int
    done: asyncio.Future


@dataclass
class DictationJob:
    folder: TemporaryDirectory
    path: Path
    frames: int
    languages: tuple
    voice: dict
    output: tuple
    application: str
    delivery: Callable[[str], Awaitable[str]]
    sound: SoundPreferences
    interrupted: bool
    microphone_fallback: bool
    started: float
    stopped: float
    captured_at: float
    done: asyncio.Event
    raw: bool = False
    speech_cleanup: bool = False
    printed: asyncio.Future | None = None
    browser_host: str = ""


def recording_system_audio(state):
    recording = getattr(state, "portable_recording", None)
    screencast = getattr(state, "portable_screencast", None)
    return (
        getattr(state, "portable_system_audio_starting", False)
        or (recording is not None and getattr(recording, "mode", None) in ("system", "both"))
        or "system" in getattr(getattr(screencast, "draft", None), "audio_sources", ())
    )


def resolve_print(reply, result):
    if reply is not None and not reply.done():
        reply.set_result(result)


def indicator_helper():
    location = Path(os.environ.get("JARO_DICTATION_INDICATOR", ""))
    return location if location.is_absolute() and location.is_file() else None


def output_vocabulary(entries, profile):
    return tuple(merge_vocabulary(profile.vocabulary if profile else (), (entry["term"] for entry in entries)))


async def transform_output(state, text, entries, replacements, profile, *, application="", browser_host="", preview=False,
                           languages=(), speech_cleanup=False):
    rewrite = None
    if profile and "rewrite" in profile.steps and not preview:
        async def rewrite(value):
            return await rewrite_locally(state.insights, value, profile.instruction, output_vocabulary(entries, profile),
                                         profile.deadline, application=application, browser_host=browser_host)

    cleanup_hook = None
    if speech_cleanup and not preview:
        manager = getattr(state, "speech_cleanup", None)
        if manager is None and getattr(state, "library", None) is not None:
            manager = state.speech_cleanup = SpeechCleanupManager(state.library.root)
        if manager is not None:
            vocab = output_vocabulary(entries, profile)
            async def cleanup_hook(value):
                return await manager.clean(
                    value, languages=languages, vocabulary=vocab, is_numbers_only=numbers_only(value),
                )

    return await process(text, profile.steps if profile else (), rewrite=rewrite, builtins_only=preview,
                         global_corrections=replacements, corrections=profile.corrections if profile else "",
                         aliases=dictation_vocabulary_aliases(entries), languages=languages,
                         cleanup_terms=output_vocabulary(entries, profile) if profile and "cleanup-speech" in profile.steps else (),
                         speech_cleanup=cleanup_hook,
                         speech_rules=getattr(getattr(state, "rust_speech", None), "process_text", None))


class PortableDictation:
    platform = ""
    shortcut = ""
    authorizing = False
    configurable = False

    def __init__(self, state, transcribe, history):
        self.state = state
        self.transcribe = transcribe
        self.history = history
        self.application = ""
        self.control = asyncio.Lock()
        self.action = None
        self.capture = None
        self.folder = None
        self.jobs = deque()
        self.output_task = None
        self.history_queue = deque()
        self.history_pending_ids = set()
        self.history_task = None
        self.history_error = ""
        self.history_error_key = None
        self.last_take_key = None
        self._history_state_lock = threading.Lock()
        self._cue_wait_task = None
        self.committing = False
        self.canceling = False
        self.capture_idle = asyncio.Event()
        self.phase = "idle"
        self.feedback = ""
        self.text = ""
        self.last_raw = False
        self.last_id = None
        self.last_clear_epoch = DEFAULT["clearEpoch"]
        self.db_clear_epoch = DEFAULT["clearEpoch"]
        self.clear_generation = 0
        self.committed_clear_generation = 0
        self.last_generation = 0
        self.pending_clear_count = 0
        self.microphone = ""
        self.microphone_fallback = False
        self.language = ""
        self.language_hints = ()
        self.capture_languages = ()
        self.capture_raw = False
        self.noise_cleanup = False
        self.speech_cleanup = False
        self.boost_microphone = False
        self.only_my_languages = False
        self.raw_mode = "same"
        if hasattr(history, "raw_shortcut_mode"):
            try:
                saved = history.raw_shortcut_mode()
                if saved in ("tap", "hold", "doubleTap", "holdDouble"):
                    self.raw_mode = saved
            except HISTORY_ERRORS:
                logger.warning("Could not restore raw shortcut mode.")
        self.capture_voice_input = {}
        self.capture_output = ([], "", [], {})
        self.vocabulary_entries = []
        self.replacements = ""
        self.output_profiles = ""
        self.profiles = []
        self.app_aliases = {}
        self.indicator_position = "top"
        self.indicator_helper = indicator_helper()
        self.indicator_issue = False
        self.indicator_task = None
        self.indicator_stop = asyncio.Event()
        self.sound = SoundPreferences()
        self.sounds = DictationSounds()
        self.capture_sound = self.sound
        self.audio_preferences = AudioPreferences()
        self.audio_control = DictationAudio()
        self.wake_guard = None
        self.shortcut_requested = False
        try:
            self.shortcut_requested = history.shortcut_enabled(portal=self.platform == "wayland") is True
        except HISTORY_ERRORS:
            logger.warning("Could not read the dictation shortcut preference.", exc_info=True)
        try:
            preferences, _ = history.status()
            self.terminal = bool(preferences["terminal"])
            self.last_clear_epoch = preferences["clearEpoch"]
            self.db_clear_epoch = preferences["clearEpoch"]
        except HISTORY_ERRORS:
            self.terminal = False
        try:
            self.microphone = history.microphone()
        except HISTORY_ERRORS:
            logger.warning("Could not read the dictation microphone preference.", exc_info=True)
        try:
            language = history.language()
            hints = tuple(language.split(",")) if isinstance(language, str) and language else ()
            if hints and len(hints) <= 25 and all(code in LANGUAGES for code in hints):
                self.language = hints[0] if len(hints) == 1 else ""
                self.language_hints = hints if len(hints) > 1 else ()
        except HISTORY_ERRORS:
            logger.warning("Could not read the dictation language preference.", exc_info=True)
        try:
            voice = history.voice_input()
            self.noise_cleanup = voice["noiseCleanup"]
            self.speech_cleanup = voice.get("speechCleanup", False)
            self.boost_microphone = voice["boostMicrophone"]
            self.only_my_languages = voice.get("onlyMyLanguages", False)
        except HISTORY_ERRORS:
            logger.warning("Could not read the dictation voice input preferences.", exc_info=True)
        try:
            self.vocabulary_entries, self.replacements, self.output_profiles = history.output_preferences()
            self.profiles = parse_portable_profiles(self.output_profiles)
            self.app_aliases = profile_aliases(self.platform, self.profiles)
        except HISTORY_ERRORS:
            logger.warning("Could not read the dictation output preferences.", exc_info=True)
        try:
            position = history.indicator_position()
            if position in ("top", "bottom", "off"):
                self.indicator_position = position
        except HISTORY_ERRORS:
            logger.warning("Could not read the dictation indicator position.", exc_info=True)
        try:
            settings = history.sound_preferences()
            if isinstance(settings, SoundPreferences):
                self.sound = settings
        except HISTORY_ERRORS:
            logger.warning("Could not read dictation sound preferences.", exc_info=True)
        try:
            settings = history.audio_preferences()
            if isinstance(settings, AudioPreferences):
                self.audio_preferences = settings
        except HISTORY_ERRORS:
            logger.warning("Could not read playback settings.", exc_info=True)

    @property
    def busy(self):
        return self.canceling or self.phase != "idle"

    @property
    def phase(self):
        if self._capture_phase != "idle" or not self.jobs:
            return self._capture_phase
        return "delivering" if self.committing else "transcribing"

    @phase.setter
    def phase(self, value):
        self._capture_phase = value
        if value == "idle":
            self.capture_idle.set()
        else:
            self.capture_idle.clear()
        self.update_cancel_shortcut()

    def update_cancel_shortcut(self):
        pass

    @property
    def queue_full(self):
        return len(self.jobs) >= MAX_PENDING

    @property
    def can_start_recording(self):
        return (self._capture_phase == "idle" and not self.queue_full and not self.committing and not self.canceling
                and not getattr(getattr(self.state, "portable_sdk_capture", None), "busy", False)
                and (self.action is None or self.action.done()))

    @property
    def can_cancel(self):
        action = self.action
        return not self.canceling and (self._capture_phase in ("starting", "recording", "transcribing")
                                       or len(self.jobs) > int(self.committing)
                                       or (not self.jobs and self.phase == "idle" and action is not None and not action.done()))

    def snapshot(self):
        with self._history_state_lock:
            text, key, epoch, generation = self.text, self.last_id, self.last_clear_epoch, self.last_generation
            pending = key is not None and key in self.history_pending_ids
            committed_generation = self.committed_clear_generation
            max_expected_epoch = self.db_clear_epoch + self.pending_clear_count
        try:
            settings, saved = self.history.status(None if pending else key, required=True)
            with self._history_state_lock:
                if not self.pending_clear_count and settings["clearEpoch"] > self.db_clear_epoch:
                    self.db_clear_epoch = settings["clearEpoch"]
            if pending:
                cleared = generation < committed_generation or settings["clearEpoch"] > max_expected_epoch
            else:
                cleared = epoch is None or epoch != settings["clearEpoch"]
            if (not pending and not saved) or cleared:
                text = ""
            history_available = True
        except HISTORY_ERRORS:
            settings, history_available = DEFAULT, False
            text = ""
        cleanup = getattr(self.state, "stupase_cleanup", None)
        try:
            speech_cleanup = self._speech_cleanup_manager()
            speech_cleanup_status = (
                speech_cleanup.status()
                if speech_cleanup is not None
                else ("unavailable" if platform_backend() is None else "notInstalled")
            )
        except Exception:
            logger.debug("Could not read speech cleanup status.", exc_info=True)
            speech_cleanup_status = "error"
        return {"enabled": self.enabled, "platform": self.platform, "shortcut": self.shortcut,
                "shortcutRequested": self.shortcut_requested,
                "authorizing": self.authorizing, "configurable": self.configurable,
                "phase": self.phase, "message": self.feedback, "canCancel": self.can_cancel,
                "pendingJobs": len(self.jobs), "canStart": self.can_start_recording, "queueFull": self.queue_full,
                "language": self.language, "languageHints": list(self.language_hints), "rawMode": self.raw_mode,
                "vocabularyEntries": self.vocabulary_entries, "replacements": self.replacements,
                "outputProfiles": self.output_profiles,
                "indicatorPosition": self.indicator_position,
                "indicatorAvailable": self.indicator_helper is not None and not self.indicator_issue,
                "sound": self.sound.enabled, "soundStyle": self.sound.style, "soundVolume": self.sound.volume,
                "soundAvailable": self.sounds.available,
                "otherAudio": self.audio_preferences.behavior, "otherAudioPercent": self.audio_preferences.percent,
                "otherAudioModes": self.audio_control.modes,
                "noiseCleanup": self.noise_cleanup, "speechCleanup": self.speech_cleanup,
                "boostMicrophone": self.boost_microphone, "onlyMyLanguages": self.only_my_languages,
                "cleanupStatus": cleanup.status() if self.noise_cleanup and cleanup is not None else "notInstalled",
                "speechCleanupStatus": speech_cleanup_status,
                "text": text, "terminal": self.terminal, "retention": settings["retention"], "audioLimit": settings.get("audioLimit", 0),
                "historyRevision": settings["revision"], "historyAvailable": history_available}

    def _speech_cleanup_manager(self):
        manager = getattr(self.state, "speech_cleanup", None)
        if manager is None and getattr(self.state, "library", None) is not None:
            manager = self.state.speech_cleanup = SpeechCleanupManager(self.state.library.root)
        return manager

    async def remember_shortcut(self, enabled):
        if self.shortcut_requested is enabled:
            return
        try:
            await run_in_threadpool(self.history.save_shortcut_enabled, enabled, portal=self.platform == "wayland")
        except HISTORY_ERRORS as failure:
            raise CaptureError("Could not save the dictation shortcut preference.") from failure
        self.shortcut_requested = enabled

    def watch_focus(self):
        pass

    def clear_focus(self):
        pass

    async def output_context(self, read_site, *, annotation=False):
        return OutputContext(self.application)

    def pending_paste_entries(self, clear_epoch):
        with self._history_state_lock:
            items = list(self.history_queue)
            committed_generation = self.committed_clear_generation
            max_expected_epoch = self.db_clear_epoch + self.pending_clear_count
        if clear_epoch > max_expected_epoch:
            return []
        return [
            (item.key, item.entry["text"])
            for item in reversed(items)
            if isinstance(item, _PendingHistoryWrite)
            and not item.printed
            and item.entry["text"]
            and item.generation >= committed_generation
        ]

    async def admit_history(self, result, job):
        text = result["text"]
        raw = result.get("raw", "")
        key = str(uuid4())
        entry = {"id": key, "time": job.captured_at, "text": text, "raw": raw, "app": job.application,
                 "kind": "printed" if job.printed is not None else "raw" if job.raw else "dictation",
                 "seconds": job.frames / SAMPLE_RATE, "inferenceMs": result["inferenceMs"],
                 "totalMs": round((monotonic() - job.started) * 1000)}
        if len(self.history_queue) >= HISTORY_LANE_LIMIT:
            await self.drain_history()
        folder = getattr(job, "folder", None)
        if folder is not None:
            job.folder = None
        with self._history_state_lock:
            generation = self.clear_generation
            self.last_take_key = key
            if job.printed is None:
                self.text, self.last_id = text, key
                self.last_generation, self.last_clear_epoch = generation, None
                self.last_raw = job.raw
            item = _PendingHistoryWrite(key, entry, folder, job.path, job.printed is not None, generation)
            self.history_queue.append(item)
            self.history_pending_ids.add(key)
        if self.history_task is None or self.history_task.done():
            self.history_task = asyncio.create_task(self.run_history_lane())
        return key

    async def clear_history(self):
        done = asyncio.get_running_loop().create_future()
        with self._history_state_lock:
            self.clear_generation += 1
            generation = self.clear_generation
            self.pending_clear_count += 1
            self.history_queue.append(_PendingHistoryClear(generation, done))
        if self.history_task is None or self.history_task.done():
            self.history_task = asyncio.create_task(self.run_history_lane())
        return await asyncio.shield(done)

    def _execute_clear(self):
        clear_with_epoch = getattr(self.history, "_remove_with_epoch", None)
        if callable(clear_with_epoch):
            return clear_with_epoch(None)
        removed = self.history.remove()
        settings, _ = self.history.status(required=True)
        return removed, settings["clearEpoch"]

    async def _commit_history_clear(self, item):
        for attempt in range(HISTORY_RETRY_LIMIT + 1):
            try:
                removed, epoch = await run_in_threadpool(self._execute_clear)
            except HISTORY_ERRORS as failure:
                if attempt < HISTORY_RETRY_LIMIT:
                    await asyncio.sleep(HISTORY_RETRY_DELAY)
                    continue
                if not item.done.done():
                    item.done.set_exception(failure)
                return
            with self._history_state_lock:
                if item.generation > self.committed_clear_generation:
                    self.committed_clear_generation = item.generation
                if epoch > self.db_clear_epoch:
                    self.db_clear_epoch = epoch
                if self.last_generation < item.generation:
                    self.text, self.last_id, self.last_clear_epoch = "", None, epoch
                    self.last_generation = item.generation
            if not item.done.done():
                item.done.set_result(removed)
            return

    async def _commit_history_item(self, item):
        with self._history_state_lock:
            expected_epoch = self.db_clear_epoch
        for attempt in range(HISTORY_RETRY_LIMIT + 1):
            try:
                saved, epoch = await run_in_threadpool(
                    self.history.record, item.entry, item.path, clear_epoch=expected_epoch,
                )
            except HISTORY_ERRORS:
                if attempt < HISTORY_RETRY_LIMIT:
                    await asyncio.sleep(HISTORY_RETRY_DELAY)
                    continue
                logger.warning("Could not retain dictation %s.", item.key, exc_info=True)
                with self._history_state_lock:
                    self.history_error = "Could not save dictation history."
                    self.history_error_key = item.key
                    if not item.printed and self.last_id == item.key:
                        self.last_id = None
                        self.last_clear_epoch = expected_epoch
                    should_append = (self.last_take_key == item.key and not self.committing
                                     and self.history_error not in self.feedback)
                if should_append:
                    self.feedback = " ".join(filter(None, (self.feedback, self.history_error)))
                return
            cleared = not saved and epoch != expected_epoch
            with self._history_state_lock:
                if epoch > self.db_clear_epoch:
                    self.db_clear_epoch = epoch
                if not item.printed and self.last_id == item.key:
                    if cleared or item.generation < self.committed_clear_generation:
                        self.text, self.last_id, self.last_clear_epoch = "", None, epoch
                    else:
                        self.last_id = item.key if saved else None
                        self.last_clear_epoch = epoch
                if saved and (self.history_error_key == item.key or self.last_take_key == item.key):
                    self.history_error = ""
                    self.history_error_key = None
            return

    async def run_history_lane(self):
        while self.history_queue:
            item = self.history_queue[0]
            if isinstance(item, _PendingHistoryClear):
                try:
                    await self._commit_history_clear(item)
                finally:
                    with self._history_state_lock:
                        self.history_queue.popleft()
                        self.pending_clear_count -= 1
                continue
            try:
                await self._commit_history_item(item)
            finally:
                with self._history_state_lock:
                    self.history_queue.popleft()
                    self.history_pending_ids.discard(item.key)
                if item.folder is not None:
                    item.folder.cleanup()

    async def drain_history(self):
        while self.history_task is not None and not self.history_task.done():
            await asyncio.shield(self.history_task)

    async def retain(self, result, job):
        key = await self.admit_history(result, job)
        await self.drain_history()
        return self.history_error if self.history_error_key == key else ""

    async def close(self):
        await self.drain_history()

    def recording_ended(self, worker):
        if self.capture is not None and self.capture.worker is worker and self.phase == "recording":
            self.schedule()

    def recover_interruption(self):
        return True

    async def copy_interrupted_text(self, text):
        try:
            await copy_text(text)
        except (OSError, ValueError):
            return "Microphone interrupted. Use Copy last or Paste Last to recover your dictation."
        return "Microphone interrupted. The dictation was copied."

    def schedule(self, *, released_at=None, raw=False, printed=None):
        if not self.canceling and (self.action is None or self.action.done()):
            if self.capture is None:
                if not self.can_start_recording:
                    if self.queue_full:
                        self.feedback = QUEUE_FULL
                    return False
                self.watch_focus()
                self.phase = "starting"
                if prewarm := getattr(self.state, "schedule_prewarm", None):
                    prewarm()
            self.action = asyncio.create_task(self.toggle(released_at=released_at, raw=raw, printed=printed))
            return True
        return False

    async def print_current_take(self):
        async with self.control:
            if self.state.draining:
                raise CaptureError("Jaro is preparing to restart.")
            if not self.enabled:
                raise CaptureError("Enable system dictation in Jaro first.")
            if self._capture_phase == "starting" and self.action is not None:
                try:
                    await asyncio.wait_for(asyncio.shield(self.action), 5)
                except TimeoutError as failure:
                    raise CaptureError("Jaro is still opening the microphone.") from failure
            if self._capture_phase != "recording":
                raise CaptureError("There is no active dictation.")
            reply = asyncio.get_running_loop().create_future()
            if not self.schedule(printed=reply):
                raise CaptureError("Jaro is already finishing this dictation.")
        try:
            return await asyncio.wait_for(reply, 60)
        except TimeoutError as failure:
            raise CaptureError("Timed out waiting for the dictation transcript.") from failure

    def prepare_delivery(self, *, raw=False):
        return self.deliver

    async def start_microphone(self, filename, microphone, *, meter=False):
        for attempt in range(2):
            self.capture = self.state.portable_recorder(
                uuid4(), Path(self.folder.name) / filename, "mic", seconds=120, microphone=microphone)
            self.capture.measure_level = meter
            self.capture.dictation = True
            try:
                await self.capture.start()
                return
            except CaptureEndedBeforeAudio:
                if attempt or microphone:
                    raise  # An unavailable selected input already falls back to the default.
                await asyncio.sleep(MICROPHONE_RETRY_DELAY)

    async def run_indicator(self, position):
        try:
            flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
            process = await asyncio.create_subprocess_exec(
                self.indicator_helper, position, creationflags=flags, stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
        except OSError:
            self.indicator_issue = True
            return
        self.indicator_issue = False
        sent = None
        try:
            while not self.indicator_stop.is_set() and process.returncode is None:
                capture = self.capture
                active = capture is not None and capture.worker is not None and not capture.worker.done()
                levels = capture.levels if active else None
                level = round(levels[0] * 100) if levels else 0
                frame = f"R{level}\n".encode("ascii") if active else b"P\n"
                if frame != sent:
                    process.stdin.write(frame)
                    await asyncio.wait_for(process.stdin.drain(), .25)
                    sent = frame
                try:
                    await asyncio.wait_for(self.indicator_stop.wait(), INDICATOR_REFRESH)
                except TimeoutError:
                    continue
        except (OSError, TimeoutError):
            self.indicator_issue = True
        finally:
            process.stdin.close()
            try:
                await asyncio.wait_for(process.wait(), .25)
            except TimeoutError:
                with suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
            if process.returncode and not self.indicator_stop.is_set():
                self.indicator_issue = True

    def start_sound(self, *, delay=0, while_valid=None):
        capture = self.capture

        def active():
            return (self.capture is capture and self.phase == "recording"
                    and (while_valid is None or while_valid()))

        audio_ready = None if recording_system_audio(self.state) else self.audio_control.begin(
            self.audio_preferences, delay=delay,
            while_valid=lambda: active() and not recording_system_audio(self.state))
        if capture is not None and (self.wake_guard is None or self.wake_guard.done()):
            self.wake_guard = keep_awake_until(capture.worker, "Jaro is taking dictation", delay=delay, while_valid=active)
        if self._cue_wait_task is not None and not self._cue_wait_task.done():
            self._cue_wait_task.cancel()
        ready = audio_ready
        usable = getattr(capture, "usable_audio", None)
        if (capture is not None and getattr(capture, "bluetooth_microphone", False)
                and usable is not None and not usable.is_set()):
            cue_ready = asyncio.Event()

            async def wait_bluetooth_cue():
                try:
                    if audio_ready is not None:
                        await audio_ready.wait()
                    elif delay:
                        await asyncio.sleep(delay)
                    if not active():
                        return
                    if not usable.is_set():
                        with suppress(TimeoutError):
                            await asyncio.wait_for(usable.wait(), BLUETOOTH_CUE_TIMEOUT)
                finally:
                    cue_ready.set()

            self._cue_wait_task = asyncio.create_task(wait_bluetooth_cue())
            ready = cue_ready
        self.sounds.play("start", self.capture_sound, delay=delay, while_valid=active, ready=ready)

    async def toggle(self, *, released_at=None, raw=False, printed=None):
        state = self.state
        final_cue = None
        take = self.capture
        try:
            if self.capture is not None:
                job = await self.finish_take(released_at, printed=printed)
                if job is None:
                    resolve_print(printed, {"status": "no-speech"})
                if job is not None and asyncio.current_task() is not self.action:
                    await job.done.wait()
                return
            if (state.status != "ready" or state.draining
                    or getattr(getattr(state, "portable_sdk_capture", None), "busy", False)):
                self.feedback = "Dictation is unavailable while Jaro starts or records audio."
                return
            self.phase = "starting"
            if prewarm := getattr(self.state, "schedule_prewarm", None):
                prewarm()
            self.capture_sound = self.sound
            # An audition or previous completion sound cannot run into the new take.
            await self.sounds.stop()
            await self.audio_control.settle()
            self.folder = TemporaryDirectory(prefix=".dictation-", dir=state.library.root)
            microphone = self.microphone
            position = self.indicator_position
            meter = self.indicator_helper is not None and position != "off"
            self.capture_languages = (self.language,) if self.language else self.language_hints
            self.capture_raw = raw
            self.capture_voice_input = {"noise_cleanup": self.noise_cleanup, "boost": self.boost_microphone}
            if self.only_my_languages and len(self.capture_languages) > 1:
                self.capture_voice_input["only_my_languages"] = True
            self.capture_output = self.vocabulary_entries, self.replacements, self.profiles, self.app_aliases
            self.capture_speech_cleanup = self.speech_cleanup
            if self.speech_cleanup and not raw and (not self.capture_languages or "en" in self.capture_languages or english_only_language(self.capture_languages)):
                if (mgr := self._speech_cleanup_manager()) is not None:
                    mgr.warm()
            self.microphone_fallback = False
            try:
                await self.start_microphone("speech.wav", microphone, meter=meter)
            except CaptureError:
                if not microphone:
                    raise
                await self.start_microphone("fallback.wav", "", meter=meter)
                self.microphone_fallback = True
            self.feedback = ""
            self.phase = "recording"
            self.capture.worker.add_done_callback(self.recording_ended)
            self.start_sound()
            if meter:
                if self.indicator_stop.is_set():
                    await self.stop_indicator()
                if self.indicator_task is None or self.indicator_task.done():
                    self.indicator_stop.clear()
                    self.indicator_task = asyncio.create_task(self.run_indicator(position))
        except CaptureError as failure:
            self.feedback = str(failure)
            resolve_print(printed, {"error": self.feedback})
            final_cue = "error"
        except asyncio.CancelledError:
            resolve_print(printed, {"error": "Dictation canceled."})
            raise
        except Exception:
            logger.exception("Portable dictation failed.")
            self.feedback = "Could not finish the dictation."
            resolve_print(printed, {"error": self.feedback})
            final_cue = "error"
        finally:
            if (self.capture is take or take is None) and (self._capture_phase != "recording" or final_cue):
                await self.clear_capture()
                self.phase = "idle"
                if final_cue:
                    self.sounds.play(final_cue, self.capture_sound, after=self.audio_control.task)

    async def finish_take(self, released_at, *, printed=None):
        self.phase = "transcribing"
        started, captured_at = monotonic(), time()
        capture = self.capture
        vocabulary, replacements, profiles, aliases = self.capture_output
        output = OutputContext(self.application)
        context = None
        if not self.capture_raw and not capture.interrupted:
            read_site = any(profile.target.casefold().startswith("site:") or "rewrite" in profile.steps for profile in profiles)
            context = asyncio.create_task(self.output_context(read_site))
        try:
            if released_at is None:
                await capture.stop()
            else:
                await capture.finish_dictation(released_at)
            restored = self.audio_control.release()
            if context is not None and not capture.interrupted:
                with suppress(OSError, ValueError):
                    output = await context
                context = None
        finally:
            if context is not None:
                context.cancel()
                await asyncio.gather(context, return_exceptions=True)
        if capture.interrupted:
            if not self.recover_interruption():
                return None
        else:
            self.sounds.play("stop", self.capture_sound, after=restored)
        application, host = output.application, output.host
        profile = profile_for(profiles, application, bundle=output.executable, host=host,
                              bundle_name=aliases.get(application.casefold(), ""))
        job = DictationJob(
            self.folder, capture.path, capture.frames, self.capture_languages, self.capture_voice_input,
            (vocabulary, replacements, profile), application,
            self.copy_interrupted_text if capture.interrupted else self.prepare_delivery(raw=self.capture_raw),
            self.capture_sound,
            capture.interrupted, self.microphone_fallback, started, monotonic(), captured_at, asyncio.Event(),
            raw=self.capture_raw, speech_cleanup=getattr(self, "capture_speech_cleanup", False),
            printed=printed, browser_host=host,
        )
        self.folder = None
        try:
            await self.clear_capture(keep_focus=True)
        except BaseException:
            self.drop_job(job)
            raise
        self.jobs.append(job)
        self.phase = "idle"
        if self.output_task is None or self.output_task.done():
            self.output_task = asyncio.create_task(self.process_queue())
        return job

    async def process_queue(self):
        while self.jobs:
            job = self.jobs[0]
            try:
                await self.process_job(job)
            except Exception:
                logger.exception("Portable dictation failed.")
                self.feedback = "Could not finish the dictation."
                resolve_print(job.printed, {"error": self.feedback})
            finally:
                self.committing = False
                self.jobs.popleft()
                self.update_cancel_shortcut()
                if job.folder is not None:
                    job.folder.cleanup()
                try:
                    if not self.jobs and self._capture_phase == "idle" and self.capture is None:
                        self.clear_focus()
                        await self.stop_indicator()
                finally:
                    resolve_print(job.printed, {"error": "Dictation canceled."})
                    job.done.set()

    async def process_job(self, job):
        vocabulary, replacements, profile = job.output
        # None asks the decoder to use the library vocabulary. Raw must explicitly use no terms.
        terms = () if job.raw else (output_vocabulary(vocabulary, profile) or None)
        result = await self.transcribe(self.state, job.path, job.languages, vocabulary=terms, **job.voice)
        raw_text = result["text"]
        text = raw_text
        warnings = ()
        if job.raw:
            text = text.strip()
            result = {**result, "text": text, "raw": raw_text.strip()}
        elif text and (vocabulary or replacements or profile or job.speech_cleanup):
            output_languages = ("en",) if result.get("detectedLanguage") == "en" else job.languages
            output = await transform_output(self.state, text, vocabulary, replacements, profile,
                                            application=job.application, browser_host=job.browser_host, languages=output_languages,
                                            speech_cleanup=job.speech_cleanup)
            text, warnings = output.text, output.warnings
            if not text:
                self.feedback = "Nothing left to paste after applying the output settings."
                resolve_print(job.printed, {"error": self.feedback})
                return
            result = {**result, "text": text, "raw": raw_text.strip()}
        else:
            result = {**result, "raw": raw_text.strip()}
        # Do not send paste shortcuts or play completion cues into a newer capture.
        while self._capture_phase != "idle":
            await self.capture_idle.wait()
        final_cue = None
        if text:
            self.committing = True
            self.update_cancel_shortcut()
            try:
                take_key = await self.admit_history(result, job)
                if job.printed is not None:
                    self.feedback = "Returned dictation to the command."
                    resolve_print(job.printed, {"status": "transcript", "text": text})
                else:
                    self.feedback = await job.delivery(text)
                if self.feedback == PASTE_SENT and job.sound.style in DONE_STYLES and monotonic() - job.stopped >= DONE_DELAY:
                    final_cue = "done"
                history_error = self.history_error if take_key is not None and self.history_error_key == take_key else ""
                self.feedback = " ".join(filter(None, (self.feedback, history_error, *warnings)))
            finally:
                self.committing = False
        else:
            self.feedback = ("Microphone interrupted before Jaro could recover any speech."
                             if job.interrupted else "No speech detected.")
            resolve_print(job.printed, {"status": "no-speech"})
            final_cue = "error"
        if job.microphone_fallback:
            self.feedback = f"{self.feedback} Used the system microphone because the selected one was unavailable.".strip()
        if final_cue:
            self.sounds.play(final_cue, job.sound, after=self.audio_control.task)

    async def stop_indicator(self):
        if self.indicator_task is not None:
            task = self.indicator_task
            self.indicator_stop.set()
            await asyncio.shield(task)
            if self.indicator_task is task:
                self.indicator_task = None

    async def clear_capture(self, *, keep_focus=False):
        if not keep_focus and not self.jobs:
            self.clear_focus()
            await self.stop_indicator()
        self.application = ""
        self.capture_raw = False
        if self.capture is not None:
            capture, self.capture = self.capture, None
            with suppress(OSError):
                await capture.stop()
        if self._cue_wait_task is not None and not self._cue_wait_task.done():
            self._cue_wait_task.cancel()
        self._cue_wait_task = None
        self.audio_control.release()
        self.wake_guard = None
        if self.folder is not None:
            folder, self.folder = self.folder, None
            folder.cleanup()

    async def cancel_capture(self, *, audible=False, include_pending=False):
        play_cancel = audible and self._capture_phase in ("recording", "transcribing")
        self.canceling = True
        self.update_cancel_shortcut()
        try:
            if self.action is not None:
                if self.phase != "delivering":
                    self.action.cancel()
                await asyncio.gather(self.action, return_exceptions=True)
                self.action = None
            await self.sounds.stop()
            await self.clear_capture()
            if include_pending:
                await self.cancel_pending()
            self.phase = "idle"
            if play_cancel:
                self.sounds.play("cancel", self.capture_sound, after=self.audio_control.task)
            else:
                await self.audio_control.settle()
        finally:
            self.canceling = False
            self.update_cancel_shortcut()

    async def cancel_pending(self):
        # Let an in-flight paste reach its delivery acknowledgement during shutdown.
        while len(self.jobs) > 1:
            self.drop_job(self.jobs.pop())
        if self.output_task is not None:
            if not self.committing:
                self.output_task.cancel()
            await asyncio.gather(self.output_task, return_exceptions=True)
            self.output_task = None
        if self.jobs:
            self.drop_job(self.jobs.pop())
        if self.capture is None:
            self.clear_focus()
            await self.stop_indicator()

    @staticmethod
    def drop_job(job):
        if job.folder is not None:
            job.folder.cleanup()
        resolve_print(job.printed, {"error": "Dictation canceled."})
        job.done.set()

    async def cancel_dictation(self):
        if not self.can_cancel:
            return False
        if self._capture_phase != "idle" or not self.jobs:
            await self.cancel_capture(audible=True)
        elif len(self.jobs) > 1:
            self.drop_job(self.jobs.pop())
            self.update_cancel_shortcut()
        else:
            self.canceling = True
            self.update_cancel_shortcut()
            try:
                await self.cancel_pending()
            finally:
                self.canceling = False
                self.update_cancel_shortcut()
        self.feedback = "Dictation canceled."
        return True
