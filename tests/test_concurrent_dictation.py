import asyncio
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import threading
from time import monotonic, time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4
import wave

from linux_dictation import LinuxDictation
from portable_audio_control import AudioPreferences
from portable_capture import PortableRecording, VOICE_FRAME
from portable_dictation import DictationJob, PASTE_SENT, PortableDictation, recording_system_audio
from portable_dictation_history import PortableDictationHistory
from portable_tray import MeetingTray
from saved_meetings import resolve_speaker_label
from screen_draft import ScreenDraft
from server import (begin_portable_recording, portable_capture_busy, portable_recording_busy,
                    run_portable_meeting_command, start_screen_take)
from windows_dictation import WindowsDictation


class _FakeHistory:
    def shortcut_enabled(self, *, portal=False):
        return True

    def status(self, key=None, *, required=False):
        return {"terminal": False, "clearEpoch": 0, "retention": 7, "revision": 1}, True

    def microphone(self):
        return ""

    def language(self):
        return ""

    def voice_input(self):
        return {"noiseCleanup": False, "boostMicrophone": False}

    def output_preferences(self):
        return [], "", ""

    def indicator_position(self):
        return "off"

    def sound_preferences(self):
        return None

    def audio_preferences(self):
        return AudioPreferences(behavior="mute", percent=20)

    def linux_shortcut_mode(self):
        return "tap"

    def desktop_shortcut(self, *, windows=False, raw=False):
        return None

    def windows_shortcut_mode(self):
        return "hold"


class _FakeAudioControl:
    modes = ["none", "mute", "lower", "pause"]

    def __init__(self):
        self.begun = []
        self.while_valids = []
        self.released = 0
        self.settled = 0
        self.task = None

    def begin(self, settings, *, delay=0, while_valid=None):
        self.begun.append(settings.behavior)
        self.while_valids.append(while_valid)
        return None

    def release(self):
        self.released += 1
        return None

    async def settle(self):
        self.settled += 1
        self.released += 1
        return None


class _FakeSounds:
    available = False

    async def stop(self):
        return None

    def play(self, *args, **kwargs):
        return None


class _FakeCapture:
    def __init__(self, path, mode="mic"):
        self.path = path
        self.mode = mode
        self.frames = 16000
        self.interrupted = False
        self.levels = (0.2,)
        self.measure_level = False
        self.dictation = False
        self.worker = asyncio.get_running_loop().create_future()

    async def start(self):
        return None

    async def stop(self):
        if not self.worker.done():
            self.worker.set_result(None)


class _FakeStdin:
    def __init__(self):
        self.messages = []

    def write(self, data):
        self.messages.append(data.decode("utf-8"))

    async def drain(self):
        return None

    def close(self):
        return None


