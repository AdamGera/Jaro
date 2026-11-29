import asyncio
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import AsyncMock, patch

from portable_capture import CaptureError
from portable_dictation_history import PortableDictationHistory
from screen_draft import windows_h264_encoder
from windows_annotation import DEFAULT_SHORTCUT, WindowsAnnotationBinding
from windows_screencast import WindowsScreenRecording, capture_encoder, cursor_display


class WindowsAnnotationTests(IsolatedAsyncioTestCase):
    async def test_conflicts_keep_the_active_shortcut_and_persisted_preference(self):
        with TemporaryDirectory() as folder:
            history = PortableDictationHistory(Path(folder))
            history.initialize()
            active_events = asyncio.Queue()
            active_events.put_nowait(b"ready\n")
            active = SimpleNamespace(stdout=SimpleNamespace(readline=active_events.get))
            conflict = SimpleNamespace(stdout=AsyncMock())
            conflict.stdout.readline.return_value = b"conflict\n"
            dictation = SimpleNamespace(shortcut="Ctrl+Shift+P", raw_shortcut="Ctrl+F8", history=history,
                                       spawn=AsyncMock(side_effect=[active, conflict]))
            shortcut = WindowsAnnotationBinding(SimpleNamespace(release=lambda **_: None), dictation)
            with patch("windows_annotation.stop_process", new_callable=AsyncMock) as stop:
                try:
                    await shortcut.configure(enabled=True)
                    with self.assertRaisesRegex(CaptureError, "already registered"):
                        await shortcut.configure(shortcut="Ctrl+Shift+F9")
                    self.assertEqual(history.annotation_shortcut(windows=True), (DEFAULT_SHORTCUT, True))
                    self.assertEqual(history.annotation_shortcut(), ("", False))
                    self.assertEqual(shortcut.shortcut, DEFAULT_SHORTCUT)
                    self.assertTrue(shortcut.status()["enabled"])
                    with self.assertRaisesRegex(CaptureError, "used for Dictation"):
                        await shortcut.configure(shortcut="Ctrl+Shift+P")
                    with self.assertRaisesRegex(CaptureError, "dictation without processing"):
                        await shortcut.configure(shortcut="Ctrl+F8")
                    with self.assertRaisesRegex(CaptureError, "used for Annotate"):
                        shortcut.check_dictation(DEFAULT_SHORTCUT)
                    self.assertIn(conflict, [call.args[0] for call in stop.await_args_list])
                finally:
                    await shortcut.close()

    async def test_notice_failure_prevents_encoder_and_draft(self):
        with TemporaryDirectory() as folder:
            notice = SimpleNamespace(show=AsyncMock(side_effect=CaptureError("Could not show control.")),
                                     close=AsyncMock(), required=True)
            take = WindowsScreenRecording(Path(folder), "display", "20002:0", True, notice=notice)
            take.run_encoder = AsyncMock()
            with patch("windows_screencast.helper_path", return_value=Path("fixture")):
                await take.record()
            self.assertEqual(take.phase, "error")
            self.assertEqual(take.error, "Could not show control.")
            take.run_encoder.assert_not_awaited()
            self.assertFalse(take.draft.folder.exists())
            notice.close.assert_awaited_once()

    async def test_shortcut_target_is_a_display(self):
        with patch("windows_screencast.output", return_value=b"20002:0\r\n") as reply:
            self.assertEqual(await cursor_display(), "20002:0")
            reply.assert_awaited_once_with("cursor-display")
        with patch("windows_screencast.output", return_value=b"20002:12345\r\n"):
            with self.assertRaisesRegex(CaptureError, "display under the pointer"):
                await cursor_display()

    def test_screen_encoder_falls_back_when_listed_media_foundation_cannot_encode(self):
        def advertised(prefer_software=False):
            return "libopenh264" if prefer_software else "h264_mf"

        with (patch("windows_screencast.windows_h264_encoder", side_effect=advertised),
              patch("windows_screencast.subprocess.CREATE_NO_WINDOW", 0, create=True),
              patch("windows_screencast.subprocess.run") as probe):
            self.assertEqual(capture_encoder(), "h264_mf")
            command = probe.call_args.args[0]
            self.assertEqual(command[command.index("-c:v") + 1], "h264_mf")
            self.assertEqual(len(probe.call_args.kwargs["input"]), 1280 * 720 * 3 // 2)
            for error in (subprocess.CalledProcessError(1, command), subprocess.TimeoutExpired(command, 5)):
                with self.subTest(error=type(error).__name__):
                    probe.side_effect = error
                    self.assertEqual(capture_encoder(), "libopenh264")

    async def test_screen_stop_during_encoder_check_does_not_open_capture(self):
        checking, release = asyncio.Event(), asyncio.Event()

        async def choose(_probe):
            checking.set()
            await release.wait()
            return "libopenh264"

        with (TemporaryDirectory() as folder,
              patch("windows_screencast.asyncio.to_thread", side_effect=choose),
              patch("windows_screencast.asyncio.create_subprocess_exec") as launch):
            take = WindowsScreenRecording(Path(folder), "display", "20002:0")
            check = asyncio.create_task(take.run_encoder(Path("fixture"), None))
            await checking.wait()
            take.request_stop()
            release.set()
            await check
            self.assertEqual(take.phase, "cancelled")
            launch.assert_not_called()

    @skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires FFmpeg")
    async def test_screen_source_eof_keeps_the_captured_video_and_explains_the_stop(self):
        encoder = windows_h264_encoder(prefer_software=True)
        if encoder is None:
            self.skipTest("requires a software H.264 encoder")
        helper = Path("fixture-screen-helper")
        capture = """
import os, struct, sys, threading
done = threading.Event()
def stop():
    os.read(sys.stdin.fileno(), 1)
    done.set()
threading.Thread(target=stop, daemon=True).start()
sys.stdout.buffer.write(struct.pack("<IIq", 64, 64, 100000))
frame = bytes(64 * 64 * 4)
for _ in range(40):
    sys.stdout.buffer.write(frame)
    sys.stdout.flush()
    if done.wait(1 / 24):
        break
"""
        spawn = asyncio.create_subprocess_exec

        async def launch(executable, *args, **kwargs):
            if executable == helper:
                return await spawn(sys.executable, "-c", capture, **kwargs)
            return await spawn(executable, *args, **kwargs)

        with (TemporaryDirectory() as folder,
              patch("windows_screencast.helper_path", return_value=helper),
              patch("windows_screencast.windows_h264_encoder", return_value=encoder),
              patch("windows_screencast.subprocess.CREATE_NO_WINDOW", 0, create=True),
              patch("windows_screencast.asyncio.create_subprocess_exec", side_effect=launch)):
            take = WindowsScreenRecording(Path(folder), "window", "20002:42")
            await asyncio.wait_for(take.record(), 12)
            diagnostics = take.draft.movie.with_suffix(".log").read_text(errors="replace")
            self.assertEqual(take.status()["phase"], "recorded", diagnostics)
            self.assertIn("The Windows screen source stopped", take.status()["error"])
            self.assertIn("save the captured portion", take.status()["error"])
            movie, duration = await take.draft.prepare_movie()
            self.assertTrue(movie.is_file())
            self.assertGreater(duration, 1)
