import asyncio
import hashlib
import json
import math
import struct
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, call, patch

import httpx

import audio_file
import rust_speech
import server


class RustSpeechTests(unittest.TestCase):
    def test_window_terms_stay_off_urls_and_remote_requests(self):
        async def check():
            def handle(request):
                self.assertNotIn("MacBook", str(request.url))
                if request.url.host == "127.0.0.1":
                    self.assertEqual(json.loads(request.headers["x-jaro-screen-terms"]), ["MacBook", "André"])
                else:
                    self.assertNotIn("x-jaro-screen-terms", request.headers)
                return httpx.Response(200, json={"text": "ok"})

            async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
                for url in ("http://127.0.0.1", "https://localhost.example.org"):
                    client = rust_speech.RustSpeechClient(url, http=http)
                    await client.transcribe_pcm(bytes(4), screen_terms=("MacBook", "André"))
        asyncio.run(check())

    def test_existing_text_never_sent_to_remote_speech_server(self):
        http = AsyncMock()
        client = rust_speech.RustSpeechClient("https://localhost.example.org", http=http)
        self.assertIsNone(asyncio.run(client.process_text("private", ("format",), "en")))
        http.post.assert_not_awaited()

    def test_menu_speech_switch_forbids_downloads_but_settings_can_install(self):
        async def check():
            for menu in (True, False):
                headers = {"origin": server.URL}
                if menu:
                    headers["X-Jaro-Installed-Only"] = "1"
                state = SimpleNamespace(draining=False, speech_model_setup=None)
                request = SimpleNamespace(headers=headers, app=SimpleNamespace(state=state))
                with (
                    patch.object(server, "cohere_binary", return_value=Path("test")),
                    patch.object(server, "speech_model_settings", return_value={}),
                    patch.object(server, "start_job") as job,
                    patch.object(server, "ensure_cohere_speech", new_callable=AsyncMock) as ensure,
                    patch.object(server, "save_speech_model") as save,
                ):
                    await server.set_speech_model(request, "cohere")
                    await job.call_args.args[1]
                    ensure.assert_awaited_once_with(state, "cohere", install=not menu)
                    save.assert_called_once_with(state, "cohere")
                    self.assertIsNone(state.speech_model_setup)
        asyncio.run(check())

    def test_cohere_offline_install_serializes_concurrent_verified_downloads(self):
        data = b"pinned Cohere model"
        key = "cohere-nano"

        async def install(root):
            source, target = root / "offline cache", root / "speech-models"
            source.mkdir()
            filename = rust_speech.cohere_filename(key)
            (source / filename).write_bytes(data)

            async def copy(*args):
                self.assertEqual(args[-1], (source / filename).resolve().as_uri())
                # Let the second installer reach the lock before the first publishes the file.
                await asyncio.sleep(.02)
                args[args.index("--output") + 1].write_bytes(data)
                return SimpleNamespace(returncode=0, wait=AsyncMock(return_value=0))

            with patch.object(asyncio, "create_subprocess_exec", side_effect=copy) as curl:
                results = await asyncio.gather(*(rust_speech.download_cohere_gguf(target, key, allow_download=True,
                                                                                 source=source) for _ in range(2)))
                self.assertEqual(results, [target / filename] * 2)
                curl.assert_awaited_once()
            self.assertEqual((target / filename).read_bytes(), data)
            self.assertFalse((target / filename).with_suffix(".partial").exists())

        variant, revision, _, _ = rust_speech.COHERE_MODELS[key]
        with TemporaryDirectory() as temp, patch.dict(rust_speech.COHERE_MODELS, {
            key: (variant, revision, len(data), hashlib.sha256(data).hexdigest()),
        }):
            asyncio.run(install(Path(temp)))

    def test_rumble_download_resumes_and_reuses_verified_model(self):
        data = b"pinned model"

        async def resume(*args):
            self.assertIn("--continue-at", args)
            partial = args[args.index("--output") + 1]
            with partial.open("ab") as stream:
                stream.write(data[stream.tell():])
            return SimpleNamespace(returncode=0, wait=AsyncMock(return_value=0))

        with TemporaryDirectory() as directory, patch.multiple(
            rust_speech, RUMBLE_GGUF_BYTES=len(data), RUMBLE_GGUF_SHA256=hashlib.sha256(data).hexdigest(),
        ), patch.object(asyncio, "create_subprocess_exec", side_effect=resume) as curl:
            model = Path(directory) / rust_speech.RUMBLE_GGUF_NAME
            partial = model.with_suffix(".partial")
            partial.write_bytes(data[:4])
            self.assertEqual(asyncio.run(rust_speech.download_rumble_gguf(model.parent)), model)
            self.assertEqual(model.read_bytes(), data)
            self.assertFalse(partial.exists())
            self.assertEqual(asyncio.run(rust_speech.download_rumble_gguf(model.parent)), model)
            curl.assert_awaited_once()

    def test_rumble_download_discards_invalid_weights(self):
        async def download(*args):
            args[args.index("--output") + 1].write_bytes(b"bad")
            return SimpleNamespace(returncode=0, wait=AsyncMock(return_value=0))

        with TemporaryDirectory() as directory, patch.multiple(
            rust_speech, RUMBLE_GGUF_BYTES=3, RUMBLE_GGUF_SHA256=hashlib.sha256(b"abc").hexdigest(),
        ), patch.object(asyncio, "create_subprocess_exec", side_effect=download):
            with self.assertRaisesRegex(ValueError, "failed verification"):
                asyncio.run(rust_speech.download_rumble_gguf(Path(directory)))
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_decimate_pcm16_48k_to_16k_f32_preserves_length_and_dc(self):
        # 0.5 s of 48 kHz mono s16le constant value ~0.5
        frames = 24_000
        raw = struct.pack("<h", 16384) * frames
        out = audio_file.decimate_pcm16_to_16k_f32(raw, 48_000)
        self.assertIsNotNone(out)
        assert out is not None
        self.assertEqual(len(out), 8_000 * 4)
        samples = struct.unpack(f"<{len(out) // 4}f", out)
        self.assertTrue(all(math.isclose(v, 0.5, abs_tol=1e-3) for v in samples))

    def test_decimate_pcm16_rejects_unsupported_rate_or_odd_bytes(self):
        self.assertIsNone(audio_file.decimate_pcm16_to_16k_f32(b"\x00\x00", 44_100))
        self.assertIsNone(audio_file.decimate_pcm16_to_16k_f32(b"\x00", 48_000))
        self.assertIsNone(audio_file.decimate_pcm16_to_16k_f32(b"", 16_000))

    def test_rust_speech_client_stream_and_transcribe_over_mock_transport(self):
        requests_seen = []

        def handler(request: httpx.Request) -> httpx.Response:
            body_json = json.loads(request.content.decode()) if request.url.path == "/v1/streams" else None
            requests_seen.append((
                request.method,
                request.url.path,
                request.headers.get("x-jard-token"),
                dict(request.url.params),
                body_json,
            ))
            if request.url.path == "/v1/prewarm":
                return httpx.Response(202, json={"warming": True})
            if request.url.path == "/v1/transcribe":
                return httpx.Response(200, json={"text": "Hello from Rust", "inferenceMs": 42, "durationMs": 1200, "source": "offline"})
            if request.url.path == "/v1/streams":
                return httpx.Response(201, json={"id": 7, "ownerToken": "jaro_tok", "partials": True, "nativeStreaming": True, "leaseMs": 15000})
            if request.url.path == "/v1/streams/7/audio":
                return httpx.Response(204)
            if request.url.path == "/v1/streams/7/events":
                body = (
                    'data: {"type":"partial","stable":"Hello","tentative":" world"}\n\n'
                    'data: {"type":"final","text":"Hello world","inferenceMs":38,"durationMs":1000,"source":"stream"}\n\n'
                )
                return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})
            if request.url.path == "/v1/streams/7/finish":
                return httpx.Response(200, json={"text": "Hello world", "inferenceMs": 38, "durationMs": 1000, "source": "stream"})
            return httpx.Response(404)

        async def run():
            transport = httpx.MockTransport(handler)
            async with httpx.AsyncClient(transport=transport) as http:
                client = rust_speech.RustSpeechClient("http://127.0.0.1:8766", token="secret", http=http)
                self.assertTrue(await client.prewarm())
                res = await client.transcribe_pcm(b"\x00\x00\x00\x00", languages=("he", "en"), vocabulary=("Jaro",))
                self.assertEqual(res["text"], "Hello from Rust")
                self.assertEqual(res["inferenceMs"], 42)

                stream = await client.open_stream(
                    sample_rate=48_000, sample_format="s16le", languages=("he",), partials=True,
                )
                await stream.feed(b"\x00\x00" * 160)
                seen = [event async for event in stream.events()]
                self.assertEqual(seen[0]["type"], "partial")
                self.assertEqual(seen[0]["stable"], "Hello")
                self.assertEqual(seen[0]["tentative"], " world")
                self.assertEqual(seen[1]["type"], "final")
                final = await stream.finish()
                self.assertEqual(final["text"], "Hello world")

        asyncio.run(run())
        self.assertTrue(all(token == "secret" for _, _, token, _, _ in requests_seen))
        transcribe_params = next(params for _, path, _, params, _ in requests_seen if path == "/v1/transcribe")
        self.assertEqual(transcribe_params["languages"], "he,en")
        self.assertIn("Hebrew, English", transcribe_params["prompt"])
        stream_body = next(body for _, path, _, _, body in requests_seen if path == "/v1/streams")
        self.assertEqual(stream_body["languages"], ["he"])
        self.assertIn("Hebrew", stream_body["prompt"])

    def test_schedule_prewarm_delegates_to_rust_speech_when_configured(self):
        async def run():
            rust = SimpleNamespace(prewarm=AsyncMock(return_value=True))
            state = SimpleNamespace(status="loading", draining=False, rust_speech=rust, rust_speech_checked=True)
            scheduled = server.schedule_prewarm(state)
            self.assertTrue(scheduled)
            await state.prewarm_task
            rust.prewarm.assert_awaited_once()

        asyncio.run(run())

    def test_native_speech_endpoint_reports_bundled_rust_helper_and_requires_token(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        app = FastAPI()
        app.get("/api/native/speech-endpoint")(server.native_speech_endpoint)
        app.state.native_token = "a" * 64
        app.state.rust_speech_checked = True
        app.state.rust_speech = rust_speech.RustSpeechClient("http://127.0.0.1:54321", token="tok123")

        client = TestClient(app)
        # Missing token -> rejected
        self.assertEqual(client.get("/api/native/speech-endpoint").status_code, 403)
        # Browser Origin -> rejected
        self.assertEqual(
            client.get(
                "/api/native/speech-endpoint",
                headers={"X-Jard-Token": "a" * 64, "Origin": "http://127.0.0.1:8765"},
            ).status_code,
            403,
        )
        # Valid native token -> returns bundled endpoint with no-store
        resp = client.get("/api/native/speech-endpoint", headers={"X-Jard-Token": "a" * 64})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers.get("cache-control"), "no-store")
        self.assertEqual(resp.json(), {"url": "http://127.0.0.1:54321", "token": "tok123"})

        headers = {"X-Jard-Token": "a" * 64}
        for model in ("cohere-nano", "cohere"):
            with self.subTest(model=model):
                app.state.speech_model = model
                self.assertEqual(client.get("/api/native/speech-endpoint", params={"language": "en"}, headers=headers).json(),
                                 {"url": None, "token": None})
                for hints in (["he"], ["en", "he"]):
                    self.assertEqual(client.get("/api/native/speech-endpoint", params={"language": hints}, headers=headers).json(),
                                     resp.json())

        # Inactive Rust speech -> nulls
        app.state.rust_speech = None
        resp2 = client.get("/api/native/speech-endpoint", headers={"X-Jard-Token": "a" * 64})
        self.assertEqual(resp2.status_code, 200)
        self.assertEqual(resp2.json(), {"url": None, "token": None})

    def test_mac_bridge_checks_model_for_each_dictation_preview(self):
        import desktop.mac_bridge as mac_bridge

        async def run():
            with TemporaryDirectory() as temp:
                engine_http = httpx.AsyncClient(headers={"X-Jard-Token": "engine-secret"})
                bridge = mac_bridge.MacBridge(Path(temp), engine_http)
                api_mock = AsyncMock(side_effect=[
                    {"url": "http://127.0.0.1:55555", "token": "secret-tok"},
                    {"url": None, "token": None},
                ])
                try:
                    with patch.dict("os.environ", {"JARD_SPEECH_URL": ""}, clear=False), patch.object(
                        bridge, "api", api_mock
                    ):
                        client1 = await bridge._rust_speech_client(("he",))
                        client2 = await bridge._rust_speech_client(("en",))
                        self.assertIsNotNone(client1)
                        self.assertIsNone(client2)
                        self.assertEqual(client1.base_url, "http://127.0.0.1:55555")
                        self.assertEqual(client1.token, "secret-tok")
                        # Separate HTTP client ensures engine X-Jard-Token is never leaked to speech URLs.
                        self.assertIsNot(client1.http, engine_http)
                        self.assertNotIn("x-jard-token", {k.lower() for k in client1.http.headers})
                        self.assertEqual(api_mock.await_args_list, [
                            call("GET", "native/speech-endpoint", params={"language": ("he",)}),
                            call("GET", "native/speech-endpoint", params={"language": ("en",)}),
                        ])
                finally:
                    if bridge._speech_http is not None:
                        await bridge._speech_http.aclose()
                    await engine_http.aclose()

        asyncio.run(run())

    def test_cohere_uses_native_word_timing_on_the_meeting_timeline(self):
        async def run():
            state = SimpleNamespace(inference=server.SpeechInference(), speech_model="cohere-nano")
            client = SimpleNamespace(transcribe_pcm_aligned=AsyncMock(return_value={
                "text": "Oh, hello world.", "language": None, "ln_post": None,
                "words": [{"text": "hello", "startMs": 300, "endMs": 600},
                          {"text": "world.", "startMs": 600, "endMs": 1000}],
            }))
            pcm = struct.pack("<f", 0.1) * 16_000
            with patch("server.selected_cohere_speech", new=AsyncMock(return_value=client)), \
                    patch("server.ensure_cpu_aligner") as rumble_aligner:
                result = await server.decode_pcm(state, pcm, ("en",), offset=32_000,
                                                 live=True, timed_output=True, screen_nonspeech=True)
            rumble_aligner.assert_not_called()
            client.transcribe_pcm_aligned.assert_awaited_once_with(
                pcm, languages=("en",), vocabulary=(), screen_speech=True, include_ln_post=True,
            )
            self.assertEqual(result["language"], "English")
            self.assertEqual(result["model"], "CohereLabs/cohere-transcribe-2.0-nano")
            self.assertEqual(result["words"], [
                {"text": "Oh,", "separator": " ", "start": None, "end": None, "blockStart": 2.0},
                {"text": "hello", "separator": " ", "start": 2.3, "end": 2.6},
                {"text": "world.", "separator": "", "start": 2.6, "end": 3.0},
            ])

        asyncio.run(run())

    def test_cohere_request_failure_falls_back_and_updates_live_speakers_once(self):
        async def run():
            cohere = SimpleNamespace(transcribe_pcm_aligned=AsyncMock(side_effect=httpx.ReadError("helper exited")))
            rumble = SimpleNamespace(transcribe_pcm_aligned=AsyncMock(return_value={
                "text": "Recovered", "language": "English", "ln_post": None,
            }))
            received = []
            speakers = SimpleNamespace(
                push=lambda _pcm, offset: received.append(offset),
                label=lambda *args, **kwargs: ([], []),
            )
            state = SimpleNamespace(inference=server.SpeechInference(), rust_speech=rumble,
                                    rust_speech_checked=True, speech_model="cohere")
            pcm = struct.pack("<f", 0.1) * 16_000
            with patch("server.selected_cohere_speech", new=AsyncMock(return_value=cohere)), \
                    patch("server.ensure_cpu_aligner", return_value=None), self.assertLogs("uvicorn.error", "WARNING"):
                result = await server.decode_pcm(state, pcm, ("en",), speakers=speakers, offset=32_000,
                                                 live=True, vocabulary=("Jaro",))
            self.assertEqual(result["text"], "Recovered")
            self.assertEqual(result["model"], "Reson8/Rumble-2-Flash")
            self.assertEqual(received, [32_000])
            self.assertEqual(rumble.transcribe_pcm_aligned.await_args.kwargs["vocabulary"], ("Jaro",))

        asyncio.run(run())

    def test_tentative_meeting_preview_uses_rust_while_committed_turn_preserves_pytorch_diarization(self):
        from contextlib import asynccontextmanager
        import wave
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        @asynccontextmanager
        async def audio_priority():
            yield

        with TemporaryDirectory() as temp:
            root = Path(temp)
            stage_dir = root / "staging"
            stage_dir.mkdir()
            stage_id = "11111111-1111-4111-8111-111111111111"
            wav_path = stage_dir / stage_id
            with wave.open(str(wav_path), "wb") as stream:
                stream.setparams((1, 2, 48_000, 0, "NONE", "not compressed"))
                stream.writeframes(b"\x00\x00" * (48_000 * 2))

            app = FastAPI()
            app.post("/api/native/staging/{key}/preview")(server.preview_stage)
            app.state.status = "ready"
            app.state.native_token = "b" * 64
            app.state.staging = stage_dir
            app.state.live_speakers = {}
            app.state.rust_speech_checked = True
            rust_mock = SimpleNamespace(
                transcribe_pcm=AsyncMock(return_value={"text": "rust tentative", "language": "English"})
            )
            app.state.rust_speech = rust_mock
            app.state.insights = SimpleNamespace(model=SimpleNamespace(audio_priority=audio_priority))

            fake_speakers = object()
            pytorch_decode = AsyncMock(
                return_value={
                    "text": "committed pytorch turn",
                    "language": "English",
                    "segments": [{"speaker": 1, "start": 0.0, "end": 1.0, "text": "committed pytorch turn"}],
                    "words": [{"start": 0.1, "end": 0.4, "text": "committed"}],
                }
            )
            with (
                patch.object(server, "decode_pcm", pytorch_decode),
                patch.object(server, "live_speakers", AsyncMock(return_value=fake_speakers)),
                patch.object(server, "speech_vocabulary", AsyncMock(return_value=())),
            ):
                client = TestClient(app)
                # 1. Tentative single-language preview -> routes to Rust, skips PyTorch
                r_tent = client.post(
                    f"/api/native/staging/{stage_id}/preview",
                    params={"start": 0, "frames": 48_000, "tentative": "true", "meeting": "true", "language": "en"},
                    headers={"X-Jard-Token": "b" * 64},
                )
                self.assertEqual(r_tent.status_code, 200)
                self.assertEqual(r_tent.json()["text"], "rust tentative")
                self.assertTrue(r_tent.json()["tentative"])
                rust_mock.transcribe_pcm.assert_awaited_once()
                pytorch_decode.assert_not_awaited()

                # 2. Committed meeting turn (tentative=false) -> MUST stay on PyTorch with speakers + timed_output=True
                r_commit = client.post(
                    f"/api/native/staging/{stage_id}/preview",
                    params={"start": 0, "frames": 48_000, "meeting": "true", "diarization": "true", "language": "en"},
                    headers={"X-Jard-Token": "b" * 64},
                )
                self.assertEqual(r_commit.status_code, 200)
                body = r_commit.json()
                self.assertEqual(body["text"], "committed pytorch turn")
                self.assertEqual(body["segments"][0]["speaker"], 1)
                self.assertEqual(body["words"][0]["start"], 0.1)
                # Rust was NOT called again for the committed turn
                rust_mock.transcribe_pcm.assert_awaited_once()
                pytorch_decode.assert_awaited_once()
                call_args = pytorch_decode.await_args
                self.assertIs(call_args.args[3], fake_speakers)
                self.assertTrue(call_args.kwargs["timed_output"])

    def test_load_speech_defers_pytorch_when_bundled_rust_speech_is_ready(self):
        async def run():
            from fastapi import FastAPI

            app = FastAPI()
            app.state.status = "loading"
            app.state.model = None
            app.state.model_lazy = False
            app.state.model_lock = asyncio.Lock()
            app.state.model_last_used = 0.0
            app.state.diarizer = None
            app.state.diarizer_lazy = False
            app.state.rust_speech = SimpleNamespace(prewarm=AsyncMock())
            app.state.rust_speech_checked = True
            app.state.insights = SimpleNamespace(model=SimpleNamespace(audio_priority=AsyncMock()))

            with (
                patch.object(server, "bundled_speech_available_locally", return_value=True),
                patch.object(server, "speech_weights_installed", return_value=True),
                patch.object(server, "diarization_installed", return_value=True),
                patch.object(server, "load_model", AsyncMock()) as eager_load,
            ):
                await server.load_speech(app)

            eager_load.assert_not_awaited()
            self.assertEqual(app.state.status, "ready")
            self.assertIsNone(app.state.model)
            self.assertTrue(app.state.model_lazy)
            self.assertTrue(app.state.diarizer_lazy)

        asyncio.run(run())

    def test_lazy_model_loads_on_demand_and_unloads_when_idle(self):
        import weakref

        async def run():
            released_while_dead = []
            model_ref = None

            class FakeModel:
                device = "mps"
                aligner = None

                def enable_alignment(self):
                    self.aligner = object()

                def release_device_cache(self):
                    pass

            state = SimpleNamespace(
                model=None,
                model_lazy=True,
                model_lock=asyncio.Lock(),
                model_last_used=0.0,
                diarizer=None,
                diarizer_lazy=False,
                rust_speech=object(),
                rust_speech_checked=True,
                draining=False,
                jobs=set(),
                submitting=set(),
                live_speakers={},
                portable_recording=None,
                inference=server.SpeechInference(),
            )

            with (
                patch.object(server, "RumbleModel", FakeModel),
                patch.object(server, "diarization_installed", return_value=False),
                patch.object(server.time, "monotonic", return_value=100.0),
            ):
                loaded = await server.ensure_model(state)
                self.assertIsInstance(loaded, FakeModel)
                self.assertIsNotNone(loaded.aligner)
                self.assertEqual(state.model_last_used, 100.0)
                model_ref = weakref.ref(loaded)
                del loaded

            def check_release():
                released_while_dead.append(model_ref() is None)

            # Too soon -> stays loaded
            with patch.object(server.time, "monotonic", return_value=150.0):
                await server.maybe_unload_idle_model(state)
            self.assertIsNotNone(state.model)

            # Diarizer still active -> stays loaded
            state.diarizer = object()
            with patch.object(server.time, "monotonic", return_value=500.0):
                await server.maybe_unload_idle_model(state)
            self.assertIsNotNone(state.model)
            state.diarizer = None

            # Idle past threshold -> model is garbage-collected BEFORE MPS cache release runs
            with (
                patch.object(server.time, "monotonic", return_value=500.0),
                patch.object(server, "_release_idle_memory", side_effect=check_release),
            ):
                await server.maybe_unload_idle_model(state)
            self.assertIsNone(state.model)
            self.assertEqual(released_while_dead, [True])

        asyncio.run(run())

    def test_transcribe_pcm_aligned_decodes_binary_ln_post_and_maps_hebrew(self):
        import struct
        import numpy as np

        states = np.arange(2 * 896, dtype="<f4").reshape(2, 896)
        meta = json.dumps({
            "text": "שלום עולם",
            "language": "he",
            "inferenceMs": 42,
            "durationMs": 1000,
            "source": "offline",
            "lnPostFrames": 2,
            "lnPostDim": 896,
        }).encode("utf-8")
        body = struct.pack("<I", len(meta)) + meta + states.tobytes()

        def handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.url.path, "/v1/transcribe")
            self.assertEqual(request.url.params.get("includeLnPost"), "true")
            return httpx.Response(200, content=body, headers={"Content-Type": "application/octet-stream"})

        async def run():
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
                client = rust_speech.RustSpeechClient("http://127.0.0.1:8766", "tok", http=http)
                result = await client.transcribe_pcm_aligned(b"\x00\x00\x00\x00" * 160, include_ln_post=True)
            self.assertEqual(result["text"], "שלום עולם")
            self.assertEqual(result["language"], "Hebrew")
            self.assertIsNotNone(result["ln_post"])
            self.assertEqual(result["ln_post"].shape, (2, 896))
            self.assertTrue(np.array_equal(result["ln_post"], states))

        asyncio.run(run())

    def test_decode_pcm_uses_rust_aligned_and_cpu_aligner_without_loading_pytorch(self):
        import numpy as np

        class FakeAligner:
            def __init__(self):
                self.words_called = False

            def confidently_blank(self, states):
                return False

            def words(self, text, states):
                self.words_called = True
                return [(0, (0.1, 0.4)), (6, (0.5, 0.9))]

        class FakeSpeakers:
            def __init__(self):
                self.pushed = []

            def push(self, pcm, offset=None, *, final=False):
                self.pushed.append((len(pcm), offset, final))

            def label(self, text, words, offset, duration, *, include_word_times=False):
                return (
                    [{"speaker": 1, "start": 0.1, "end": 0.9, "text": text}],
                    [{"text": "hello", "separator": " ", "start": 0.1, "end": 0.4, "speaker": 1}] if include_word_times else [],
                )

            def intervals(self, offset, duration):
                return [{"speaker": 1, "start": 0.1, "end": 0.9}]

        async def run():
            aligner = FakeAligner()
            speakers = FakeSpeakers()
            ln = np.ones((10, 896), dtype=np.float32)
            rust_mock = SimpleNamespace(
                transcribe_pcm_aligned=AsyncMock(return_value={
                    "text": "hello world",
                    "language": "English",
                    "inferenceMs": 55,
                    "durationMs": 1000,
                    "source": "offline",
                    "ln_post": ln,
                })
            )
            state = SimpleNamespace(
                rust_speech=rust_mock,
                rust_speech_checked=True,
                cpu_aligner=aligner,
                model=None,
                model_lazy=True,
                diarizer_last_used=0.0,
                inference=server.SpeechInference(),
            )
            pcm = (np.ones(16000, dtype="<f4") * 0.1).tobytes()
            with patch.object(server, "ensure_model", AsyncMock(side_effect=AssertionError("PyTorch should not load!"))):
                res = await server.decode_pcm(state, pcm, ("en",), speakers=speakers, offset=0, live=False, timed_output=True)
            self.assertEqual(res["text"], "hello world")
            self.assertEqual(res["language"], "English")
            self.assertTrue(aligner.words_called)
            self.assertEqual(res["segments"][0]["speaker"], 1)
            self.assertEqual(len(res["words"]), 1)
            self.assertEqual(len(res["activity"]), 1)

        asyncio.run(run())

    def test_rust_diarizer_and_speaker_session_over_mock_transport(self):
        import numpy as np

        seen = []
        probs = np.zeros((100, 8), dtype="<f4")
        probs[10:50, 0] = 0.92  # Speaker 1 active 0.10s..0.50s
        probs[55:95, 1] = 0.88  # Speaker 2 active 0.55s..0.95s
        binary_reply = struct.pack("<Iqi", 1, 0, 100) + probs.tobytes()

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append((request.method, request.url.path, request.headers.get("x-jard-token")))
            if request.url.path == "/capabilities":
                return httpx.Response(200, json={"diarizerSupported": True, "diarizerLoaded": False})
            if request.url.path == "/v1/diarize/load":
                return httpx.Response(200, json={"loaded": True, "device": "MTL0"})
            if request.url.path == "/v1/diarize/sessions":
                body = json.loads(request.content.decode())
                self.assertTrue(body["live"])
                return httpx.Response(201, json={"id": 42, "device": "MTL0"})
            if request.url.path == "/v1/diarize/sessions/42/push":
                return httpx.Response(
                    200,
                    content=binary_reply,
                    headers={"Content-Type": "application/octet-stream"},
                )
            if request.url.path == "/v1/diarize/sessions/42" and request.method == "DELETE":
                return httpx.Response(204)
            if request.url.path == "/v1/diarize/unload":
                return httpx.Response(200, json={"unloaded": True})
            return httpx.Response(404)

        with httpx.Client(transport=httpx.MockTransport(handler)) as http:
            diarizer = rust_speech.RustDiarizer(
                "http://127.0.0.1:8766", "sec", "/models/model.safetensors", http=http,
            )
            self.assertEqual(diarizer.device, "MTL0")
            sess = diarizer.session(live=True)
            pcm = np.zeros(16000, dtype="<f4").tobytes()
            sess.push(pcm, offset=0, final=True)
            self.assertTrue(sess.covers(16000))
            intervals = sess.intervals(0, 1.0)
            self.assertEqual(len(intervals), 2)
            self.assertEqual(intervals[0]["speaker"], 1)
            self.assertEqual(intervals[1]["speaker"], 2)
            segments, words = sess.label(
                "hello שלום",
                [(0, (0.15, 0.45)), (6, (0.60, 0.90))],
                0,
                1.0,
                include_word_times=True,
            )
            self.assertEqual([(s["speaker"], s["text"]) for s in segments], [(1, "hello"), (2, "שלום")])
            self.assertEqual([w["speaker"] for w in words], [1, 2])
            sess.close()
            diarizer.close()

        self.assertTrue(all(tok == "sec" for _, _, tok in seen))
        self.assertIn(("DELETE", "/v1/diarize/sessions/42", "sec"), seen)
        self.assertIn(("POST", "/v1/diarize/unload", "sec"), seen)

    def test_ensure_diarizer_prefers_rust_diarizer_when_rust_speech_is_active(self):
        async def run():
            with TemporaryDirectory() as temp:
                weights = Path(temp) / "model.safetensors"
                weights.write_bytes(b"stub")

                class FakeRustDiarizer:
                    def __init__(self, base_url, token, model_path):
                        self.base_url = base_url
                        self.token = token
                        self.model_path = model_path
                        self.device = "MTL0"

                state = SimpleNamespace(
                    diarizer=None,
                    diarizer_lazy=True,
                    diarizer_lock=asyncio.Lock(),
                    diarizer_last_used=0.0,
                    model=None,
                    model_lazy=True,
                    rust_speech=SimpleNamespace(base_url="http://127.0.0.1:8766", token="tok"),
                    rust_speech_checked=True,
                )
                with (
                    patch.object(server, "DIARIZATION_DIR", Path(temp)),
                    patch.object(server, "RustDiarizer", FakeRustDiarizer),
                ):
                    diarizer = await server.ensure_diarizer(state)
                self.assertIsInstance(diarizer, FakeRustDiarizer)
                self.assertEqual(diarizer.device, "MTL0")
                self.assertEqual(diarizer.model_path, weights)

        asyncio.run(run())

    def test_decode_pcm_restarts_crashed_bundled_rust_speech_without_loading_pytorch(self):
        import numpy as np

        async def run():
            dead_client = SimpleNamespace(
                transcribe_pcm_aligned=AsyncMock(side_effect=httpx.ConnectError("connection refused")),
                close=AsyncMock(),
            )
            fresh_client = SimpleNamespace(
                transcribe_pcm_aligned=AsyncMock(return_value={
                    "text": "recovered",
                    "language": "English",
                    "inferenceMs": 30,
                    "durationMs": 1000,
                    "source": "offline",
                    "ln_post": None,
                }),
                close=AsyncMock(),
            )
            dead_proc = SimpleNamespace(returncode=137)
            fresh_proc = SimpleNamespace(returncode=None)
            state = SimpleNamespace(
                rust_speech=dead_client,
                rust_speech_checked=True,
                rust_speech_process=dead_proc,
                library=SimpleNamespace(root=Path("/tmp")),
                draining=False,
                cpu_aligner=None,
                cpu_aligner_failed=True,
                model=None,
                model_lazy=True,
                diarizer=None,
                live_speakers={},
                inference=server.SpeechInference(),
            )
            pcm = (np.ones(16000, dtype="<f4") * 0.1).tobytes()
            with (
                patch.object(server, "start_bundled_speech", AsyncMock(return_value=(fresh_client, fresh_proc))) as restart,
                patch.object(server, "ensure_model", AsyncMock(side_effect=AssertionError("PyTorch should not load!"))),
            ):
                res = await server.decode_pcm(state, pcm, ("en",), live=True)
            self.assertEqual(res["text"], "recovered")
            restart.assert_awaited_once()
            dead_client.close.assert_awaited_once()
            self.assertIs(state.rust_speech, fresh_client)
            self.assertIs(state.rust_speech_process, fresh_proc)

        asyncio.run(run())

    def test_decode_pcm_rust_honors_speech_prefix_samples_and_skips_energy_gate_when_ctc_active(self):
        import numpy as np

        class PrefixCheckAligner:
            fps = 12.5

            def __init__(self):
                self.seen_frames = None
                self.seen_hint = None

            def confidently_blank(self, states, *, hint_text=None):
                self.seen_frames = len(states)
                self.seen_hint = hint_text
                return True

            def words(self, text, states):
                return []

        async def run():
            aligner = PrefixCheckAligner()
            rust_mock = SimpleNamespace(
                transcribe_pcm_aligned=AsyncMock(return_value={
                    "text": "trailing noise",
                    "language": "English",
                    "inferenceMs": 20,
                    "durationMs": 2000,
                    "source": "offline",
                    "ln_post": np.ones((25, 896), dtype=np.float32),
                })
            )
            state = SimpleNamespace(
                rust_speech=rust_mock,
                rust_speech_checked=True,
                cpu_aligner=aligner,
                model=None,
                model_lazy=True,
                inference=server.SpeechInference(),
            )
            # 2 seconds total, prefix = 0.8s (10 frames at 12.5 fps), both halves non-silent
            pcm = (np.ones(32000, dtype="<f4") * 0.05).tobytes()
            res = await server.decode_pcm(
                state, pcm, ("en",), live=True, screen_nonspeech=True, speech_prefix_samples=12800,
            )
            # Neural CTC screen active -> Rust crude energy gate MUST be disabled (screen_speech=False)
            self.assertFalse(rust_mock.transcribe_pcm_aligned.await_args.kwargs["screen_speech"])
            self.assertEqual(aligner.seen_frames, 10)
            self.assertEqual(aligner.seen_hint, "trailing noise")
            self.assertEqual(res["text"], "")
            self.assertIsNone(res["language"])

        asyncio.run(run())

    def test_stupase_select_device_uses_mps_fp16_on_macos_and_respects_cpu_override(self):
        import stupase_runner

        fake_torch = SimpleNamespace(
            float16="f16",
            float32="f32",
            backends=SimpleNamespace(mps=SimpleNamespace(is_available=lambda: True)),
        )
        with patch.object(stupase_runner.sys, "platform", "darwin"), patch.dict("os.environ", {"JARD_STUPASE_DEVICE": ""}, clear=False):
            self.assertEqual(stupase_runner._select_device(fake_torch), ("mps", "f16"))
        with patch.object(stupase_runner.sys, "platform", "darwin"), patch.dict("os.environ", {"JARD_STUPASE_DEVICE": "cpu"}, clear=False):
            self.assertEqual(stupase_runner._select_device(fake_torch), ("cpu", "f32"))

    def test_rust_speaker_session_recreates_reaped_session_on_404(self):
        import numpy as np

        created = []
        probs = np.zeros((10, 8), dtype="<f4")
        probs[:, 0] = 0.9
        binary_reply = struct.pack("<Iqi", 1, 0, 10) + probs.tobytes()

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/capabilities":
                return httpx.Response(200, json={"diarizerSupported": True, "diarizerLoaded": True})
            if request.url.path == "/v1/diarize/load":
                return httpx.Response(200, json={"loaded": True, "device": "MTL0"})
            if request.url.path == "/v1/diarize/sessions":
                sid = len(created) + 1
                created.append(sid)
                return httpx.Response(201, json={"id": sid, "device": "MTL0"})
            if request.url.path == "/v1/diarize/sessions/1/push":
                return httpx.Response(404, json={"error": "diarizer-session-not-found"})
            if request.url.path == "/v1/diarize/sessions/2/push":
                return httpx.Response(200, content=binary_reply)
            return httpx.Response(204)

        with httpx.Client(transport=httpx.MockTransport(handler)) as http:
            diarizer = rust_speech.RustDiarizer("http://127.0.0.1:8766", "sec", "/m.safetensors", http=http)
            sess = diarizer.session(live=True)
            sess.push(np.zeros(1600, dtype="<f4").tobytes(), offset=0, final=True)
            self.assertEqual(created, [1, 2])
            self.assertTrue(sess.covers(1600))
            sess.close()
            diarizer.close()

    def test_stupase_warm_starts_worker_without_blocking_clean_wait_false(self):
        import dictation_input

        async def run():
            with TemporaryDirectory() as tmp:
                cleanup = dictation_input.StuPASECleanup(Path(tmp))
                started = asyncio.Event()
                release = asyncio.Event()
                calls = []

                async def fake_start():
                    calls.append("start")
                    started.set()
                    await release.wait()
                    stdin = SimpleNamespace(write=lambda _b: None, drain=AsyncMock())
                    payload = b"\x01\x00\x00\x00"
                    replies = [dictation_input.HEADER.pack(len(payload)), payload]

                    async def readexactly(_n):
                        return replies.pop(0)

                    stdout = SimpleNamespace(readexactly=readexactly)
                    cleanup.worker = SimpleNamespace(
                        returncode=None, stdin=stdin, stdout=stdout, kill=lambda: None,
                        communicate=AsyncMock(return_value=(b"", b"")),
                    )

                with (
                    patch.object(cleanup, "status", return_value="ready"),
                    patch.object(cleanup, "prepare", return_value="ready"),
                    patch.object(cleanup, "_start_worker", side_effect=fake_start),
                ):
                    self.assertTrue(cleanup.warm())
                    await started.wait()
                    clean_task = asyncio.create_task(cleanup.clean(b"\x01\x00\x00\x00", wait=False))
                    await asyncio.sleep(0.02)
                    release.set()
                    out = await clean_task
                    self.assertEqual(out, b"\x01\x00\x00\x00")
                    self.assertEqual(calls, ["start"])
                    await cleanup.close()

        asyncio.run(run())

    def test_speech_idle_setting_keeps_defaults_unless_valid(self):
        for raw, expected in [("", None), ("0", None), ("59", None), ("60", 60), (" 300 ", 300),
                              ("86400", 86400), ("86401", None), ("later", None), ("9" * 5000, None)]:
            with self.subTest(raw=raw[:10]), patch.dict(rust_speech.os.environ, {"JARO_SPEECH_IDLE_SECONDS": raw}):
                self.assertEqual(rust_speech.speech_idle_seconds(), expected)
                self.assertEqual(rust_speech.speech_idle_seconds(90), expected or 90)

    def test_start_speech_process_recovers_after_cached_tmpdir_is_removed(self):
        import os
        import tempfile
        import engine_paths

        previous_tempdir = tempfile.tempdir
        previous_env = {key: os.environ.get(key) for key in ("TMPDIR", "TEMP", "TMP")}
        captured_env = {}

        async def fake_spawn(*args, **kwargs):
            captured_env.update(kwargs.get("env") or {})
            ready = Path(args[args.index("--ready-file") + 1])
            self.assertTrue(ready.parent.is_dir())
            ready.write_text("43210")
            return SimpleNamespace(returncode=None, stdin=None, terminate=lambda: None, kill=lambda: None,
                                   wait=AsyncMock(return_value=0))

        try:
            ephemeral = Path(tempfile.mkdtemp(prefix="jaro-ephemeral-test-"))
            os.environ["TMPDIR"] = str(ephemeral)
            tempfile.tempdir = str(ephemeral)
            ephemeral.rmdir()

            async def run():
                with patch.object(asyncio, "create_subprocess_exec", side_effect=fake_spawn):
                    client, _ = await rust_speech.start_speech_process(Path("/bin/echo"), Path("/tmp/model.gguf"))
                    try:
                        self.assertEqual(client.base_url, "http://127.0.0.1:43210")
                    finally:
                        await client.close()

            asyncio.run(run())
            self.assertNotEqual(captured_env.get("TMPDIR"), str(ephemeral))
            if "TMPDIR" in captured_env:
                self.assertTrue(Path(captured_env["TMPDIR"]).is_dir())
            self.assertTrue(Path(tempfile.gettempdir()).is_dir())
        finally:
            tempfile.tempdir = previous_tempdir
            for key, value in previous_env.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

    def test_daemon_temp_env_replaces_ephemeral_macos_tmpdir_unless_isolated(self):
        import engine_paths

        with TemporaryDirectory() as live_dir, TemporaryDirectory() as system_dir:
            missing = str(Path(live_dir) / "vanished")
            with patch.object(engine_paths.sys, "platform", "darwin"), \
                    patch.object(engine_paths, "darwin_user_temp_dir", return_value=system_dir):
                normal = engine_paths.daemon_temp_env({"TMPDIR": live_dir, "TEMP": live_dir})
                self.assertEqual(normal["TMPDIR"], system_dir)
                self.assertNotIn("TEMP", normal)

                isolated = engine_paths.daemon_temp_env({"TMPDIR": live_dir, "RUMBLE_DATA_DIR": live_dir})
                self.assertEqual(isolated["TMPDIR"], live_dir)

                dead_isolated = engine_paths.daemon_temp_env({"TMPDIR": missing, "RUMBLE_DATA_DIR": live_dir})
                self.assertNotIn("TMPDIR", dead_isolated)


if __name__ == "__main__":
    unittest.main()