class ConcurrentDictationTests(unittest.IsolatedAsyncioTestCase):
    async def _make_state(self, *, recording_mode=None, screencast_audio=None, hold_lock=False):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        recording = SimpleNamespace(mode=recording_mode, meeting=recording_mode == "both") if recording_mode else None
        screencast = (SimpleNamespace(draft=ScreenDraft(Path(temp.name) / "screen", "display", screencast_audio))
                      if screencast_audio is not None else None)
        state = SimpleNamespace(
            status="ready",
            draining=False,
            library=SimpleNamespace(root=Path(temp.name)),
            portable_recording=recording,
            portable_recording_dir=Path(temp.name),
            screen_draft_dir=Path(temp.name),
            portable_screencast=screencast,
            portable_recording_lock=asyncio.Lock(),
            portable_sdk_capture=SimpleNamespace(busy=False),
            portable_dictation=None,
            portable_recorder=lambda key, path, mode, **kw: _FakeCapture(path, mode),
            portable_meeting_recorder=lambda key, path, mode, **kw: _FakeCapture(path, mode),
            jobs=set(),
        )
        if hold_lock:
            await state.portable_recording_lock.acquire()
        return state

    async def _make_dictation(self, *, recording_mode=None, screencast_audio=None, hold_lock=False, cls=PortableDictation):
        state = await self._make_state(
            recording_mode=recording_mode, screencast_audio=screencast_audio, hold_lock=hold_lock
        )
        dictation = cls(state, lambda *a, **kw: None, _FakeHistory())
        dictation.audio_control = _FakeAudioControl()
        dictation.sounds = _FakeSounds()
        dictation.audio_preferences = AudioPreferences(behavior="mute", percent=20)
        state.portable_dictation = dictation
        return state, dictation

    async def test_shortcut_waits_for_fresh_microphone_audio_after_a_failed_open(self):
        for platform in (LinuxDictation, WindowsDictation):
            for scenario in ("reopen", "release", "second failure"):
                with self.subTest(platform=platform.__name__, scenario=scenario):
                    state, dictation = await self._make_dictation(cls=platform)
                    dictation.shortcut_mode = "hold"
                    first_closed = asyncio.Event()
                    attempts = []
                    pcm = b"\x12\x34" * VOICE_FRAME

                    class Recorder(PortableRecording):
                        async def spawn(self):
                            attempts.append(self)
                            script = (
                                f"import sys, time; sys.stdout.buffer.write({pcm!r}); "
                                "sys.stdout.buffer.flush(); time.sleep(30)"
                                if len(attempts) == 2 and scenario == "reopen" else "pass"
                            )
                            return await asyncio.create_subprocess_exec(
                                sys.executable, "-c", script, stdout=asyncio.subprocess.PIPE
                            )

                        async def stop(self):
                            await super().stop()
                            if len(attempts) == 1:
                                first_closed.set()

                    state.portable_recorder = Recorder
                    self.addAsyncCleanup(dictation.cancel_capture)
                    delay = 30 if scenario == "release" else .01
                    with patch("portable_dictation.MICROPHONE_RETRY_DELAY", delay):
                        if platform is WindowsDictation:
                            await dictation.handle_event("start 12 34 56 Editor.exe")
                        else:
                            dictation.shortcut_edge(True)
                        pending = dictation.action
                        await asyncio.wait_for(first_closed.wait(), 2)
                        if scenario == "release":
                            self.assertEqual(dictation.phase, "starting")
                            if platform is WindowsDictation:
                                await dictation.handle_event("finish")
                            else:
                                dictation.shortcut_edge(False)
                                await asyncio.wait_for(dictation.discard_task, 2)
                            self.assertTrue(pending.cancelled())
                            self.assertEqual(len(attempts), 1)
                        else:
                            await asyncio.wait_for(asyncio.shield(pending), 2)
                            self.assertEqual(len(attempts), 2)
                        if scenario == "reopen":
                            self.assertEqual(dictation.phase, "recording")
                            with wave.open(str(dictation.capture.path), "rb") as recording:
                                self.assertEqual(recording.readframes(VOICE_FRAME * 2), pcm)
                        else:
                            self.assertEqual(dictation.phase, "idle")
                            self.assertEqual(list(state.library.root.iterdir()), [])
                            self.assertFalse(dictation.jobs)
                        await dictation.cancel_capture()

    async def test_dictation_starts_during_meeting_session_or_annotate_without_lock_wait(self):
        cases = (
            ("both", None, True, False),
            ("mic", None, False, True),
            ("system", None, True, False),
            (None, ("mic",), True, True),
            (None, ("mic", "system"), True, False),
        )
        for recording_mode, screencast_audio, hold_lock, expect_audio_control in cases:
            state, dictation = await self._make_dictation(
                recording_mode=recording_mode, screencast_audio=screencast_audio, hold_lock=hold_lock
            )
            await asyncio.wait_for(dictation.toggle(), timeout=0.5)
            self.assertEqual(dictation.phase, "recording")
            self.assertIsNotNone(dictation.capture)
            # Suppress ducking/muting/pausing whenever system audio is being recorded (meeting, session, or annotate).
            expected = ["mute"] if expect_audio_control else []
            self.assertEqual(dictation.audio_control.begun, expected)
            self.assertEqual(recording_system_audio(state), not expect_audio_control)
            await dictation.cancel_capture()

    async def test_computer_audio_capture_releases_existing_dictation_playback_effect(self):
        from unittest.mock import AsyncMock, patch

        # 1. Dictation starts first (mutes playback), then a system/both Session starts -> releases playback effect.
        for mode, expect_settle in (("mic", 0), ("system", 1), ("both", 1)):
            state, dictation = await self._make_dictation()
            await dictation.toggle()
            self.assertEqual(dictation.audio_control.begun, ["mute"])
            self.assertTrue(dictation.audio_control.while_valids[-1]())
            settled_before = dictation.audio_control.settled
            with patch("server.start_job", side_effect=lambda s, coro: (coro.close(), None)[1]), \
                 patch("recording_power.keep_awake_until", lambda *a, **kw: None), \
                 patch("server.schedule_prewarm", lambda *a, **kw: None):
                await begin_portable_recording(state, mode, False, ())
            self.assertEqual(dictation.audio_control.settled - settled_before, expect_settle)
            if expect_settle:
                self.assertFalse(dictation.audio_control.while_valids[-1]())
            await dictation.cancel_capture()

        # 2. Dictation starts first (mutes playback), then Annotate starts with computer_audio=True -> releases effect.
        for computer_audio, expect_settle in ((False, 0), (True, 1)):
            state, dictation = await self._make_dictation()
            await dictation.toggle()
            self.assertEqual(dictation.audio_control.begun, ["mute"])
            settled_before = dictation.audio_control.settled

            class _FakeScreenTake:
                def __init__(self, staging, source, mic, comp, **kw):
                    audio = tuple(n for n, on in (("mic", mic), ("system", comp)) if on)
                    self.draft = ScreenDraft(Path(staging) / "screen", source, audio)

                async def record(self):
                    return None

                def status(self):
                    return {"phase": "recording"}

            fake_linux_screencast = SimpleNamespace(supported=lambda: True, ScreenRecording=_FakeScreenTake)
            fake_linux_x11 = SimpleNamespace(x11_session=lambda: True, recording_target=lambda area: area)
            fake_windows_screencast = SimpleNamespace(
                validate_target=AsyncMock(),
                WindowsScreenRecording=lambda staging, source, target, mic, comp, **kw:
                    _FakeScreenTake(staging, source, mic, comp, **kw),
            )
            with patch("server.require_annotation", lambda: None), \
                 patch("server.annotation_storage.capture_location", lambda db: None), \
                 patch("server.start_job", side_effect=lambda s, coro: (coro.close(), None)[1]), \
                 patch.dict(sys.modules, {"linux_screencast": fake_linux_screencast, "linux_x11": fake_linux_x11,
                                          "windows_screencast": fake_windows_screencast}), \
                 patch.object(state.library, "connection", create=True):
                await start_screen_take(state, "display", True, computer_audio, "")
            self.assertEqual(dictation.audio_control.settled - settled_before, expect_settle)
            if expect_settle:
                self.assertTrue(recording_system_audio(state))
                self.assertFalse(dictation.audio_control.while_valids[-1]())
            await dictation.cancel_capture()

    async def test_dictation_preserves_computer_audio_while_the_recorder_opens(self):
        state, dictation = await self._make_dictation()
        opening = asyncio.Event()

        class OpeningCapture(_FakeCapture):
            async def start(self):
                opening.set()
                await asyncio.Event().wait()

        state.portable_recorder = lambda key, path, mode, **kwargs: (
            OpeningCapture(path, mode) if mode == "both" else _FakeCapture(path, mode)
        )
        starting = asyncio.create_task(begin_portable_recording(state, "both", False, ()))
        try:
            await asyncio.wait_for(opening.wait(), 1)
            await asyncio.wait_for(dictation.toggle(), 1)
            self.assertEqual(dictation.phase, "recording")
            self.assertEqual(dictation.audio_control.begun, [])
        finally:
            starting.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await starting
            await dictation.cancel_capture()
        self.assertFalse(recording_system_audio(state))

    async def test_linux_command_starts_during_meeting_session_or_annotate(self):
        for recording_mode, screencast_audio in (("both", None), ("mic", None), ("system", None), (None, ("mic",))):
            _, dictation = await self._make_dictation(
                recording_mode=recording_mode, screencast_audio=screencast_audio, cls=LinuxDictation
            )
            dictation.enabled = True
            phase = await dictation.run_command("start")
            self.assertEqual(phase, "starting")
            await asyncio.wait_for(dictation.action, timeout=0.5)
            self.assertEqual(dictation.phase, "recording")
            await dictation.cancel_capture()

    async def test_windows_command_starts_during_meeting_session_or_annotate(self):
        for recording_mode, screencast_audio in (("both", None), ("mic", None), ("system", None), (None, ("mic",))):
            _, dictation = await self._make_dictation(
                recording_mode=recording_mode, screencast_audio=screencast_audio, cls=WindowsDictation
            )
            dictation.listener = SimpleNamespace(stdin=_FakeStdin())

            async def fake_focus(*, recovery=False):
                return None

            dictation.request_command_focus = fake_focus
            result = await dictation.run_command("start")
            self.assertEqual(result, {"status": "starting"})
            await asyncio.wait_for(dictation.action, timeout=0.5)
            self.assertEqual(dictation.phase, "recording")
            await dictation.cancel_capture()

    async def test_recording_busy_tray_and_meeting_status_allow_start_during_dictation(self):
        state, dictation = await self._make_dictation()
        await dictation.toggle()
        self.assertTrue(dictation.busy)
        self.assertFalse(portable_recording_busy(state))
        self.assertTrue(portable_capture_busy(state))

        state.portable_calls = SimpleNamespace(transition=asyncio.Lock(), active=None)
        status = await run_portable_meeting_command(state, SimpleNamespace(action="status", title=""))
        self.assertEqual(status, {"phase": "idle"})

        tray = MeetingTray(
            state,
            state.library.root,
            lambda: portable_recording_busy(state),
            lambda: None,
            lambda: None,
            shutdown_busy=lambda: portable_capture_busy(state),
        )
        phase, _ = tray.meeting_view()
        self.assertEqual(phase, "idle")
        self.assertTrue(tray.shutdown_busy())
        await dictation.cancel_capture()

    @unittest.skipIf(sys.platform == "win32", "The macOS bridge uses POSIX file locks.")
    async def test_mac_bridge_unifies_sessions_meetings_and_dictation_on_warm_worker(self):
        desktop_dir = str(Path(__file__).resolve().parents[1] / "desktop")
        if desktop_dir not in sys.path:
            sys.path.insert(0, desktop_dir)
        import mac_bridge

        with TemporaryDirectory() as folder:
            root = Path(folder)
            bridge = mac_bridge.MacBridge(Path("/tmp"), None)
            bridge.root = root
            created_stages = {}

            async def fake_api(method, path, **kwargs):
                if method == "GET" and path == "status":
                    return {"status": "ready"}
                if method == "POST" and path == "native/staging":
                    stage_id = str(uuid4())
                    wav_path = root / f"{stage_id}.wav"
                    wav_path.write_bytes(b"RIFF" + b"\x00" * 40)
                    params = kwargs.get("params") or {}
                    suffix = ".dictation" if params.get("dictation") else ".recording"
                    wav_path.with_suffix(suffix).write_bytes(b"")
                    created_stages[stage_id] = wav_path
                    return {"id": stage_id, "path": str(wav_path)}
                if method == "DELETE" and path.startswith("native/staging/"):
                    return {}
                raise AssertionError(f"Unexpected API call: {method} {path}")

            bridge.api = fake_api
            open_calls = []
            close_calls = []

            def make_worker(options=(), *, on_demand=False):
                child = SimpleNamespace(returncode=None, stdin=_FakeStdin(), terminate=lambda: None)
                worker = mac_bridge.WarmWorker(child, options, on_demand=on_demand)
                worker.reader = asyncio.get_running_loop().create_future()
                return worker

            async def fake_open_warm(options, *, on_demand=False):
                open_calls.append((options, on_demand))
                bridge.warm_worker = make_worker(options, on_demand=on_demand)
                return bridge.warm_worker

            async def fake_close_warm():
                close_calls.append(bridge.warm_worker)
                bridge.warm_worker = None

            async def fake_record_events(slot, take):
                return None

            bridge.open_warm = fake_open_warm
            bridge.close_warm = fake_close_warm
            bridge.record_events = fake_record_events

            # 1. With an already-warm worker (Keep Mic Ready ON), starting a mic or both Session reuses it with zero reopen.
            existing = bridge.warm_worker = make_worker((), on_demand=False)
            await bridge.record({"mode": "both", "live": True, "languages": []})
            self.assertEqual(open_calls, [])
            self.assertEqual(close_calls, [])
            rec_take = bridge.captures["recording"]
            self.assertIs(rec_take.child, existing.child)
            self.assertIsNotNone(rec_take.warm_events)
            self.assertIn("sharedRecording", rec_take.state)
            session_msg = json.loads(existing.child.stdin.messages[-1])
            self.assertEqual(session_msg["mode"], "both")
            self.assertFalse(session_msg["retainSources"])

            # 2. Global dictation during that active Session shares the exact same warm worker with pre-roll.
            await bridge.record({"dictation": str(uuid4()), "global": True, "languages": []})
            self.assertEqual(open_calls, [])
            self.assertEqual(close_calls, [])
            dict_take = bridge.captures["dictation"]
            self.assertIs(dict_take.child, existing.child)
            dict_msg = json.loads(existing.child.stdin.messages[-1])
            self.assertTrue(dict_msg["preRoll"])

            # Clean up both slots.
            for slot in list(bridge.captures):
                bridge.captures.pop(slot).marker.close()
            existing.meeting = None
            existing.events = None

            # 3. Starting dictation first, then a mic Session, shares the exact same warm worker too.
            await bridge.record({"dictation": str(uuid4()), "languages": []})
            await bridge.record({"mode": "mic", "live": True, "languages": []})
            self.assertEqual(open_calls, [])
            self.assertIs(bridge.captures["recording"].child, bridge.captures["dictation"].child)
            mic_msg = json.loads(existing.child.stdin.messages[-1])
            self.assertEqual(mic_msg["mode"], "mic")
            self.assertFalse(mic_msg["retainSources"])

            # Clean up.
            for slot in list(bridge.captures):
                bridge.captures.pop(slot).marker.close()

    def test_resolve_speaker_label_handles_corrupt_tables_gracefully(self):
        self.assertEqual(resolve_speaker_label(1, {"1": "  Priya   Nair  "}), "Priya Nair")
        self.assertEqual(resolve_speaker_label(2, {2: "Sam"}), "Sam")
        self.assertEqual(resolve_speaker_label(2, {"2": "   "}), "Speaker 2")
        self.assertEqual(resolve_speaker_label(3, {"3": 12345}), "Speaker 3")
        self.assertEqual(resolve_speaker_label(4, "not-a-dict"), "Speaker 4")
        self.assertIsNone(resolve_speaker_label(None, {"1": "Priya"}))

    def _make_job(self, root, delivery, *, printed=None, captured_at=None):
        import os
        folder = TemporaryDirectory(prefix=".dictation-", dir=root)
        wav_path = Path(folder.name) / "speech.wav"
        with wave.open(str(wav_path), "wb") as writer:
            writer.setparams((1, 2, 16_000, 0, "NONE", ""))
            writer.writeframes(b"\x10\x02" * 1600)
        os.chmod(wav_path, 0o600)
        return DictationJob(
            folder=folder, path=wav_path, frames=1600, languages=(), voice={},
            output=([], "", None), application="Editor", delivery=delivery,
            sound=PortableDictation.__init__ and None,
            interrupted=False, microphone_fallback=False,
            started=monotonic(), stopped=monotonic(), captured_at=captured_at or time(),
            done=asyncio.Event(), printed=printed,
        )

    async def test_async_history_lane_unblocks_paste_and_print_preserves_order_and_drains_on_close(self):
        state = await self._make_state()
        history = PortableDictationHistory(state.library.root)
        history.initialize()
        transcripts = iter(["First take.", "Second take.", "Printed take."])

        async def transcribe(*_args, **_kwargs):
            return {"text": next(transcripts), "inferenceMs": 25}

        dictation = PortableDictation(state, transcribe, history)
        dictation.enabled = True
        dictation.audio_control = _FakeAudioControl()
        dictation.sounds = _FakeSounds()

        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        release = threading.Event()
        recorded_order = []
        original_record = history.record

        def blocked_record(entry, audio=None, **kwargs):
            if not entered.is_set():
                loop.call_soon_threadsafe(entered.set)
                release.wait(timeout=5)
            recorded_order.append(entry["text"])
            return original_record(entry, audio, **kwargs)

        delivered = []

        async def deliver(text):
            delivered.append(text)
            return PASTE_SENT

        with patch.object(history, "record", side_effect=blocked_record):
            job1 = self._make_job(state.library.root, deliver, captured_at=time() - 2)
            job1.sound = dictation.sound
            job2 = self._make_job(state.library.root, deliver, captured_at=time() - 1)
            job2.sound = dictation.sound
            print_reply = asyncio.get_running_loop().create_future()
            job3 = self._make_job(state.library.root, deliver, printed=print_reply, captured_at=time())
            job3.sound = dictation.sound
            temp_dirs = [Path(job.folder.name) for job in (job1, job2, job3)]

            # All three jobs must deliver/print without blocking on the stalled SQLite writer.
            await asyncio.wait_for(dictation.process_job(job1), timeout=0.5)
            await asyncio.wait_for(dictation.process_job(job2), timeout=0.5)
            await asyncio.wait_for(dictation.process_job(job3), timeout=0.5)
            self.assertEqual(delivered, ["First take.", "Second take."])
            self.assertEqual(await print_reply, {"status": "transcript", "text": "Printed take."})
            # Process-local Paste Last reflects the latest non-printed take immediately.
            self.assertEqual(dictation.snapshot()["text"], "Second take.")
            # Temporary audio folders stay alive while queued in the background lane.
            self.assertTrue(all(path.exists() for path in temp_dirs))
            await asyncio.wait_for(entered.wait(), timeout=1)

            # Closing (quit/update) drains all pending writes cleanly before returning.
            closing = asyncio.create_task(dictation.close())
            await asyncio.sleep(0.02)
            self.assertFalse(closing.done())
            release.set()
            await asyncio.wait_for(closing, timeout=2)

        self.assertEqual(recorded_order, ["First take.", "Second take.", "Printed take."])
        self.assertTrue(all(not path.exists() for path in temp_dirs))
        entries = history.page(legacy=True, include_audio=True)["entries"]
        self.assertEqual([entry["text"] for entry in entries], ["Printed take.", "Second take.", "First take."])
        self.assertTrue(all("audioExpiresAt" in entry for entry in entries))

    async def test_async_history_lane_handles_retention_off_cli_clear_and_write_failures(self):
        state = await self._make_state()
        history = PortableDictationHistory(state.library.root)
        history.initialize()
        responses = []

        async def transcribe(*_args, **_kwargs):
            return {"text": responses.pop(0), "inferenceMs": 15}

        dictation = PortableDictation(state, transcribe, history)
        dictation.enabled = True
        dictation.audio_control = _FakeAudioControl()
        dictation.sounds = _FakeSounds()

        async def deliver(_text):
            return PASTE_SENT

        # 1. Retention disabled: Paste Last remains available while pending and after commit.
        history.configure(retention=0)
        responses.append("Private take.")
        job = self._make_job(state.library.root, deliver)
        job.sound = dictation.sound
        await dictation.process_job(job)
        self.assertEqual(dictation.snapshot()["text"], "Private take.")
        await dictation.drain_history()
        self.assertEqual(dictation.snapshot()["text"], "Private take.")
        self.assertEqual(history.page(legacy=True)["entries"], [])

        # 2. Clear routed through the engine while a write is queued: pre-clear item discarded, post-clear saved.
        history.configure(retention=7)
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        release = threading.Event()
        original_record = history.record

        def gate_first(entry, audio=None, **kwargs):
            if entry["text"] == "Before CLI clear.":
                loop.call_soon_threadsafe(entered.set)
                release.wait(timeout=5)
            return original_record(entry, audio, **kwargs)

        with patch.object(history, "record", side_effect=gate_first):
            responses.append("Before CLI clear.")
            pre = self._make_job(state.library.root, deliver, captured_at=time() - 1)
            pre.sound = dictation.sound
            await dictation.process_job(pre)
            await asyncio.wait_for(entered.wait(), timeout=1)
            # Clear through the engine authority while the queued write is blocked.
            clearing = asyncio.create_task(dictation.clear_history())
            await asyncio.sleep(0)
            responses.append("After CLI clear.")
            post = self._make_job(state.library.root, deliver, captured_at=time())
            post.sound = dictation.sound
            await dictation.process_job(post)
            release.set()
            await clearing
            await dictation.drain_history()

        self.assertEqual([entry["text"] for entry in history.page(legacy=True)["entries"]], ["After CLI clear."])
        self.assertEqual(dictation.snapshot()["text"], "After CLI clear.")

        # 3. Transient failure retries and succeeds with WAV intact.
        attempts = {"count": 0}

        def fail_once(entry, audio=None, **kwargs):
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise sqlite3.OperationalError("database is locked")
            return original_record(entry, audio, **kwargs)

        with patch("portable_dictation.HISTORY_RETRY_DELAY", 0.005), \
             patch.object(history, "record", side_effect=fail_once):
            responses.append("Transient retry.")
            retried = self._make_job(state.library.root, deliver)
            retried.sound = dictation.sound
            await dictation.process_job(retried)
            await dictation.drain_history()

        self.assertEqual(attempts["count"], 2)
        self.assertEqual(dictation.feedback, PASTE_SENT)
        saved_texts = [entry["text"] for entry in history.page(legacy=True, include_audio=True)["entries"]]
        self.assertIn("Transient retry.", saved_texts)

        # 4. Permanent write failure attributes feedback to its take and preserves Paste Last.
        with patch("portable_dictation.HISTORY_RETRY_DELAY", 0.005), \
             patch.object(history, "record", side_effect=sqlite3.OperationalError("disk full")), \
             self.assertLogs("portable_dictation", level="WARNING"):
            responses.append("Unsaved due to disk.")
            failed = self._make_job(state.library.root, deliver)
            failed.sound = dictation.sound
            await dictation.process_job(failed)
            await dictation.drain_history()

        self.assertIn("Could not save dictation history.", dictation.feedback)
        self.assertEqual(dictation.snapshot()["text"], "Unsaved due to disk.")

        # 5. Two concurrent Clears + NO snapshot/status refresh before the next take:
        #    both Clears serialize in order and the next take is retained in History and Paste Last.
        await asyncio.gather(dictation.clear_history(), dictation.clear_history())
        responses.append("Retained after double clear.")
        after_clear = self._make_job(state.library.root, deliver, captured_at=time() + 1)
        after_clear.sound = dictation.sound
        await dictation.process_job(after_clear)
        await dictation.drain_history()
        self.assertEqual([entry["text"] for entry in history.page(legacy=True)["entries"]],
                         ["Retained after double clear."])
        self.assertEqual(dictation.snapshot()["text"], "Retained after double clear.")

        # 6. A failed Clear surfaces its error and does NOT poison the next take.
        with patch("portable_dictation.HISTORY_RETRY_DELAY", 0.005), \
             patch.object(history, "_remove_with_epoch", side_effect=PermissionError("read-only")):
            with self.assertRaises(PermissionError):
                await dictation.clear_history()
        responses.append("Survives failed clear.")
        after_failed_clear = self._make_job(state.library.root, deliver, captured_at=time() + 2)
        after_failed_clear.sound = dictation.sound
        await dictation.process_job(after_failed_clear)
        await dictation.drain_history()
        saved_after_fail = [entry["text"] for entry in history.page(legacy=True)["entries"]]
        self.assertEqual(saved_after_fail[0], "Survives failed clear.")
        self.assertEqual(dictation.snapshot()["text"], "Survives failed clear.")

    async def test_busy_history_exclusive_lock_after_clear_delivers_immediately_and_retains_take(self):
        state = await self._make_state()
        history = PortableDictationHistory(state.library.root)
        history.initialize()

        async def transcribe(*_args, **_kwargs):
            return {"text": "Delivered under lock.", "inferenceMs": 12}

        dictation = PortableDictation(state, transcribe, history)
        dictation.enabled = True
        dictation.audio_control = _FakeAudioControl()
        dictation.sounds = _FakeSounds()

        delivered = []

        async def deliver(text):
            delivered.append(text)
            return PASTE_SENT

        # Hold a real SQLite EXCLUSIVE write lock while Clear and the next take arrive (no snapshot).
        lock_conn = sqlite3.connect(history.path, isolation_level=None)
        try:
            lock_conn.execute("BEGIN EXCLUSIVE")
            clear_task = asyncio.create_task(dictation.clear_history())
            await asyncio.sleep(0)
            job = self._make_job(state.library.root, deliver, captured_at=time())
            job.sound = dictation.sound
            started = monotonic()
            await dictation.process_job(job)
            delivery_elapsed = monotonic() - started
            # Delivery must never stall on a locked History database or pending Clear.
            self.assertEqual(delivered, ["Delivered under lock."])
            self.assertLess(delivery_elapsed, 0.25)
            await asyncio.sleep(0.15)
            lock_conn.execute("ROLLBACK")
        finally:
            lock_conn.close()

        await clear_task
        await dictation.drain_history()
        self.assertEqual([entry["text"] for entry in history.page(legacy=True)["entries"]],
                         ["Delivered under lock."])
        self.assertEqual(dictation.snapshot()["text"], "Delivered under lock.")

    async def test_cleared_take_never_returns_to_paste_last_when_db_locks_after_reject(self):
        state = await self._make_state()
        history = PortableDictationHistory(state.library.root)
        history.initialize()

        async def transcribe(*_args, **_kwargs):
            return {"text": "Must stay cleared.", "inferenceMs": 10}

        dictation = PortableDictation(state, transcribe, history)
        dictation.enabled = True
        dictation.audio_control = _FakeAudioControl()
        dictation.sounds = _FakeSounds()

        async def deliver(_text):
            return PASTE_SENT

        original_record = history.record
        lock_conn = sqlite3.connect(history.path, isolation_level=None, check_same_thread=False)
        status_calls = []

        def clear_reject_then_lock(entry, audio=None, *, clear_epoch=None):
            history.remove()
            result = original_record(entry, audio, clear_epoch=clear_epoch)
            # Immediately hold an exclusive SQLite lock right after the rejecting transaction.
            lock_conn.execute("BEGIN EXCLUSIVE")
            return result

        try:
            with patch.object(history, "record", side_effect=clear_reject_then_lock), \
                 patch.object(history, "status", side_effect=lambda *a, **kw: status_calls.append(1) or (_ for _ in ()).throw(sqlite3.OperationalError("database is locked"))):
                job = self._make_job(state.library.root, deliver, captured_at=time())
                job.sound = dictation.sound
                await dictation.process_job(job)
                await dictation.drain_history()
            # No follow-up status read should have been needed after record() returned the epoch.
            self.assertEqual(status_calls, [])
            lock_conn.execute("ROLLBACK")
        finally:
            lock_conn.close()

        self.assertEqual(history.page(legacy=True)["entries"], [])
        self.assertEqual(dictation.snapshot()["text"], "")

    async def test_backward_clock_jump_after_clear_still_retains_new_take(self):
        state = await self._make_state()
        history = PortableDictationHistory(state.library.root)
        history.initialize()

        async def transcribe(*_args, **_kwargs):
            return {"text": "Survives clock jump.", "inferenceMs": 14}

        dictation = PortableDictation(state, transcribe, history)
        dictation.enabled = True
        dictation.audio_control = _FakeAudioControl()
        dictation.sounds = _FakeSounds()

        async def deliver(_text):
            return PASTE_SENT

        now = time()
        with patch("portable_dictation_history.time", return_value=now):
            await dictation.clear_history()
        # Simulate a two-minute backward system clock adjustment after Clear with no status refresh.
        earlier = now - 120
        with patch("portable_dictation.time", return_value=earlier), \
             patch("portable_dictation_history.time", return_value=earlier):
            job = self._make_job(state.library.root, deliver, captured_at=earlier)
            job.sound = dictation.sound
            await dictation.process_job(job)
            await dictation.drain_history()
            self.assertEqual([entry["text"] for entry in history.page(legacy=True)["entries"]],
                             ["Survives clock jump."])
            self.assertEqual(dictation.snapshot()["text"], "Survives clock jump.")

    def test_cli_history_clear_routes_to_running_engine_and_falls_back_offline(self):
        import jardctl
        from desktop_owner import desktop_lock, try_desktop_lock, unlock_desktop

        with TemporaryDirectory() as folder:
            root = Path(folder)
            history = PortableDictationHistory(root)
            history.initialize()
            history.record({
                "id": str(uuid4()), "time": time(), "text": "Offline entry", "app": "Editor",
                "seconds": 1.0, "inferenceMs": 10, "totalMs": 20, "kind": "dictation",
            })
            args = SimpleNamespace(
                action="clear", yes=True, json=True, offset=0, oldest_first=False, raw=False, compare=False, text=False,
                query=None, since=None, until=None, app=None, grep=None, search=None, limit=None,
            )
            fake_commands = SimpleNamespace(dispatch_history_clear=lambda r: {"removed": 3, "changed": True, "pasteLastCleared": True})
            with patch.object(jardctl.sys, "platform", "linux"), \
                 patch.object(jardctl, "library_path", return_value=root), \
                 patch.object(jardctl, "_portable_commands", return_value=fake_commands):
                # 1. When Jaro holds the desktop lock, CLI routes Clear to the running engine.
                with desktop_lock(root, create=True) as lock:
                    self.assertTrue(try_desktop_lock(lock))
                    try:
                        with patch("builtins.print") as printed:
                            jardctl.run_history(args)
                        self.assertEqual(json.loads(printed.call_args.args[0])["removed"], 3)
                    finally:
                        unlock_desktop(lock)
                # Entry is still untouched in SQLite because the fake engine handled it.
                self.assertEqual(len(history.page(legacy=True)["entries"]), 1)

                # 2. When Jaro is stopped (lock available), CLI clears offline directly.
                with patch("builtins.print") as printed:
                    jardctl.run_history(args)
                self.assertEqual(json.loads(printed.call_args.args[0])["removed"], 1)
                self.assertEqual(history.page(legacy=True)["entries"], [])

    async def test_failed_clear_under_sqlite_lock_preserves_queued_takes_in_history_and_paste_last(self):
        state = await self._make_state()
        history = PortableDictationHistory(state.library.root)
        history.initialize()
        transcripts = iter(["First queued take.", "Second queued take."])

        async def transcribe(*_args, **_kwargs):
            return {"text": next(transcripts), "inferenceMs": 10}

        dictation = PortableDictation(state, transcribe, history)
        dictation.enabled = True
        dictation.audio_control = _FakeAudioControl()
        dictation.sounds = _FakeSounds()

        async def deliver(_text):
            return PASTE_SENT

        loop = asyncio.get_running_loop()
        first_entered = asyncio.Event()
        release_first = threading.Event()
        original_record = history.record
        original_remove = history._remove_with_epoch
        lock_conn = sqlite3.connect(history.path, isolation_level=None, check_same_thread=False)
        locked = {"active": False}

        def gated_record(entry, audio=None, **kwargs):
            if entry["text"] == "First queued take.":
                loop.call_soon_threadsafe(first_entered.set)
                release_first.wait(timeout=5)
            return original_record(entry, audio, **kwargs)

        def locked_remove(ids=None):
            if not locked["active"]:
                lock_conn.execute("BEGIN EXCLUSIVE")
                locked["active"] = True
            return original_remove(ids)

        try:
            with patch("portable_dictation.HISTORY_RETRY_LIMIT", 0), \
                 patch.object(history, "record", side_effect=gated_record), \
                 patch.object(history, "_remove_with_epoch", side_effect=locked_remove):
                # Shorten SQLite busy timeout on the history connection so the exclusive lock fails promptly.
                orig_connect = sqlite3.connect
                with patch("portable_dictation_history.sqlite3.connect",
                           side_effect=lambda *a, **kw: orig_connect(*a, **{**kw, "timeout": 0.05})):
                    job1 = self._make_job(state.library.root, deliver, captured_at=time() - 1)
                    job1.sound = dictation.sound
                    job2 = self._make_job(state.library.root, deliver, captured_at=time())
                    job2.sound = dictation.sound
                    await dictation.process_job(job1)
                    await asyncio.wait_for(first_entered.wait(), timeout=1)
                    await dictation.process_job(job2)
                    clearing = asyncio.create_task(dictation.clear_history())
                    await asyncio.sleep(0)
                    release_first.set()
                    with self.assertRaises(sqlite3.OperationalError):
                        await clearing
                    await dictation.drain_history()
            if locked["active"]:
                lock_conn.execute("ROLLBACK")
        finally:
            lock_conn.close()

        # Clear failed with database is locked: epoch is unchanged and both takes survive in History and Paste Last.
        self.assertEqual(history.status()[0]["clearEpoch"], 0)
        self.assertEqual([entry["text"] for entry in history.page(legacy=True)["entries"]],
                         ["Second queued take.", "First queued take."])
        self.assertEqual(dictation.snapshot()["text"], "Second queued take.")

        # A subsequent successful Clear removes both takes from History and Paste Last.
        removed = await dictation.clear_history()
        self.assertEqual(removed, 2)
        self.assertEqual(history.status()[0]["clearEpoch"], 1)
        self.assertEqual(history.page(legacy=True)["entries"], [])
        self.assertEqual(dictation.snapshot()["text"], "")

    async def test_bluetooth_cold_startup_gates_start_cue_until_audible_or_timeout(self):
        played = []

        class _RecordingSounds:
            available = True

            async def stop(self):
                return None

            def play(self, cue, _prefs, *, delay=0, while_valid=None, ready=None, after=None):
                async def run():
                    if ready is not None:
                        await ready.wait()
                    if while_valid is not None and not while_valid():
                        return False
                    played.append(cue)
                    return True
                return asyncio.create_task(run())

        # 1. Bluetooth mic holds the cue during digital silence and plays as soon as audible audio arrives.
        state, dictation = await self._make_dictation()
        dictation.sounds = _RecordingSounds()
        dictation.audio_control = _FakeAudioControl()
        dictation.audio_preferences = AudioPreferences(behavior="none", percent=20)
        capture = _FakeCapture(state.library.root / "bt.wav")
        capture.bluetooth_microphone = True
        capture.usable_audio = asyncio.Event()
        state.portable_recorder = lambda key, path, mode, **kw: capture

        await dictation.toggle()
        await asyncio.sleep(0.03)
        self.assertEqual(played, [])
        capture.usable_audio.set()
        await asyncio.sleep(0.03)
        self.assertEqual(played, ["start"])
        await dictation.cancel_capture()

        # 2. Quiet-stream fallback plays the cue after BLUETOOTH_CUE_TIMEOUT if mic stays silent.
        played.clear()
        capture2 = _FakeCapture(state.library.root / "bt2.wav")
        capture2.bluetooth_microphone = True
        capture2.usable_audio = asyncio.Event()
        state.portable_recorder = lambda key, path, mode, **kw: capture2
        with patch("portable_dictation.BLUETOOTH_CUE_TIMEOUT", 0.04):
            await dictation.toggle()
            await asyncio.sleep(0.01)
            self.assertEqual(played, [])
            await asyncio.sleep(0.06)
            self.assertEqual(played, ["start"])
        await dictation.cancel_capture()

        # 3. Canceling before audible audio suppresses the delayed cue.
        played.clear()
        capture3 = _FakeCapture(state.library.root / "bt3.wav")
        capture3.bluetooth_microphone = True
        capture3.usable_audio = asyncio.Event()
        state.portable_recorder = lambda key, path, mode, **kw: capture3
        await dictation.toggle()
        await asyncio.sleep(0.02)
        await dictation.cancel_capture()
        capture3.usable_audio.set()
        await asyncio.sleep(0.02)
        self.assertEqual(played, [])


if __name__ == "__main__":
    unittest.main()
