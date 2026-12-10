import io
import json
import shutil
import tempfile
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np

import jardctl
from rumble_model import MAX_SAMPLES, SAMPLE_RATE
from rust_speech import SPEECH_MODEL_IDS
from session_store import SessionStore
from transcription_pieces import audio_pieces, quiet_cut, validate_file, wav_piece


class FileTranscriptionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "input.wav"

    def test_quiet_cut_preserves_the_quiet_boundary(self):
        samples = np.full(MAX_SAMPLES, 1270, dtype="<i2")
        start = MAX_SAMPLES - SAMPLE_RATE * 2
        samples[start:start + SAMPLE_RATE // 10] = 0
        self.assertEqual(quiet_cut(samples.tobytes()) // 2, start + SAMPLE_RATE // 20)

    def test_truncated_wave_is_rejected_before_endpoint_selection(self):
        audio = wav_piece(b"\x01\x00" * 1000)
        self.path.write_bytes(audio[:-1])
        with self.assertRaises(ValueError):
            validate_file(self.path)

    def test_unknown_wave_size_is_left_to_the_decoder(self):
        audio = bytearray(wav_piece(b"\x01\x00" * 1000))
        audio[4:8] = b"\xff" * 4
        self.path.write_bytes(audio)
        validate_file(self.path)

    @unittest.skipUnless(shutil.which("ffmpeg"), "Requires the local FFmpeg decoder")
    def test_long_decode_preserves_every_sample_in_bounded_pieces(self):
        samples = np.arange(MAX_SAMPLES * 2 + 123, dtype="<i2")
        self.path.write_bytes(wav_piece(samples.tobytes()))
        pieces = list(audio_pieces(self.path))
        self.assertGreater(len(pieces), 2)
        self.assertTrue(all(len(piece) <= MAX_SAMPLES * 2 for piece in pieces))
        self.assertEqual(b"".join(pieces), samples.tobytes())

    def test_cli_buffers_output_and_closes_decoder_when_a_piece_fails(self):
        closed = []
        def pieces(_):
            try:
                yield b"\x01\x00\xee\x00"
                raise ValueError("Bad trailing data.")
            finally:
                closed.append(True)
        args = SimpleNamespace(file=self.path, language=["en"], json=True, model=None)
        output = io.StringIO()
        with patch("transcription_pieces.audio_pieces", pieces), patch("jardctl.transcription_service"), \
                patch("sdk_embedded.sdk_transcription", return_value=("No partial result", ["Reson8/Rumble-2-Flash"])), \
                patch("sys.stdout", output):
            with self.assertRaisesRegex(ValueError, "Bad trailing data"):
                jardctl.transcribe_file(self.root, args)
        self.assertEqual(closed, [True])
        self.assertEqual(output.getvalue(), "")

    def test_cli_reports_silence_without_selecting_a_service(self):
        args = SimpleNamespace(file=self.path, language=[], json=True, model=None)
        stderr = io.StringIO()
        def pieces(_):
            yield b"\x00\x00" * 80
        with patch("transcription_pieces.audio_pieces", pieces), patch("jardctl.transcription_service") as start, \
                patch("sys.stderr", stderr), patch("sys.stdout", io.StringIO()) as out:
            with self.assertRaises(SystemExit) as result:
                jardctl.transcribe_file(self.root, args)
        self.assertEqual(result.exception.code, 4)
        self.assertIn('"code": "no-speech"', stderr.getvalue())
        self.assertEqual(out.getvalue(), "")
        start.assert_not_called()

    def test_cli_follows_the_app_model_and_reports_backends_across_pieces(self):
        store = SessionStore(self.root)
        with store.connection() as db:
            db.execute("INSERT INTO speech_model_preference(id, model) VALUES(1, 'cohere-nano')")
        args = SimpleNamespace(file=self.path, language=["en"], json=True, model=None)
        nano, rumble = SPEECH_MODEL_IDS["cohere-nano"], SPEECH_MODEL_IDS["rumble"]
        output = io.StringIO()
        with patch("transcription_pieces.audio_pieces", lambda _: (b"\x11\x00\x00\x00" * 20 for _ in range(2))), \
                patch("jardctl.transcription_service", return_value={"port": 1000}) as start, \
                patch("jardctl.cohere_binary", return_value=Path("/fixture/jaro-speech")), \
                patch("jardctl.installed_cohere_models", return_value=["cohere-nano"]), \
                patch("sdk_embedded.sdk_transcription", side_effect=[("One.", [nano]), ("Two.", [rumble])]) as send, \
                patch("sys.stdout", output):
            jardctl.transcribe_file(self.root, args)
        self.assertEqual(start.call_args.kwargs, {"allow_prompt": False, "model": "cohere-nano"})
        self.assertEqual([call.kwargs["model"] for call in send.call_args_list], ["cohere-nano"] * 2)
        self.assertEqual(json.loads(output.getvalue()), {"text": "One. Two.", "requestedModel": nano,
                                                         "model": None, "models": [nano, rumble]})

    def test_cli_diarize_flag_formats_turns_for_json_and_text(self):
        self.path.write_bytes(wav_piece(b"\x11\x00\x00\x00" * 20))
        rumble = SPEECH_MODEL_IDS["rumble"]
        segments = [
            {"speaker": 1, "start": 0.4, "end": 4.2, "text": "Hello everyone."},
            {"speaker": 2, "start": 5.0, "end": 8.6, "text": "Happy to be here."},
        ]
        args = SimpleNamespace(file=self.path, language=["en"], json=True, model=None, diarize=True)
        output = io.StringIO()
        with patch("jardctl.transcription_service", return_value={"port": 1000}), \
                patch("sdk_embedded.sdk_transcription", return_value=("Hello everyone. Happy to be here.", [rumble], segments)) as send, \
                patch("sys.stdout", output):
            jardctl.transcribe_file(self.root, args)
        self.assertTrue(send.call_args.kwargs["diarize"])
        self.assertEqual(json.loads(output.getvalue()), {
            "text": "Hello everyone. Happy to be here.",
            "requestedModel": rumble,
            "model": rumble,
            "models": [rumble],
            "diarization": True,
            "turns": [
                {"speaker": "Speaker A", "start": 0.4, "end": 4.2, "text": "Hello everyone."},
                {"speaker": "Speaker B", "start": 5.0, "end": 8.6, "text": "Happy to be here."},
            ],
        })

        text_args = SimpleNamespace(file=self.path, language=["en"], json=False, model=None, diarize=True)
        text_output = io.StringIO()
        with patch("jardctl.transcription_service", return_value={"port": 1000}), \
                patch("sdk_embedded.sdk_transcription", return_value=("Hello everyone. Happy to be here.", [rumble], segments)), \
                patch("sys.stdout", text_output):
            jardctl.transcribe_file(self.root, text_args)
        self.assertEqual(
            text_output.getvalue().strip().splitlines(),
            ["[00:00] Speaker A: Hello everyone.", "[00:05] Speaker B: Happy to be here."],
        )

    def test_cli_diarize_flag_parser_and_no_speech_exit_code(self):
        parser, _, _, _ = jardctl.build_parser()
        self.assertFalse(parser.parse_args(["transcribe", "a.wav"]).diarize)
        self.assertTrue(parser.parse_args(["transcribe", "--diarize", "a.wav"]).diarize)
        self.assertFalse(parser.parse_args(["transcribe", "--no-diarize", "a.wav"]).diarize)

        self.path.write_bytes(wav_piece(b"\x00\x00" * 80))
        args = SimpleNamespace(file=self.path, language=[], json=True, model=None, diarize=True)
        stderr = io.StringIO()
        with patch("jardctl.transcription_service", return_value={"port": 1000}), \
                patch("sdk_embedded.sdk_transcription", return_value=("", [], [])), \
                patch("sys.stderr", stderr), patch("sys.stdout", io.StringIO()) as out:
            with self.assertRaises(SystemExit) as result:
                jardctl.transcribe_file(self.root, args)
        self.assertEqual(result.exception.code, 4)
        self.assertIn('"code": "no-speech"', stderr.getvalue())
        self.assertEqual(out.getvalue(), "")

    def test_backend_sdk_transcribe_diarize_shares_pipeline_and_checks_availability(self):
        import asyncio
        from fastapi import HTTPException
        import server

        wav_bytes = wav_piece((np.ones(SAMPLE_RATE, dtype="<i2") * 1000).tobytes())
        self.path.write_bytes(wav_bytes)

        class FakeSpeakers:
            def __init__(self):
                self.pushed = []
                self.closed = False

            def push(self, pcm, offset=None, *, final=False):
                self.pushed.append((len(pcm), final))

            def covers(self, _end):
                return False

            def close(self):
                self.closed = True

        fake_speakers = FakeSpeakers()

        class FakeDiarizer:
            def session(self):
                return fake_speakers

        class FakeRequest:
            def __init__(self, state):
                self.app = SimpleNamespace(state=state)
                self.headers = {"authorization": "Bearer tok", "content-type": "application/octet-stream"}
                self.query_params = SimpleNamespace(getlist=lambda _k: ["en"])

            async def stream(self):
                yield wav_bytes

            async def is_disconnected(self):
                return False

        async def fake_decode(_state, _pcm, _languages, speakers, _offset, **_kwargs):
            self.assertIs(speakers, fake_speakers)
            return {
                "text": "Hello world.",
                "language": "English",
                "words": [],
                "segments": [
                    {"speaker": 1, "start": 0.0, "end": 0.5, "text": "Hello"},
                    {"speaker": 1, "start": 0.5, "end": 1.0, "text": "world."},
                ],
                "model": SPEECH_MODEL_IDS["rumble"],
            }

        unavailable_state = SimpleNamespace(
            sdk={"token": "tok"},
            sdk_embedded=True,
            sdk_upload_root=self.root,
            sdk_pending=0,
            draining=False,
            status="ready",
            diarizer=None,
            diarizer_lazy=False,
            embedded_vocabulary=(),
            inference=server.SpeechInference(),
        )
        with self.assertRaises(HTTPException) as err:
            asyncio.run(server.sdk_transcribe(FakeRequest(unavailable_state), diarize=True))
        self.assertEqual(err.exception.status_code, 503)
        self.assertEqual(err.exception.detail["code"], "diarization-unavailable")

        ready_state = SimpleNamespace(
            sdk={"token": "tok"},
            sdk_embedded=True,
            sdk_upload_root=self.root,
            sdk_pending=0,
            draining=False,
            status="ready",
            diarizer=FakeDiarizer(),
            diarizer_lazy=True,
            embedded_vocabulary=(),
            inference=server.SpeechInference(),
        )
        with patch.object(server, "decode_pcm", side_effect=fake_decode):
            reply = asyncio.run(server.sdk_transcribe(FakeRequest(ready_state), model="rumble", diarize=True))
        self.assertTrue(fake_speakers.closed)
        self.assertTrue(any(final for _, final in fake_speakers.pushed))
        self.assertEqual(reply["transcript"], "Hello world.")
        self.assertEqual(reply["diarization"], True)
        self.assertEqual(reply["models"], [SPEECH_MODEL_IDS["rumble"]])
        self.assertEqual(reply["segments"], [{"speaker": 1, "start": 0.0, "end": 1.0, "text": "Hello world."}])

    def test_diarize_preserves_speech_screening_on_noise_and_keeps_diarizer_alive(self):
        import asyncio
        import server

        # 1. Low-level noise WAV (below speech gate) returns empty when speech_screen=True.
        rng = np.random.default_rng(7)
        quiet_noise = wav_piece((rng.integers(-40, 41, size=SAMPLE_RATE * 5, dtype="<i2")).tobytes())
        # 2. Louder white noise WAV passes energy gate and must pass screen_nonspeech=True to decode_pcm.
        loud_noise = wav_piece((rng.integers(-6000, 6001, size=SAMPLE_RATE * 2, dtype="<i2")).tobytes())

        class FakeSpeakers:
            def __init__(self):
                self.closed = False

            def push(self, _pcm, _offset=None, *, final=False):
                pass

            def covers(self, _end):
                return False

            def close(self):
                self.closed = True

        class FakeDiarizer:
            def __init__(self):
                self.closed = False

            def session(self):
                return FakeSpeakers()

            def close(self):
                self.closed = True

        class FakeRequest:
            def __init__(self, state, payload):
                self.app = SimpleNamespace(state=state)
                self.headers = {"authorization": "Bearer tok", "content-type": "application/octet-stream"}
                self.query_params = SimpleNamespace(getlist=lambda _k: ["en"])
                self._payload = payload

            async def stream(self):
                yield self._payload

            async def is_disconnected(self):
                return False

        diarizer = FakeDiarizer()
        state = SimpleNamespace(
            sdk={"token": "tok"},
            sdk_embedded=True,
            sdk_upload_root=self.root,
            sdk_pending=0,
            draining=False,
            status="ready",
            diarizer=diarizer,
            diarizer_lazy=True,
            diarizer_lock=asyncio.Lock(),
            diarizer_last_used=0.0,
            embedded_vocabulary=(),
            inference=server.SpeechInference(),
        )

        # Quiet noise is screened before invoking decode_pcm.
        with patch.object(server, "decode_pcm") as decode_mock:
            quiet_reply = asyncio.run(
                server.sdk_transcribe(FakeRequest(state, quiet_noise), speech_screen=True, model="rumble", diarize=True)
            )
        decode_mock.assert_not_called()
        self.assertEqual(quiet_reply["transcript"], "")
        self.assertEqual(quiet_reply["segments"], [])
        self.assertEqual(quiet_reply["models"], [])

        # Loud noise forwards screen_nonspeech=True and idle eviction cannot close the diarizer mid-session.
        seen_screen = []

        async def screened_decode(_state, _pcm, _languages, _speakers, _offset, **kwargs):
            seen_screen.append(kwargs.get("screen_nonspeech"))
            state.diarizer_last_used = 0.0
            await server.maybe_unload_idle_diarizer(state)
            self.assertIs(state.diarizer, diarizer)
            self.assertFalse(diarizer.closed)
            return {"text": "", "language": None, "words": [], "segments": [], "model": SPEECH_MODEL_IDS["rumble"]}

        with patch.object(server, "decode_pcm", side_effect=screened_decode):
            loud_reply = asyncio.run(
                server.sdk_transcribe(FakeRequest(state, loud_noise), speech_screen=True, model="rumble", diarize=True)
            )
        self.assertEqual(seen_screen, [True])
        self.assertEqual(loud_reply["transcript"], "")
        self.assertEqual(loud_reply["segments"], [])

        # Once the SDK request finishes and goes idle, eviction can unload the diarizer.
        state.diarizer_last_used = 0.0
        asyncio.run(server.maybe_unload_idle_diarizer(state))
        self.assertIsNone(state.diarizer)
        self.assertTrue(diarizer.closed)

    def test_sdk_transcription_times_out_and_supports_cancellation(self):
        import socket
        import threading
        from sdk_discovery import sdk_proof
        from sdk_embedded import TranscriptionCancelled, sdk_transcription

        disconnected = threading.Event()
        request_seen = threading.Event()
        record = {"token": "a" * 64, "libraryId": "b" * 64, "apiVersion": 1, "pid": 12345}

        def serve_stalled(listener):
            conn, _ = listener.accept()
            with conn:
                req = conn.recv(4096).decode("latin1")
                challenge = req.split("challenge=")[1].split(" ")[0]
                body = json.dumps({"proof": sdk_proof(record, challenge)}).encode()
                conn.sendall(
                    f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n".encode()
                    + body
                )
                # Read the POST headers/body and stall without replying until client closes.
                conn.recv(4096)
                request_seen.set()
                conn.settimeout(2.0)
                try:
                    while conn.recv(1024):
                        pass
                except OSError:
                    pass
                disconnected.set()

        # 1. Bounded timeout releases the server socket.
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(2)
            record["port"] = listener.getsockname()[1]
            t = threading.Thread(target=serve_stalled, args=(listener,), daemon=True)
            t.start()
            with self.assertRaisesRegex(RuntimeError, "timed out"):
                sdk_transcription(record, b"audio", ["en"], diarize=True, timeout=0.15)
            self.assertTrue(disconnected.wait(2.0))
            t.join(timeout=2.0)

        # 2. Cancellation event immediately aborts and closes the server socket.
        disconnected.clear()
        request_seen.clear()
        cancel = threading.Event()
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(2)
            record["port"] = listener.getsockname()[1]
            t = threading.Thread(target=serve_stalled, args=(listener,), daemon=True)
            t.start()

            def trigger_cancel():
                request_seen.wait(2.0)
                cancel.set()

            c = threading.Thread(target=trigger_cancel, daemon=True)
            c.start()
            with self.assertRaises(TranscriptionCancelled):
                sdk_transcription(record, b"audio", ["en"], diarize=True, timeout=5.0, cancel=cancel)
            self.assertTrue(disconnected.wait(2.0))
            t.join(timeout=2.0)
            c.join(timeout=2.0)

    def test_diarize_upload_streams_directly_without_size_cap_and_checks_wav_duration(self):
        from contextlib import ExitStack
        import asyncio
        import audio_file
        import server

        wav_bytes = wav_piece((np.ones(SAMPLE_RATE * 3, dtype="<i2") * 1000).tobytes())
        self.path.write_bytes(wav_bytes)

        with patch.object(audio_file, "MAX_AUDIO_SECONDS", 2):
            with ExitStack() as scope:
                with self.assertRaisesRegex(ValueError, "3 hours"):
                    jardctl._prepare_diarize_upload(self.path, scope)

        with ExitStack() as scope:
            stream = jardctl._prepare_diarize_upload(self.path, scope)
            self.assertEqual(stream.read(4), b"RIFF")

        # sdk_transcribe accepts Content-Length > 64 MiB without rejecting with 413.
        class LargeHeaderRequest:
            def __init__(self, state):
                self.app = SimpleNamespace(state=state)
                self.headers = {
                    "authorization": "Bearer tok",
                    "content-type": "application/octet-stream",
                    "content-length": str(512 * 1024 * 1024),
                }
                self.query_params = SimpleNamespace(getlist=lambda _k: ["en"])

            async def stream(self):
                yield wav_bytes

            async def is_disconnected(self):
                return False

        class FakeSpeakers:
            def push(self, _pcm, _offset=None, *, final=False):
                pass

            def covers(self, _end):
                return False

            def close(self):
                pass

        class FakeDiarizer:
            def session(self):
                return FakeSpeakers()

        state = SimpleNamespace(
            sdk={"token": "tok"},
            sdk_embedded=True,
            sdk_upload_root=self.root,
            sdk_pending=0,
            draining=False,
            status="ready",
            diarizer=FakeDiarizer(),
            diarizer_lazy=True,
            embedded_vocabulary=(),
            inference=server.SpeechInference(),
        )

        async def fake_decode(_state, _pcm, _languages, _speakers, _offset, **_kwargs):
            return {
                "text": "Streamed directly.",
                "language": "English",
                "words": [],
                "segments": [{"speaker": 1, "start": 0.0, "end": 3.0, "text": "Streamed directly."}],
                "model": SPEECH_MODEL_IDS["rumble"],
            }

        with patch.object(server, "decode_pcm", side_effect=fake_decode):
            reply = asyncio.run(server.sdk_transcribe(LargeHeaderRequest(state), model="rumble", diarize=True))
        self.assertEqual(reply["transcript"], "Streamed directly.")
        self.assertEqual(reply["diarization"], True)

    def test_sdk_upload_enforces_disk_reserve_and_numeric_capabilities(self):
        import asyncio
        from fastapi import HTTPException
        import server

        wav_bytes = wav_piece((np.ones(SAMPLE_RATE, dtype="<i2") * 1000).tobytes())

        class StreamRequest:
            def __init__(self, state, headers):
                self.app = SimpleNamespace(state=state)
                self.headers = headers
                self.query_params = SimpleNamespace(getlist=lambda _k: ["en"])

            async def stream(self):
                yield wav_bytes

            async def is_disconnected(self):
                return False

        state = SimpleNamespace(
            sdk={"token": "tok"},
            sdk_embedded=True,
            sdk_upload_root=self.root,
            sdk_pending=0,
            draining=False,
            status="ready",
            diarizer=None,
            diarizer_lazy=True,
            embedded_vocabulary=(),
            inference=server.SpeechInference(),
        )
        fake_usage = SimpleNamespace(total=10 * 1024**3, used=9 * 1024**3, free=server.SDK_MIN_FREE_BYTES + 4096)
        with patch("server.shutil.disk_usage", return_value=fake_usage):
            caps = asyncio.run(server.sdk_capabilities(StreamRequest(state, {"authorization": "Bearer tok"})))
            self.assertIs(type(caps["maxUploadBytes"]), int)
            self.assertEqual(caps["maxUploadBytes"], 4096)

            # 1. Declared Content-Length above headroom fails with 507 before writing.
            with self.assertRaises(HTTPException) as err:
                asyncio.run(server.sdk_transcribe(StreamRequest(state, {
                    "authorization": "Bearer tok",
                    "content-type": "application/octet-stream",
                    "content-length": "8192",
                }), diarize=True))
            self.assertEqual(err.exception.status_code, 507)
            self.assertEqual(err.exception.detail["code"], "insufficient-storage")

            # 2. Chunked stream without Content-Length also stops with 507 when exceeding headroom.
            with self.assertRaises(HTTPException) as err2:
                asyncio.run(server.sdk_transcribe(StreamRequest(state, {
                    "authorization": "Bearer tok",
                    "content-type": "application/octet-stream",
                }), diarize=True))
            self.assertEqual(err2.exception.status_code, 507)
            self.assertEqual(err2.exception.detail["code"], "insufficient-storage")

    def test_disconnect_during_final_flush_skips_remaining_blocks_and_closes_speakers(self):
        import asyncio
        from starlette.requests import ClientDisconnect
        import server

        wav_bytes = wav_piece((np.ones(SAMPLE_RATE, dtype="<i2") * 1000).tobytes())
        self.path.write_bytes(wav_bytes)

        class FakeSpeakers:
            def __init__(self):
                self.pushed = []
                self.closed = False

            def push(self, pcm, offset=None, *, final=False):
                self.pushed.append((len(pcm), final))

            def covers(self, _end):
                return False

            def close(self):
                self.closed = True

        speakers = FakeSpeakers()
        checks = iter([False, True])
        blocks_decoded = []

        async def disconnected():
            return next(checks, True)

        async def on_block(_pcm, _offset, _fallback):
            blocks_decoded.append(True)

        state = SimpleNamespace(inference=server.SpeechInference())
        with self.assertRaises(ClientDisconnect):
            asyncio.run(server._transcribe_audio_blocks(
                state, self.path, ["en"], speakers=speakers, pause_aware=True,
                limit_seconds=60, on_block=on_block, disconnected=disconnected, fast_wav=True,
            ))
        self.assertTrue(speakers.closed)
        self.assertFalse(any(final for _, final in speakers.pushed))
        self.assertEqual(blocks_decoded, [])

    def test_concurrent_uploads_cannot_overspend_disk_reserve(self):
        import asyncio
        from fastapi import HTTPException
        import server

        chunk = b"\x00" * 6000

        class SlowStreamRequest:
            def __init__(self, state, headers, started_ev, release_ev):
                self.app = SimpleNamespace(state=state)
                self.headers = headers
                self.query_params = SimpleNamespace(getlist=lambda _k: ["en"])
                self._started = started_ev
                self._release = release_ev

            async def stream(self):
                yield chunk
                self._started.set()
                await self._release.wait()

            async def is_disconnected(self):
                return False

        async def run_check():
            state = SimpleNamespace(
                sdk={"token": "tok"},
                sdk_embedded=True,
                sdk_upload_root=self.root,
                sdk_pending=0,
                draining=False,
                status="ready",
                diarizer=None,
                diarizer_lazy=True,
                embedded_vocabulary=(),
                inference=server.SpeechInference(),
            )
            # Only 10,000 bytes of headroom above the 1 GiB reserve -> one 6,000-byte upload fits, two (12,000) do not.
            fake_usage = SimpleNamespace(total=10 * 1024**3, used=9 * 1024**3, free=server.SDK_MIN_FREE_BYTES + 10_000)
            with patch("server.shutil.disk_usage", return_value=fake_usage), \
                    patch.object(server, "dictate_audio", return_value={"text": "ok", "durationMs": 100}):
                # 1. Concurrent chunked uploads (no Content-Length)
                started = asyncio.Event()
                release = asyncio.Event()
                first = asyncio.create_task(server.sdk_transcribe(
                    SlowStreamRequest(state, {"authorization": "Bearer tok", "content-type": "application/octet-stream"}, started, release),
                ))
                await started.wait()
                # Second concurrent chunked upload must hit 507 instead of overspending the reserve.
                second_started = asyncio.Event()
                second_release = asyncio.Event()
                second_release.set()
                with self.assertRaises(HTTPException) as err:
                    await server.sdk_transcribe(
                        SlowStreamRequest(state, {"authorization": "Bearer tok", "content-type": "application/octet-stream"}, second_started, second_release),
                    )
                self.assertEqual(err.exception.status_code, 507)
                self.assertEqual(err.exception.detail["code"], "insufficient-storage")
                release.set()
                self.assertEqual((await first)["transcript"], "ok")
                # After completion, full budget is released again.
                self.assertEqual(server.sdk_upload_budget(self.root, state), 10_000)

                # 2. Concurrent declared Content-Length uploads
                started2 = asyncio.Event()
                release2 = asyncio.Event()
                first_decl = asyncio.create_task(server.sdk_transcribe(
                    SlowStreamRequest(state, {
                        "authorization": "Bearer tok",
                        "content-type": "application/octet-stream",
                        "content-length": "6000",
                    }, started2, release2),
                ))
                await started2.wait()
                with self.assertRaises(HTTPException) as err2:
                    await server.sdk_transcribe(
                        SlowStreamRequest(state, {
                            "authorization": "Bearer tok",
                            "content-type": "application/octet-stream",
                            "content-length": "6000",
                        }, second_started, second_release),
                    )
                self.assertEqual(err2.exception.status_code, 507)
                release2.set()
                await first_decl
                self.assertEqual(server.sdk_upload_budget(self.root, state), 10_000)

        asyncio.run(run_check())

    def test_disconnect_cancels_in_flight_final_recognition_block_and_releases_diarizer(self):
        import asyncio
        from starlette.requests import ClientDisconnect
        import server

        wav_bytes = wav_piece((np.ones(SAMPLE_RATE, dtype="<i2") * 1000).tobytes())
        self.path.write_bytes(wav_bytes)

        class FakeSpeakers:
            def __init__(self):
                self.closed = False

            def push(self, _pcm, _offset=None, *, final=False):
                pass

            def covers(self, _end):
                return False

            def close(self):
                self.closed = True

        class FakeDiarizer:
            def __init__(self):
                self.speakers = FakeSpeakers()

            def session(self):
                return self.speakers

        async def run_check():
            diarizer = FakeDiarizer()
            state = SimpleNamespace(
                sdk_embedded=True,
                diarizer=diarizer,
                diarizer_lazy=True,
                diarizer_last_used=0.0,
                embedded_vocabulary=(),
                inference=server.SpeechInference(),
            )
            entered_decode = asyncio.Event()
            client_gone = False

            async def disconnected():
                return client_gone

            async def stalled_decode(*_args, **_kwargs):
                entered_decode.set()
                await asyncio.sleep(30)

            with patch.object(server, "decode_pcm", side_effect=stalled_decode):
                task = asyncio.create_task(server.transcribe_diarized(
                    state, self.path, ["en"], disconnected=disconnected,
                ))
                await asyncio.wait_for(entered_decode.wait(), timeout=2.0)
                self.assertEqual(state.active_diarizer_sessions, 1)
                client_gone = True
                with self.assertRaises(ClientDisconnect):
                    await asyncio.wait_for(task, timeout=2.0)
            self.assertTrue(diarizer.speakers.closed)
            self.assertEqual(state.active_diarizer_sessions, 0)

        asyncio.run(run_check())

    def test_stalled_run_inference_defers_speaker_close_and_unblocks_next_dictation(self):
        import asyncio
        import threading
        from starlette.requests import ClientDisconnect
        import server

        wav_bytes = wav_piece((np.ones(SAMPLE_RATE, dtype="<i2") * 1000).tobytes())
        self.path.write_bytes(wav_bytes)

        class StalledSpeakers:
            def __init__(self, entered, release, seen_closed):
                self.closed = False
                self._entered = entered
                self._release = release
                self._seen_closed = seen_closed

            def push(self, _pcm, _offset=None, *, final=False):
                if final:
                    self._entered.set()
                    self._release.wait(5.0)
                    self._seen_closed.append(self.closed)

            def covers(self, _end):
                return False

            def close(self):
                self.closed = True

        class FakeDiarizer:
            def __init__(self, speakers):
                self.speakers = speakers

            def session(self):
                return self.speakers

        async def run_check():
            worker_entered = threading.Event()
            release_worker = threading.Event()
            saw_closed_inside_worker = []
            speakers = StalledSpeakers(worker_entered, release_worker, saw_closed_inside_worker)
            diarizer = FakeDiarizer(speakers)
            state = SimpleNamespace(
                sdk_embedded=True,
                diarizer=diarizer,
                diarizer_lazy=True,
                diarizer_last_used=0.0,
                embedded_vocabulary=(),
                inference=server.SpeechInference(),
            )
            client_gone = False

            async def disconnected():
                return client_gone

            with patch.object(server, "STALLED_INFERENCE_RECOVERY_SECONDS", 0.15):
                req = asyncio.create_task(server.transcribe_diarized(
                    state, self.path, ["en"], disconnected=disconnected,
                ))
                for _ in range(100):
                    if worker_entered.is_set():
                        break
                    await asyncio.sleep(0.01)
                self.assertTrue(worker_entered.is_set())

                # Disconnect while the isolated diarizer push worker is stalled.
                client_gone = True
                with self.assertRaises(ClientDisconnect):
                    await asyncio.wait_for(req, timeout=2.0)

                # Speaker session stays open while the worker thread is still executing.
                self.assertFalse(speakers.closed)
                self.assertEqual(state.active_diarizer_sessions, 1)

                # Next dictation proceeds once stalled diarizer recovery fires (no shared state.model).
                dictation_result = await asyncio.wait_for(
                    server.run_inference(state, lambda: "fresh dictation", dictation=True),
                    timeout=2.0,
                )
                self.assertEqual(dictation_result, "fresh dictation")
                self.assertIsNone(state.diarizer)
                self.assertFalse(speakers.closed)

                # Unblock the old worker: no use-after-close, cleanup runs on exit.
                release_worker.set()
                for _ in range(100):
                    if speakers.closed:
                        break
                    await asyncio.sleep(0.01)
                self.assertEqual(saw_closed_inside_worker, [False])
                self.assertTrue(speakers.closed)
                self.assertEqual(state.active_diarizer_sessions, 0)
                self.assertFalse(state.inference.active)

        asyncio.run(run_check())

    def test_shared_model_lock_never_overlaps_and_parent_cancel_defers_speaker_close(self):
        import asyncio
        import threading
        import server

        wav_bytes = wav_piece((np.ones(SAMPLE_RATE, dtype="<i2") * 1000).tobytes())
        self.path.write_bytes(wav_bytes)

        class FakeSpeakers:
            def __init__(self):
                self.closed = False

            def push(self, _pcm, _offset=None, *, final=False):
                pass

            def covers(self, _end):
                return False

            def label(self, text, _words, _offset, _duration, *, include_word_times=False):
                return ([{"speaker": 1, "start": 0.0, "end": 1.0, "text": text}] if text else []), []

            def intervals(self, _offset, _duration):
                return []

            def close(self):
                self.closed = True

        class FakeDiarizer:
            def __init__(self):
                self.speakers = FakeSpeakers()

            def session(self):
                return self.speakers

        class FakeSharedModel:
            def __init__(self, entered, release):
                self.entered = entered
                self.release = release
                self.in_use = 0
                self.max_concurrent = 0
                self.saw_closed_speakers = []
                self.speakers_ref = None
                self.calls = 0

            def transcribe(self, _pcm, _languages, **_kwargs):
                self.calls += 1
                self.in_use += 1
                self.max_concurrent = max(self.max_concurrent, self.in_use)
                try:
                    if self.calls == 1:
                        self.entered.set()
                        self.release.wait(5.0)
                        self.saw_closed_speakers.append(self.speakers_ref.closed)
                        return ("first", "English", [])
                    return ("second dictation", "English", [])
                finally:
                    self.in_use -= 1

            def enable_alignment(self):
                pass

            def release_device_cache(self):
                pass

        async def run_check():
            entered = threading.Event()
            release = threading.Event()
            diarizer = FakeDiarizer()
            model = FakeSharedModel(entered, release)
            model.speakers_ref = diarizer.speakers
            state = SimpleNamespace(
                sdk_embedded=True,
                diarizer=diarizer,
                diarizer_lazy=True,
                diarizer_last_used=0.0,
                model=model,
                model_lazy=False,
                model_last_used=0.0,
                rust_speech=None,
                rust_speech_checked=True,
                speech_model="rumble",
                cohere_speech={},
                cohere_speech_locks={},
                speech_model_error=None,
                embedded_vocabulary=(),
                inference=server.SpeechInference(),
            )

            async def never_disconnected():
                return False

            with patch.object(server, "STALLED_INFERENCE_RECOVERY_SECONDS", 0.05):
                # Cancel the parent request task directly while decode_pcm runs on the shared PyTorch model.
                req = asyncio.create_task(server.transcribe_diarized(
                    state, self.path, ["en"], disconnected=never_disconnected,
                ))
                for _ in range(100):
                    if entered.is_set():
                        break
                    await asyncio.sleep(0.01)
                self.assertTrue(entered.is_set())

                req.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(req, timeout=2.0)

                # Speaker session must remain open while the cancelled child's threadpool worker runs.
                self.assertFalse(diarizer.speakers.closed)
                self.assertEqual(state.active_diarizer_sessions, 1)

                # A second dictation on the shared PyTorch model must NOT enter while the first worker is active.
                second = asyncio.create_task(server.decode_pcm(state, b"\x00\x00\x80\x3f" * 160, ["en"], dictation=True))
                await asyncio.sleep(0.15)
                self.assertFalse(second.done())
                self.assertEqual(model.max_concurrent, 1)
                self.assertFalse(diarizer.speakers.closed)

                # Once the first worker exits, speaker cleanup runs cleanly and the queued dictation completes.
                release.set()
                res = await asyncio.wait_for(second, timeout=2.0)
                self.assertEqual(res["text"], "second dictation")
                self.assertEqual(model.max_concurrent, 1)
                self.assertEqual(model.saw_closed_speakers, [False])
                for _ in range(100):
                    if diarizer.speakers.closed:
                        break
                    await asyncio.sleep(0.01)
                self.assertTrue(diarizer.speakers.closed)
                self.assertEqual(state.active_diarizer_sessions, 0)
                self.assertFalse(state.inference.active)

        asyncio.run(run_check())
