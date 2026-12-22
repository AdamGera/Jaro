import asyncio
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import numpy as np
import video_editor


class EditorTests(unittest.IsolatedAsyncioTestCase):
    def test_effect_layers(self):
        layer = [1, 1, 20, 20, 500, 1000, 1]
        edits = video_editor.VideoEdits(layers=[layer])
        self.assertEqual(edits.arguments(0, 1200)[-1], "1,1,20,20,500,1000,1")
        with self.assertRaises(ValueError):
            edits.arguments(600, 1200)
        for layers in ([layer] * 13, [layer[:6]], [[*layer[:6], True]], [[90, *layer[1:]]]):
            with self.assertRaises(ValueError):
                video_editor.VideoEdits(layers=layers)

    def test_strict_edits(self):
        for bad in [{"volume": True}, {"mic": -1}, {"zoom": 401}, {"path": "input.mp4"},
                    {"corner": 6}, {"maskWidth": 25, "maskX": 95}, {"brightness": "1"}]:
            with self.assertRaises(ValueError):
                video_editor.VideoEdits(**bad)
        with self.assertRaises(ValueError):
            video_editor.VideoEdits(maskWidth=30, maskHeight=30, maskEnd=1200).arguments(500, 1000)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe") and
                         (os.environ.get("JARO_TEST_VIDEO_WORKER") or shutil.which("rustc")),
                         "Requires FFmpeg and either Rust or a prebuilt video worker")
    async def test_export_mixes_sources_and_preserves_original(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            worker = root / ("jaro-video.exe" if os.name == "nt" else "jaro-video")
            source, camera = root / "source with spaces.mp4", root / "camera.mp4"
            if prebuilt := os.environ.get("JARO_TEST_VIDEO_WORKER"):
                shutil.copy2(prebuilt, worker)
            else:
                await asyncio.to_thread(subprocess.run, ["rustc", "--edition=2024", "-O",
                    Path(__file__).resolve().parents[1] / "desktop/media/editor.rs", "-o", worker], check=True)
            def ff(*args):
                return subprocess.check_output(["ffmpeg", "-nostdin", "-v", "error", *args], timeout=20)
            await asyncio.to_thread(ff, "-f", "lavfi", "-i", "color=white:size=320x200:duration=4",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=4", "-f", "lavfi", "-i", "sine=frequency=990:duration=4",
                "-map", "0:v", "-map", "1:a", "-map", "2:a", "-map", "1:a",
                "-metadata:s:a:0", "handler_name=Combined audio", "-metadata:s:a:1", "handler_name=Computer audio",
                "-metadata:s:a:2", "handler_name=Microphone", "-c:v", "libx264", "-c:a", "aac", source)
            await asyncio.to_thread(ff, "-f", "lavfi", "-i", "color=red:size=160x100:duration=4", "-c:v", "libx264", camera)
            original = source.read_bytes()
            builds = [None]
            if os.environ.get("JARO_TEST_CODECS") and sys.platform == "darwin":
                builds.append(Path(os.environ["JARO_TEST_CODECS"]))
            for helpers in builds:
                if helpers:
                    for program in ("ffmpeg", "ffprobe"):
                        (root / program).symlink_to(helpers / program)
                if sys.platform == "darwin":
                    from desktop.mac_bridge import mux_annotation_audio
                    narration = root / "mic.wav"
                    if not narration.exists():
                        await asyncio.to_thread(ff, "-f", "lavfi", "-i", "sine=frequency=680:duration=1", narration)
                    muxed = root / ("mux-local.mp4" if helpers else "mux.mp4")
                    await asyncio.wait_for(mux_annotation_audio(helpers / "ffmpeg" if helpers else "ffmpeg",
                                                               source, narration, muxed, True), 15)
                    tracks = json.loads(subprocess.check_output(["ffprobe", "-v", "error", "-select_streams", "a",
                        "-show_entries", "stream=duration:stream_tags=handler_name", "-of", "json", muxed]))["streams"]
                    self.assertEqual([s["tags"]["handler_name"] for s in tracks],
                                     ["Combined audio", "Microphone", "Computer audio"])
                    for track in tracks:
                        self.assertAlmostEqual(float(track["duration"]), 4, delta=.1)
                if sys.platform == "darwin":
                    for voice in (False, True):
                        combined = root / f"live-{bool(helpers)}-{voice}.mp4"
                        exported = root / f"overlay-{bool(helpers)}-{voice}.mp4"
                        args = (worker, "--attach-camera", source, camera, narration if voice else "-", combined, "300")
                        await asyncio.to_thread(subprocess.run, args, check=True)
                        with patch.object(video_editor, "executable", return_value=worker):
                            self.assertEqual(await video_editor.capabilities(combined),
                                             {"audio": True, "split": voice, "camera": True})
                            edits = video_editor.VideoEdits(recordedCamera=1, corner=4)
                            await video_editor.render(combined, exported, 0, 2000, edits, helpers=root if helpers else None)
                        streams = json.loads(subprocess.check_output(["ffprobe", "-v", "error", "-show_entries",
                            "stream=codec_type", "-of", "json", exported]))["streams"]
                        self.assertEqual([s["codec_type"] for s in streams], ["video","audio"])
                        for at, red in (("0.1", False), ("0.8", True)):
                            pixels = np.frombuffer(ff("-ss", at, "-i", exported, "-frames:v", "1", "-pix_fmt", "rgb24",
                                                      "-f", "rawvideo", "-"), np.uint8).reshape((200, 320, 3))
                            self.assertEqual(pixels[175, 275, 1] < 60, red)
                target = root / ("mac.mp4" if helpers else "portable.mp4")
                with patch.object(video_editor, "executable", return_value=worker):
                    self.assertEqual(await video_editor.capabilities(source), {"audio": True, "split": True})
                    edits = video_editor.VideoEdits(mic=0, corner=4, maskWidth=30, maskHeight=30,
                                                   maskStart=1500, maskEnd=2300, saturation=70, zoom=150,
                                                   layers=[[40, 40, 20, 20, 1500, 2200, 1]])
                    await video_editor.render(source, target, 1000, 3000, edits, camera, helpers=root if helpers else None)
                    with self.assertRaises(ValueError):
                        await video_editor.render(source, target, 1000, 3000, edits, camera)
                self.assertEqual(source.read_bytes(), original)
                info = json.loads(subprocess.check_output(["ffprobe", "-v", "error", "-show_entries",
                    "stream=codec_type:format=duration", "-of", "json", target]))
                self.assertEqual([s["codec_type"] for s in info["streams"]], ["video", "audio"])
                self.assertAlmostEqual(float(info["format"]["duration"]), 2, delta=.1)
                pcm = np.frombuffer(ff("-i", target, "-ar", "48000", "-ac", "1", "-f", "f32le", "-"), "<f4")
                spectrum = abs(np.fft.rfft(pcm[:48000]))
                self.assertEqual(np.argmax(spectrum), 990)
                self.assertLess(spectrum[440], spectrum[990] * .01)
                for time, masked in (("0.2", False), ("0.8", True), ("1.7", False)):
                    pixels = np.frombuffer(ff("-ss", time, "-i", target, "-frames:v", "1", "-pix_fmt", "rgb24",
                                              "-f", "rawvideo", "-"), np.uint8).reshape((200, 320, 3))
                    self.assertEqual(pixels[10, 10, 0] < 40, masked)
                    r, g, b = pixels[175, 275]
                    self.assertTrue(r > 180 and g < 60 and b < 60)
