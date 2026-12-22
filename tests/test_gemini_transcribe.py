import asyncio
import base64
from contextlib import nullcontext
from io import BytesIO
import json
from pathlib import Path
import struct
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch
import wave

import httpx
import numpy as np

import gemini_transcribe as gemini
from rumble_model import SAMPLE_RATE
from rust_speech import RustSpeakerSession
import server
from session_store import SessionStore
from speaker_alignment import word_records


def response(*tokens):
    annotations = []
    cursor = 0
    for index, token in enumerate(tokens):
        end = cursor + len(token.encode())
        annotations.append(dict(type="word_info", text=token, start_index=cursor, end_index=end,
                                start_offset=f"{index * .3:.3f}s", end_offset=f"{index * .3 + .2:.3f}s",
                                language_code="en-US"))
        cursor = end + 1
    part = dict(type="text", text=" ".join(tokens), annotations=annotations)
    return dict(status="completed", steps=[dict(type="model_output", content=[part])])


def fake_client(handler):
    return patch.object(gemini, "client", side_effect=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)))


class GeminiTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.store = SessionStore(self.root)
        self.key = "fixture-123456789"
        self.settings = gemini.Settings(self.store, self.key)
        self.state = SimpleNamespace(library=self.store, gemini=self.settings, inference=server.SpeechInference(),
                                     insights=SimpleNamespace(model=SimpleNamespace(audio_priority=nullcontext)))

    def test_byte_indices_and_repeated_words_keep_text_and_offsets(self):
        payload = response("café,", "שלום", "שלום")
        parsed = gemini.parse(payload, 1)
        words = word_records(parsed.text, parsed.words, 25, 1)
        self.assertEqual([word["text"] for word in words], ["café,", "שלום", "שלום"])
        self.assertEqual([word["start"] for word in words], [25, 25.3, 25.6])
        self.assertEqual(parsed.languages, ["English"])
        payload["steps"][0]["content"][0]["annotations"][1]["start_index"] = 1
        with self.assertRaises(ValueError):
            gemini.parse(payload, 1)

    async def test_settings_api_stores_only_flags_and_never_returns_secret(self):
        settings = gemini.Settings(self.store, "")
        saved = {}

        def vault(action, *args):
            if action == "get":
                return saved.get("key")
            if action == "set":
                saved["key"] = args[0]
            if action == "delete":
                del saved["key"]

        def check(request):
            self.assertEqual(request.headers["x-goog-api-key"], self.key)
            self.assertEqual(str(request.url), f"{gemini.BASE}/models/{gemini.MODEL}")
            return httpx.Response(200)

        path = "/api/settings/gemini"
        with (patch.object(server.app.state, "gemini", settings, create=True),
              patch.object(server.app.state, "draining", False, create=True),
              patch.object(gemini, "credential", side_effect=vault), fake_client(check)):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app),
                                         base_url=server.URL, headers={"Origin": server.URL}) as local:
                self.assertEqual((await local.get(path)).json(),
                                 {"source": None, "meetings": False, "dictation": False, "warning": None})
                for change, status in (({"key": self.key, "dictation": True}, 400), ({"key": self.key}, 200),
                                       ({"meetings": True}, 200), ({"dictation": True}, 200), ({"meetings": False}, 200)):
                    reply = await local.put(path, json=change)
                    self.assertEqual(reply.status_code, status)
                    self.assertNotIn(self.key, reply.text)
                self.assertEqual(saved["key"], self.key)
                self.assertNotIn(self.key, (await local.get(path)).text)
                self.assertEqual(gemini.Settings(self.store, "").enabled, {"meetings": False, "dictation": True})
                self.assertNotIn(self.key.encode(), self.store.path.read_bytes())
                self.assertEqual((await local.put(path, headers={"Origin": "https://example.org"},
                                                  json={"key": None})).status_code, 403)
                cleared = (await local.put(path, json={"key": None})).json()
                self.assertFalse(cleared["dictation"])
                self.assertFalse(saved)

    async def test_environment_precedence_and_disabled_scopes(self):
        with patch.object(gemini, "credential") as vault, patch.object(gemini, "client") as connect:
            self.assertEqual((await self.settings.status())["source"], "environment")
            with self.assertRaises(gemini.SettingsError):
                await self.settings.update({"key": "other-key"})
            for scope in ("meetings", "dictation"):
                async with gemini.batch(self.settings, scope, ()) as work:
                    self.assertIsNone(work)
            vault.assert_not_called()
            connect.assert_not_called()

    async def test_meeting_parallel_replies_use_one_local_speaker_timeline_and_resume(self):
        self.settings.persist(True, False)
        self.state.library = Mock()
        # Feed known speaker activity through the actual Jaro speaker and word matcher.
        diarizer = self.state.diarizer = Mock()
        session = RustSpeakerSession(diarizer, 1)
        diarizer.session.return_value = session
        pushed, uploaded, finished = [], [], []
        ready = asyncio.Event()

        def push(_session, pcm, **kwargs):
            if not pcm:
                return struct.pack("<I", 0)
            index = len(pushed)
            pushed.append(index)
            activity = np.zeros((100, 8), dtype="<f4")
            activity[:, index % 2] = 1
            return struct.pack("<Iqi", 1, index * 100, 100) + activity.tobytes()

        diarizer._push_raw.side_effect = push

        async def blocks(*args, **kwargs):
            for n in range(1, 5):
                yield np.full(SAMPLE_RATE, n / 8, dtype="<f4").tobytes()

        async def handle(request):
            body = json.loads(request.content)
            self.assertEqual(body["model"], gemini.MODEL)
            self.assertFalse(body["store"])
            self.assertEqual(body["generation_config"]["transcription_config"]["mode"],
                             {"type": "verbatim", "timestamp_granularities": ["word"]})
            self.assertNotIn("private vocabulary", request.content.decode())
            with wave.open(BytesIO(base64.b64decode(body["input"][0]["data"]))) as wav:
                n = int.from_bytes(wav.readframes(1), "little") // 4096
            uploaded.append(n)
            if len(uploaded) == 3:
                ready.set()
            await asyncio.wait_for(ready.wait(), 2)
            if n == 2:
                await asyncio.sleep(.04)
            finished.append(n)
            return httpx.Response(200, json=response(f"Block{n}"))

        options = dict(recording=True, meeting=True, languageHints=["en"], diarization=True,
                       finalTranscription=gemini.MODEL)
        with (patch.object(server, "audio_blocks", blocks), fake_client(handle),
              patch.object(server, "decode_pcm", new_callable=AsyncMock) as local):
            await server.process_mixed_audio(self.state, "id", self.root / "mix.wav", options, 4,
                                             checkpoint=48000, progress_only=True, emit=lambda **_: None,
                                             vocabulary=["private vocabulary"])
            local.assert_not_awaited()
        self.assertEqual(pushed, [0, 1, 2, 3])
        self.assertEqual(sorted(uploaded), [2, 3, 4])
        self.assertEqual(finished[-1], 2)
        writes = self.state.library.append.call_args_list
        self.assertEqual([c.kwargs["next_frame"] for c in writes], [96000, 144000, 192000])
        words = [call.args[1]["words"][0] for call in writes]
        self.assertEqual([(w["text"], w["speaker"], w["start"]) for w in words],
                         [("Block2", 2, 1), ("Block3", 1, 2), ("Block4", 2, 3)])

    async def test_no_upload_for_prior_local_meeting_opt_out_session_or_sdk(self):
        pcm = np.full(SAMPLE_RATE, .2, dtype="<f4").tobytes()

        async def blocks(*args, **kwargs):
            yield pcm

        self.state.library = Mock()
        with (patch.object(server, "audio_blocks", blocks), patch.object(gemini, "client") as connect,
              patch.object(server, "decode_pcm", return_value=dict(text="Local", segments=[], words=[]))):
            for meeting, model, enabled in [(True, None, True), (True, gemini.MODEL, False), (False, gemini.MODEL, True)]:
                self.settings.persist(enabled, True)
                options = dict(recording=True, meeting=meeting, languageHints=[], diarization=False, finalTranscription=model)
                await server.process_mixed_audio(self.state, "id", self.root / "mix.wav", options, 1, checkpoint=0,
                                                 progress_only=True, emit=lambda **_: None, vocabulary=())
            result = await server.transcribe_dictation(self.state, None, [], (), allow_hosted=True, sdk=True)
            self.assertEqual(result["text"], "Local")
            connect.assert_not_called()

    async def test_dictation_preserves_order_and_falls_back_without_provider_error_details(self):
        self.settings.persist(False, True)
        started = asyncio.Event()

        async def blocks(*args, **kwargs):
            for n in (1, 2):
                yield np.full(SAMPLE_RATE, n / 8, dtype="<f4").tobytes()

        async def handle(request):
            with wave.open(BytesIO(base64.b64decode(json.loads(request.content)["input"][0]["data"]))) as wav:
                first = int.from_bytes(wav.readframes(1), "little") == 4096
            if first:
                started.set()
                await asyncio.sleep(.01)
                return httpx.Response(200, json=response("Hosted"))
            await asyncio.wait_for(started.wait(), 2)
            return httpx.Response(429, text=self.key)

        with (patch.object(server, "audio_blocks", blocks), fake_client(handle),
              patch.object(server, "decode_pcm", return_value=dict(text="Local")) as local,
              self.assertLogs(gemini.logger, "WARNING") as logs):
            result = await server.transcribe_dictation(self.state, None, (), (), allow_hosted=True)
        self.assertEqual(result["text"], "Hosted Local")
        self.assertEqual(result["speechEngine"], "gemini-local")
        local.assert_awaited_once()
        self.assertNotIn(self.key, str(logs.output))
        self.assertTrue(self.settings.warning)

    async def test_switch_off_blocks_queued_requests_and_exit_cancels_inflight(self):
        self.settings.persist(True, False)
        self.settings.slots = asyncio.Semaphore(1)
        started = asyncio.Event()
        cancelled = asyncio.Event()
        pcm = np.full(SAMPLE_RATE, .2, dtype="<f4").tobytes()

        async def slow(_request):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        with fake_client(slow):
            async with gemini.batch(self.settings, "meetings", []) as job:
                job.submit(pcm)
                await asyncio.wait_for(started.wait(), 2)
                job.submit(pcm)
                queued = job.tasks[-1]
                await self.settings.update({"meetings": False})
                job.tasks[0].cancel()
                self.assertIsNone(await asyncio.wait_for(queued, 2))
            self.assertTrue(cancelled.is_set())
            self.settings.persist(True, False)
            started.clear()
            cancelled.clear()
            async with gemini.batch(self.settings, "meetings", []) as job:
                job.submit(pcm)
                await asyncio.wait_for(started.wait(), 2)
            self.assertTrue(cancelled.is_set())

    async def test_verify_rejection_and_locked_vault_do_not_send_audio_or_store_keys(self):
        def reject(request):
            self.assertEqual(request.method, "GET")
            self.assertFalse(request.content)
            return httpx.Response(403, text=self.key)

        settings = gemini.Settings(self.store, "")
        with fake_client(reject), patch.object(gemini, "credential") as vault:
            with self.assertRaises(gemini.SettingsError) as error:
                await settings.update({"key": self.key})
            self.assertNotIn(self.key, str(error.exception))
            vault.assert_not_called()
            settings.persist(False, True)
            vault.side_effect = gemini.SettingsError("locked")
            with self.assertLogs(gemini.logger, "WARNING"):
                async with gemini.batch(settings, "dictation", []) as work:
                    self.assertIsNone(work)
            self.assertFalse((await settings.update({"dictation": False}))["dictation"])

    def test_incomplete_and_invalid_times_cannot_be_committed(self):
        for wrong in ("nan", "-0.01s", "2s", "Infinity"):
            payload = response("Timed")
            payload["steps"][0]["content"][0]["annotations"][0]["end_offset"] = wrong
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                gemini.parse(payload, 1)
        with self.assertRaises(ValueError):
            gemini.parse({**response("Partial"), "status": "incomplete"}, 1)
        payload = response("Lost", "word")
        del payload["steps"][0]["content"][0]["annotations"][0]
        with self.assertRaises(ValueError):
            gemini.parse(payload, 1)
