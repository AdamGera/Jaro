import asyncio
import base64
from collections import deque
from contextlib import nullcontext
import json
import struct
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
from fastapi import FastAPI, HTTPException
from starlette.datastructures import State
from starlette.requests import ClientDisconnect

from sdk_discovery import SDK_DISCOVERY, SDK_MAX_REQUESTS, publish_sdk, read_sdk_record, remove_sdk, sdk_identity, sdk_proof
from sdk_audio_stream import MAX_PACKET_BYTES
from sdk_embedded import owned_service, read_ready, sdk_service_status, sdk_transcription
from portable_sdk_capture import PortableSDKCapture
from portable_workspace import BOOTSTRAP, configure_workspace
from server import SpeechInference, app, portable_work_in_progress, quiesce_update, sdk_router


class EmbeddedStartupTests(unittest.TestCase):
    def test_owned_engine_reports_asgi_shutdown_failure(self):
        script = """
import sys
from contextlib import asynccontextmanager
from fastapi import FastAPI

sys.path.insert(0, sys.argv[1])
from sdk_embedded import run_owned_service

@asynccontextmanager
async def lifespan(app):
    yield
    if sys.argv[2] == "fail":
        raise OSError("Fixture could not finish engine shutdown.")

raise SystemExit(run_owned_service(lambda root, record: FastAPI(lifespan=lifespan)))
"""
        engine = Path(__file__).resolve().parents[1] / "engine"
        for mode, expected in (("clean", 0), ("fail", 1)):
            with self.subTest(mode=mode):
                with owned_service([sys.executable, "-B", "-c", script, str(engine), mode]) as (_, process):
                    self.assertIsNone(process.poll())
                self.assertEqual(process.returncode, expected)

    def test_reads_fragmented_handshake_and_checks_the_owned_pid(self):
        script = """
import json, os, sys, time
port = 12345
record = json.dumps(dict(type="ready", url=f"http://127.0.0.1:{port}", port=port, apiVersion=1,
                         pid=os.getpid() + int(sys.argv[1]), token="a" * 64, libraryId="b" * 64))
print(record[:40], end="", flush=True)
time.sleep(0.02)
print(record[40:], flush=True)
"""
        for pid_offset in (0, 1):
            with subprocess.Popen([sys.executable, "-c", script, str(pid_offset)], stdout=subprocess.PIPE) as child:
                if pid_offset == 0:
                    self.assertEqual(read_ready(child, 5)["pid"], child.pid)
                else:
                    with self.assertRaisesRegex(RuntimeError, "invalid embedded startup record"):
                        read_ready(child, 5)

    def test_readiness_wait_is_bounded_on_a_child_with_an_open_pipe(self):
        with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
            try:
                with self.assertRaisesRegex(RuntimeError, "did not become ready"):
                    read_ready(child, 0.05)
            finally:
                child.stdin.close()


class SDKStreamTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.app = FastAPI()
        self.app.include_router(sdk_router)
        state = self.app.state
        state.sdk = {"token": "a" * 64}
        state.status = "ready"
        state.draining = False
        state.jobs = set()
        state.inference = SpeechInference()
        state.portable_dictation = SimpleNamespace(busy=False)
        state.insights = SimpleNamespace(model=SimpleNamespace(audio_priority=nullcontext))
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app),
                                        base_url="http://127.0.0.1/api/sdk/v1")
        self.addAsyncCleanup(self.client.aclose)
        self.auth = {"Authorization": "Bearer " + state.sdk["token"]}
        vocabulary = patch("server.speech_vocabulary", return_value=("test phrase",))
        vocabulary.start()
        self.addCleanup(vocabulary.stop)

    async def test_processing_requires_opt_in_and_uses_default_profile_only(self):
        state = self.app.state
        state.native_token = "test"
        route = "/processing?process=global"
        payload = {"text": "  um foo new line hello "}
        async def send(path=route, **kwargs):
            return await self.client.post(path, headers=self.auth, **(kwargs or {"json": payload}))

        settings = {"dictation.outputProfiles": "app:Mail | lowercase\ndefault | fillers, replace, format",
                    "dictation.replacements": "foo => Jaro"}
        self.assertEqual((await self.client.post(route, json=payload)).status_code, 401)
        with patch.dict("os.environ", JARO_SDK_OUTPUT_PROCESSING="0"):
            self.assertEqual((await send()).status_code, 403)
        with patch.dict("os.environ", JARO_SDK_OUTPUT_PROCESSING="1"), patch(
                "server.sdk_desktop_request", return_value=settings):
            state.sdk_processing = True
            self.assertEqual((await send()).status_code, 429)
            state.sdk_processing = False
            for bad in ["/processing", route + "&process=global", route + "&language=invalid"]:
                self.assertEqual((await send(bad)).status_code, 400)
            for bad in [{"text": ""}, {"text": "hey", "script": "run"}, ["text"], {"text": 99}]:
                self.assertEqual((await send(json=bad)).status_code, 400)
            self.assertEqual((await send(json={"text": "x" * 270000})).status_code, 413)
            result = await send()
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(result.json()["text"], payload["text"])
            self.assertEqual(result.json()["processed"], "Jaro\nhello")
            self.assertEqual(result.headers["cache-control"], "no-store")
            settings["dictation.outputProfiles"] = "default | script"
            self.assertEqual((await send()).status_code, 409)
            self.assertFalse(state.sdk_processing)

    async def asyncTearDown(self):
        jobs = tuple(self.app.state.jobs)
        for task in jobs:
            task.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)

    async def open(self, sample_format="s16le"):
        response = await self.client.post("streams", headers=self.auth,
                                          params={"sampleFormat": sample_format, "sampleRate": 16000, "language": "en"})
        self.assertEqual(response.status_code, 201, response.text)
        result = response.json()
        return "streams/" + result["id"] + "/", {**self.auth, "X-Jard-Stream-Token": result["ownerToken"]}

    async def push(self, path, headers, pcm):
        return await self.client.post(path + "audio", content=pcm, headers={**headers,
                                      "Content-Type": "application/octet-stream"})

    async def test_stream_yields_to_dictation_then_emits_partial_segment_and_exact_final_tail(self):
        self.assertEqual((await self.client.post("streams")).status_code, 401)
        self.assertEqual((await self.client.post("streams", headers={**self.auth, "Origin": "https://example.com"})).status_code, 403)
        self.assertEqual((await self.client.post("streams", headers=self.auth, params={"sampleRate": 8000})).status_code, 400)
        self.app.state.portable_dictation.busy = True
        voice = struct.pack("<hh", -1600, 1600)
        with patch("server.decode_pcm", side_effect=[{"text": "First"}, {"text": "First phrase."}, {"text": "Tail."}]) as decode:
            path, owner = await self.open()
            self.assertEqual((await self.client.post("streams", headers=self.auth)).status_code, 409)
            self.assertEqual((await self.client.get(path + "events", headers=self.auth)).status_code, 404)
            self.assertEqual((await self.push(path, owner, voice * 22400)).status_code, 200)
            await asyncio.sleep(.12)
            decode.assert_not_awaited()
            self.app.state.portable_dictation.busy = False
            ready = (await self.client.get(path + "events", headers=owner)).json()
            self.assertEqual(ready["events"][0]["type"], "ready")
            if ready["cursor"] > 1:
                partial = ready["events"][1]
            else:
                partial, = (await self.client.get(path + "events?after=1", headers=owner)).json()["events"]
            self.assertEqual(partial, {"type": "partial", "segment": 0, "stable": "", "tentative": "First"})

            # A real pause commits the first window while recording continues.
            self.assertEqual((await self.push(path, owner, bytes(2 * 14400))).status_code, 200)
            segment, = (await self.client.get(path + "events?after=2", headers=owner)).json()["events"]
            self.assertEqual(segment["type"], "segment")
            self.assertEqual(segment["text"], "First phrase.")
            self.assertGreater(segment["endMs"], 2500)
            self.assertEqual((await self.push(path, owner, voice * 3051)).status_code, 200)
            result = (await self.client.post(path + "finish", headers=owner)).json()
            self.assertEqual(result["transcript"], "First phrase. Tail.")
            self.assertEqual(result["durationMs"], round((44800 + 14400 + 6102) / 16))
            self.assertEqual(result["segments"][-1]["startMs"], segment["endMs"])
            self.assertEqual(result["segments"][-1]["endMs"], result["durationMs"])
            self.assertEqual(result, (await self.client.post(path + "finish", headers=owner)).json())
            end = (await self.client.get(path + "events?after=3", headers=owner)).json()
            self.assertTrue(end["done"])
            self.assertEqual(end["events"][-1], {"type": "final", **result})
            self.assertEqual(decode.await_args.args[2], ("en",))
            self.assertEqual(decode.await_args.kwargs["vocabulary"], ("test phrase",))

    async def test_bad_audio_is_rejected_and_idle_or_cancelled_stream_releases_its_slot(self):
        with patch("sdk_audio_stream.LEASE_SECONDS", .2):
            path, owner = await self.open("f32le")
            self.assertEqual((await self.push(path, owner, b"abc")).status_code, 400)
            self.assertEqual((await self.push(path, owner, struct.pack("<f", float("nan")))).status_code, 400)
            self.assertEqual((await self.push(path, owner, bytes(MAX_PACKET_BYTES + 4))).status_code, 413)
            response = await self.client.get(path + "events?after=1", headers=owner)
            self.assertTrue(response.json()["done"])
            self.assertEqual(response.json()["events"][-1]["code"], "lease-expired")
            self.assertFalse(self.app.state.sdk_audio_stream.audio)
        next_path, next_owner = await self.open("f32le")
        self.assertEqual((await self.push(next_path, next_owner, struct.pack("<f", 2.0))).status_code, 200)
        self.assertEqual(self.app.state.sdk_audio_stream.audio, struct.pack("<f", 1.0))
        cancel = await self.client.post(next_path + "cancel", headers=next_owner)
        self.assertEqual(cancel.status_code, 200)
        self.assertFalse(self.app.state.sdk_audio_stream.audio)
        self.assertEqual((await self.client.post(next_path + "finish", headers=next_owner)).json()["detail"]["code"],
                         "stream-cancelled")

    async def test_stream_keeps_pending_audio_after_dictation_and_rejects_overflow_before_accepting_it(self):
        state = self.app.state
        state.portable_dictation.busy = True
        voice = struct.pack("<hh", -1600, 1600)
        with patch("sdk_audio_stream.BACKLOG_SECONDS", 20), patch("server.decode_pcm", return_value={"text": "Speech."}) as decode:
            path, owner = await self.open()
            for seconds in (7, 7, 5):
                self.assertEqual((await self.push(path, owner, voice * (8000 * seconds))).status_code, 200)
            too_much = await self.push(path, owner, voice * 24000)
            self.assertEqual(too_much.status_code, 429)
            self.assertEqual(too_much.json()["detail"]["code"], "stream-backlog-full")
            decode.assert_not_awaited()
            state.portable_dictation.busy = False
            done = (await self.client.post(path + "finish", headers=owner)).json()
            self.assertEqual(done["durationMs"], 19000)
            blocks = [call.args[1] for call in decode.await_args_list]
            self.assertEqual(sum(map(len, blocks)), 19000 * 16 * 4)
            self.assertLessEqual(max(map(len, blocks)), 8000 * 16 * 4)

    async def test_abandoned_finish_expires_and_releases_queued_audio(self):
        state = self.app.state
        state.portable_dictation.busy = True
        with patch("sdk_audio_stream.LEASE_SECONDS", .3):
            path, owner = await self.open()
            self.assertEqual((await self.push(path, owner, struct.pack("<h", 1600) * 100)).status_code, 200)
            stream = state.sdk_audio_stream
            finish = asyncio.create_task(self.client.post(path + "finish", headers=owner))
            try:
                async with asyncio.timeout(2):
                    while not stream.finishing:
                        await asyncio.sleep(0)
                self.assertEqual((await self.push(path, owner, b"\0\0")).status_code, 409)
                self.assertEqual((await self.client.post(path + "heartbeat", headers=owner)).status_code, 200)
            finally:
                finish.cancel()
                await asyncio.gather(finish, return_exceptions=True)

            response = await self.client.get(path + "events?after=1", headers=owner)
            self.assertTrue(response.json()["done"])
            self.assertEqual(response.json()["events"][-1]["code"], "lease-expired")
            self.assertFalse(stream.audio)
            await asyncio.wait_for(asyncio.gather(*state.jobs), 2)
            # A finished task can still have its registry cleanup waiting on the loop.
            async with asyncio.timeout(2):
                while state.jobs:
                    await asyncio.sleep(0)
            await self.open()

    async def test_cancel_returns_to_finishing_client_and_fences_late_inference(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def decode(*args, **options):
            entered.set()
            await release.wait()
            return {"text": "Late text"}

        with patch("server.decode_pcm", side_effect=decode):
            path, owner = await self.open()
            self.assertEqual((await self.push(path, owner, struct.pack("<h", 1600) * 100)).status_code, 200)
            finish = asyncio.create_task(self.client.post(path + "finish", headers=owner))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                self.assertEqual((await self.client.post(path + "cancel", headers=owner)).status_code, 200)
                result = await asyncio.wait_for(finish, 2)
                self.assertEqual(result.json()["detail"]["code"], "stream-cancelled")
                self.assertEqual((await self.client.post("streams", headers=self.auth)).status_code, 409)
            finally:
                release.set()
                await asyncio.gather(finish, *self.app.state.jobs, return_exceptions=True)
            events = (await self.client.get(path + "events?after=1", headers=owner)).json()
            self.assertEqual(events["events"], [{"type": "cancelled"}])
            await self.open()


class SDKDiscoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name).resolve()

    @unittest.skipIf(sys.platform == "win32", "POSIX discovery file")
    def test_generated_identity_is_private_and_cleanup_checks_ownership(self):
        first = publish_sdk(self.root, 8765)
        last = publish_sdk(self.root, 8765)
        self.assertNotEqual(first["token"], last["token"])
        path = self.root / SDK_DISCOVERY
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(list(self.root.iterdir()), [path])
        self.assertEqual(read_sdk_record(self.root, 8765), last)
        with self.assertRaises(RuntimeError):
            read_sdk_record(self.root, 9000)
        path.chmod(0o644)
        with self.assertRaises(RuntimeError):
            read_sdk_record(self.root, 8765)
        path.chmod(0o600)
        remove_sdk(self.root, first)
        self.assertTrue(path.exists())
        remove_sdk(self.root, last)
        self.assertFalse(path.exists())

    @unittest.skipUnless(sys.platform == "win32", "Windows discovery registry")
    def test_windows_discovery_is_library_scoped_and_cleanup_checks_ownership(self):
        first = publish_sdk(self.root, 8765)
        last = publish_sdk(self.root, 9000)
        self.addCleanup(remove_sdk, self.root, last)
        self.assertEqual(read_sdk_record(self.root), last)
        self.assertFalse((self.root / SDK_DISCOVERY).exists())
        another = self.root / "another"
        another.mkdir()
        with self.assertRaises(RuntimeError):
            read_sdk_record(another)
        remove_sdk(self.root, first)
        self.assertEqual(read_sdk_record(self.root), last)
        remove_sdk(self.root, last)
        with self.assertRaises(RuntimeError):
            read_sdk_record(self.root)

    async def test_portable_workspace_accepts_sdk_auth_without_granting_workspace_access(self):
        portable = FastAPI()
        portable.include_router(sdk_router)
        origin = "http://127.0.0.1:8765"
        record = sdk_identity(self.root, 8765)
        configure_workspace(portable, record, origin)
        portable.state.status = "ready"
        portable.state.draining = False
        record_in_discovery = publish_sdk(self.root, 8765, token=record["token"])
        self.addCleanup(remove_sdk, self.root, record_in_discovery)
        self.assertEqual(read_sdk_record(self.root), {key: record[key] for key in record_in_discovery})
        self.assertNotIn("workspaceDesktopKey", record_in_discovery)
        self.assertNotIn("workspaceKey", record_in_discovery)

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=portable), base_url=origin) as client:
            health = "/api/sdk/v1/health"
            challenge = "a" * 32
            proof = await client.get("/api/sdk/v1/identify", params={"challenge": challenge})
            self.assertEqual(proof.json(), {"proof": sdk_proof(record_in_discovery, challenge)})
            sdk_headers = {"Authorization": "Bearer " + record["token"]}
            self.assertEqual((await client.get(health, headers=sdk_headers)).json()["status"], "ready")
            self.assertIs((await client.get(health, headers=sdk_headers)).json()["desktop"], True)
            self.assertEqual((await client.get(health, headers={**sdk_headers, "Origin": origin})).status_code, 403)
            self.assertEqual((await client.get("/", headers=sdk_headers)).status_code, 403)
            wrong = {"Origin": origin, "X-Jaro-Workspace-Key": record["token"]}
            self.assertEqual((await client.post(BOOTSTRAP, headers=wrong)).status_code, 403)
            credentials = {"Origin": origin, "X-Jaro-Workspace-Key": record["workspaceDesktopKey"]}
            self.assertEqual((await client.post(BOOTSTRAP, headers=credentials)).status_code, 204)
            self.assertEqual((await client.get(health)).status_code, 401)
            self.assertEqual((await client.get(health, headers={"Authorization": "Bearer " + record["workspaceDesktopKey"]})).status_code, 401)

    async def test_cli_does_not_send_credentials_after_proof_socket_closes(self):
        requests = []

        async def identify(reader, writer):
            try:
                headers = await reader.readuntil(b"\r\n\r\n")
                requests.append(headers)
                _, target, _ = headers.splitlines()[0].decode().split(" ")
                challenge = parse_qs(urlsplit(target).query).get("challenge", [""])[0]
                body = json.dumps({"proof": sdk_proof(record, challenge)}).encode()
                writer.write(f"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body)
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        async with await asyncio.start_server(identify, "127.0.0.1", 0) as listener:
            record = sdk_identity(self.root, listener.sockets[0].getsockname()[1])
            with self.assertRaisesRegex(RuntimeError, "Could not verify the local Jaro transcription service"):
                await asyncio.to_thread(sdk_transcription, record, b"private audio", ["en"])
            with self.assertRaisesRegex(RuntimeError, "Could not verify the local Jaro transcription service"):
                await asyncio.to_thread(sdk_service_status, record)
        self.assertEqual(len(requests), 2)
        for request in requests:
            self.assertTrue(request.startswith(b"GET /api/sdk/v1/identify?"))
            self.assertNotIn(b"authorization:", request.lower())

    async def test_portable_microphone_keeps_owner_scope_and_recovers_committed_audio(self):
        recorders, transcribed = [], []

        class Recorder:
            def __init__(self, key, path, mode, *, seconds, microphone):
                recorders.append(self)
                self.path, self.microphone = path, microphone
                self.blocks = deque([(0, b"\x00\x40" * 320)])
                self.frames = 320
                self.finished = asyncio.Event()
                self.interrupted = False

            async def start(self):
                self.path.write_bytes(self.blocks[0][1])
                self.worker = asyncio.create_task(self.finished.wait())

            async def stop(self):
                self.finished.set()
                await self.worker

            def recent(self, offset):
                return offset, self.blocks[0][1][offset * 2:]

        async def transcribe(path, languages):
            transcribed.append((path.read_bytes(), languages))
            return "A raw test transcript."

        capture = PortableSDKCapture(self.root, Recorder, transcribe)
        self.addAsyncCleanup(capture.close)
        portable = FastAPI()
        portable.include_router(sdk_router)
        sdk = sdk_identity(self.root, 8765)
        portable.state = State({"sdk": sdk, "status": "ready", "draining": False, "portable_workspace": True,
                                "portable_sdk_capture": capture, "portable_recording_lock": asyncio.Lock(),
                                "portable_dictation": SimpleNamespace(busy=False, microphone="fixture-input"),
                                "portable_recording": None, "portable_screencast": None, "model_setup": None})
        base = "/api/sdk/v1"
        auth = {"Authorization": "Bearer " + sdk["token"]}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=portable), base_url="http://127.0.0.1:8765",
                                     headers=auth) as client:
            self.assertTrue((await client.get(base + "/capabilities")).json()["serviceCapture"])
            portable.state.portable_recording = object()
            self.assertEqual((await client.post(base + "/dictations")).json()["detail"]["code"], "dictation-busy")
            portable.state.portable_recording = None
            start = (await client.post(base + "/dictations?language=en")).json()
            self.assertTrue(portable_work_in_progress(portable.state))
            self.assertEqual(recorders[0].microphone, "fixture-input")
            self.assertEqual(start["sampleRate"], 16_000)
            path = base + "/dictations/" + start["id"]
            owner = {"X-Jard-Dictation-Token": start["ownerToken"]}
            self.assertEqual((await client.get(path + "/audio", headers={"X-Jard-Dictation-Token": "f" * 64})).status_code, 404)
            audio = (await client.get(path + "/audio", headers=owner)).json()
            self.assertEqual(len(base64.b64decode(audio["samples"])), 320 * 4)
            self.assertEqual((await client.get(path + "/levels", headers=owner)).json()["cursor"], 320)
            self.assertEqual((await client.post(base + "/dictations")).status_code, 409)
            recorders[0].interrupted = True
            recorders[0].finished.set()
            async with asyncio.timeout(2):
                while capture.active:
                    await asyncio.sleep(.01)
            self.assertEqual((await client.get(path + "/audio", headers=owner)).json(), {"done": True})
            self.assertEqual((await client.post(path + "/finish", headers=owner)).json(), {"phase": "finishing"})
            if take := capture.ending.get(start["id"]):
                await take.terminal
            result = (await client.post(path + "/finish", headers=owner)).json()
            self.assertEqual(result, {"phase": "finished", "transcript": "A raw test transcript.", "durationMs": 20})
            self.assertEqual(transcribed, [(recorders[0].blocks[0][1], ("en",))])

            with patch("portable_sdk_capture.LEASE_SECONDS", .05):
                expiring = (await client.post(base + "/dictations")).json()
                async with asyncio.timeout(2):
                    while capture.busy:
                        await asyncio.sleep(.01)
            path = base + "/dictations/" + expiring["id"] + "/finish"
            self.assertEqual((await client.post(path, headers={"X-Jard-Dictation-Token": expiring["ownerToken"]})).json(),
                             {"phase": "cancelled"})
            self.assertEqual(len(transcribed), 1)
            self.assertFalse(portable_work_in_progress(portable.state))
            self.assertEqual(list(self.root.iterdir()), [])

    async def test_sdk_authentication_and_busy_rejection_before_reading_audio(self):
        record = publish_sdk(self.root, 8765)
        original = app.state
        app.state = State({"sdk": record, "status": "ready", "draining": False, "sdk_pending": SDK_MAX_REQUESTS,
                           "native_token": "a separate staging token"})
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
                base = "/api/sdk/v1"
                challenge = "a" * 32
                proof = await client.get(base + "/identify", params={"challenge": challenge})
                self.assertEqual(proof.json(), {"proof": sdk_proof(record, challenge)})
                self.assertEqual((await client.get(base + "/models")).status_code, 401)
                self.assertEqual((await client.get(base + "/models", headers={
                    "Authorization": "Bearer " + app.state.native_token})).status_code, 401)
                headers = {"Authorization": "Bearer " + record["token"], "Content-Type": "application/octet-stream"}
                self.assertEqual((await client.get(base + "/health", headers={**headers, "Origin": "https://example.com"})).status_code, 403)
                self.assertEqual((await client.get(base + "/health", headers=headers)).json()["status"], "ready")
                self.assertEqual((await client.get(base + "/models", headers=headers)).json()["models"][0]["id"], "Reson8/Rumble-2-Flash")
                self.assertEqual((await client.post("/api/native/staging", headers={
                    "X-Jard-Token": record["token"]})).status_code, 403)

                async def body():
                    self.fail("Busy requests must be rejected before reading the upload")
                    yield b""

                response = await client.post(base + "/transcriptions", content=body(), headers=headers)
                self.assertEqual(response.status_code, 429)
                self.assertEqual(response.json()["detail"]["code"], "queue-full")
        finally:
            app.state = original

    async def test_restart_waits_for_an_admitted_sdk_upload(self):
        state = SimpleNamespace(jobs=set(), native_token="fixture", draining=False, submitting=set(), status="ready",
                                sdk_pending=1, insights=SimpleNamespace(active_job=False, chat_count=0,
                                                                        model=SimpleNamespace(audio_users=0)),
                                leases=SimpleNamespace(streams=set(), deadlines={}), request_shutdown=Mock())
        request = SimpleNamespace(app=SimpleNamespace(state=state), headers={"x-jard-token": "fixture"})
        with self.assertRaises(HTTPException) as busy:
            await quiesce_update(request, uuid4())
        self.assertEqual(busy.exception.status_code, 409)
        self.assertFalse(state.draining)

    async def test_disconnected_sdk_request_releases_admission_and_upload(self):
        record = publish_sdk(self.root, 8765)
        original = app.state
        app.state = State({"sdk": record, "status": "ready", "draining": False, "sdk_pending": 0,
                           "library": SimpleNamespace(root=self.root)})
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
                with patch("server.dictate_audio", side_effect=ClientDisconnect):
                    response = await client.post("/api/sdk/v1/transcriptions", content=b"temporary fixture", headers={
                        "Authorization": "Bearer " + record["token"], "Content-Type": "application/octet-stream",
                    })
                self.assertEqual(response.status_code, 499)
                self.assertEqual(app.state.sdk_pending, 0)
                self.assertFalse(list(self.root.glob(".upload-*")))
        finally:
            app.state = original
