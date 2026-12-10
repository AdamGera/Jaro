"""Client for Jaro's lightweight Rust + transcribe.cpp speech daemon (`jaro-speech`).

The packaged Mac engine can start a managed loopback helper. Source runs can
point to a developer-managed service with `JARD_SPEECH_URL`.
"""
from __future__ import annotations

import asyncio
from collections import deque
from contextlib import suppress
import hashlib
import json
import os
import shutil
import struct
from secrets import token_hex
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, Literal

import httpx

from engine_paths import WORKSPACE_ROOT, temporary_directory
from rumble_model import LANGUAGES, MODEL_ID, SAMPLE_RATE, language_prompt


DEFAULT_SPEECH_HOST = "127.0.0.1"
DEFAULT_SPEECH_PORT = 8766
RUMBLE_GGUF_NAME = "Rumble-2-Flash-Q8_0.gguf"
RUMBLE_GGUF_BYTES = 557329984
RUMBLE_GGUF_SHA256 = "bef26807d155ddb50a92aac5c985d51e7cd9206e311b51d640482d1d3e5431af"
RUMBLE_GGUF_URL = ("https://huggingface.co/nicolamanzini/Rumble-2-Flash-transcribe-cpp-GGUF/"
                  "resolve/16579a78af16f526b0a949f8616d6038901686b0/" + RUMBLE_GGUF_NAME)
RUMBLE_SELECTION = "rumble"
COHERE_LANGUAGES = frozenset(("ar", "de", "el", "en", "es", "fr", "it", "ja", "ko", "nl", "pl", "pt", "vi", "zh"))
# The quantized models and revisions tested by Hex with transcribe.cpp 0.6.0.
COHERE_MODELS = {
    "cohere-nano": ("cohere-transcribe-2.0-nano", "e964315c3683c5c767418452ccce0819f455ac11", 527797280,
                    "2afb16bce03e75f2c25aefc3dbc0eaba8734a98a6ddb3bba50147d6b6fcbcd89"),
    "cohere": ("cohere-transcribe-2.0", "c5ee570b152bafdede71a08da15a10526d889209", 2352361856,
               "5541edf296d1c2eac72aa299d653ad750dc1161c8986e1a3df560c3f1507d9ca"),
}
SpeechModel = Literal["rumble", "cohere-nano", "cohere"]
SPEECH_MODEL_IDS = {RUMBLE_SELECTION: MODEL_ID, **{key: f"CohereLabs/{model[0]}" for key, model in COHERE_MODELS.items()}}


def cohere_filename(model: str) -> str:
    return f"{COHERE_MODELS[model][0]}-Q8_0.gguf"


def cohere_binary():
    bundled = Path(__file__).resolve().parents[2] / "Helpers/jaro-speech"
    return bundled if bundled.is_file() else discover_speech_binary(WORKSPACE_ROOT)


def installed_cohere_models(root):
    installed = []
    for model, (_, _, size, _) in COHERE_MODELS.items():
        with suppress(OSError):
            if (root / "speech-models" / cohere_filename(model)).stat().st_size == size:
                installed.append(model)
    return installed


def saved_speech_model(library):
    if library.read_only and not library.path.is_file():
        return RUMBLE_SELECTION
    with library.connection() as db:
        # Older libraries may not have been opened by a desktop with model selection yet.
        table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='speech_model_preference'").fetchone()
        saved = db.execute("SELECT model FROM speech_model_preference WHERE id=1").fetchone() if table else None
    return saved[0] if saved and saved[0] in COHERE_MODELS else RUMBLE_SELECTION


def initialize_cohere_speech(state, root):
    state.speech_model_root = root
    state.cohere_speech_locks = {selection: asyncio.Lock() for selection in COHERE_MODELS}
    state.cohere_speech = {}
    state.speech_model_error = None


async def close_cohere_speech(state):
    for speech, process in state.cohere_speech.values():
        try:
            await speech.close()
        finally:
            await stop_speech_process(process)


def configured_speech_url() -> str | None:
    url = os.environ.get("JARD_SPEECH_URL", "").strip().rstrip("/")
    return url or None


def configured_speech_token() -> str | None:
    token = os.environ.get("JARD_SPEECH_TOKEN", "").strip()
    return token or None


def discover_speech_binary(workspace_root: Path) -> Path | None:
    override = os.environ.get("JARD_SPEECH_BIN", "").strip()
    if override:
        candidate = Path(override)
        return candidate if candidate.is_file() else None
    candidates = (
        workspace_root / "desktop/speech-engine/target/release/jaro-speech",
        workspace_root / "desktop/speech-engine/target/debug/jaro-speech",
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


class RustSpeechStream:
    """Handle for an active real-time dictation stream on `jaro-speech`."""

    def __init__(
        self,
        client: RustSpeechClient,
        stream_id: int,
        owner_token: str,
        *,
        native_streaming: bool,
        partials: bool,
    ):
        self._client = client
        self.stream_id = stream_id
        self.owner_token = owner_token
        self.native_streaming = native_streaming
        self.partials = partials
        self._closed = False

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = self._client._headers({"X-Jaro-Stream-Token": self.owner_token})
        if extra:
            headers.update(extra)
        return headers

    async def feed(self, pcm_bytes: bytes) -> None:
        if not pcm_bytes or self._closed:
            return
        response = await self._client.http.post(
            f"{self._client.base_url}/v1/streams/{self.stream_id}/audio",
            content=pcm_bytes,
            headers=self._headers({"Content-Type": "application/octet-stream"}),
            timeout=10.0,
        )
        response.raise_for_status()

    async def events(self) -> AsyncIterator[dict[str, Any]]:
        url = f"{self._client.base_url}/v1/streams/{self.stream_id}/events"
        async with self._client.http.stream(
            "GET",
            url,
            headers=self._headers({"Accept": "text/event-stream"}),
            timeout=None,
        ) as response:
            response.raise_for_status()
            async for line in response.aiter_lines():
                if not line.startswith("data:"):
                    continue
                raw = line[5:].strip()
                if not raw:
                    continue
                try:
                    event = json.loads(raw)
                except ValueError:
                    continue
                yield event
                if event.get("type") in ("final", "error", "cancelled"):
                    return

    async def finish(self) -> dict[str, Any]:
        self._closed = True
        response = await self._client.http.post(
            f"{self._client.base_url}/v1/streams/{self.stream_id}/finish",
            headers=self._headers(),
            timeout=120.0,
        )
        response.raise_for_status()
        return response.json()

    async def cancel(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            await self._client.http.post(
                f"{self._client.base_url}/v1/streams/{self.stream_id}/cancel",
                headers=self._headers(),
                timeout=5.0,
            )
        except httpx.HTTPError:
            pass


class RustSpeechClient:
    """Async HTTP + SSE client for `jaro-speech`."""

    def __init__(
        self,
        base_url: str,
        token: str | None = None,
        http: httpx.AsyncClient | None = None,
        trust_env: bool = True,
    ):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self._owns_http = http is None
        self.http = http or httpx.AsyncClient(timeout=30.0, trust_env=trust_env)

    @classmethod
    def from_env(cls, http: httpx.AsyncClient | None = None) -> RustSpeechClient | None:
        url = configured_speech_url()
        if not url:
            return None
        return cls(url, configured_speech_token(), http=http)

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers: dict[str, str] = {}
        if self.token:
            headers["X-Jard-Token"] = self.token
        if extra:
            headers.update(extra)
        return headers

    async def close(self) -> None:
        if self._owns_http:
            await self.http.aclose()

    async def capabilities(self) -> dict[str, Any]:
        response = await self.http.get(
            f"{self.base_url}/capabilities",
            headers=self._headers(),
            timeout=3.0,
        )
        response.raise_for_status()
        return response.json()

    async def prewarm(self) -> bool:
        try:
            response = await self.http.post(
                f"{self.base_url}/v1/prewarm",
                headers=self._headers(),
                timeout=2.0,
            )
            return response.status_code in (200, 202)
        except httpx.HTTPError:
            return False

    async def transcribe_pcm(
        self,
        pcm: bytes,
        *,
        sample_rate: int = 16_000,
        sample_format: str = "f32le",
        languages: tuple[str, ...] = (),
        vocabulary: tuple[str, ...] = (),
        screen_speech: bool = True,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "sampleRate": sample_rate,
            "format": sample_format,
            "screenSpeech": "true" if screen_speech else "false",
        }
        if languages:
            params["languages"] = ",".join(languages)
            if prompt := language_prompt(languages):
                params["prompt"] = prompt
        if vocabulary:
            params["vocabulary"] = ",".join(vocabulary)
        response = await self.http.post(
            f"{self.base_url}/v1/transcribe",
            params=params,
            content=pcm,
            headers=self._headers({"Content-Type": "application/octet-stream"}),
            timeout=120.0,
        )
        response.raise_for_status()
        return response.json()

    async def transcribe_pcm_aligned(
        self,
        pcm: bytes,
        *,
        sample_rate: int = 16_000,
        sample_format: str = "f32le",
        languages: tuple[str, ...] = (),
        vocabulary: tuple[str, ...] = (),
        screen_speech: bool = True,
        include_ln_post: bool = True,
    ) -> dict[str, Any]:
        import numpy as np

        params: dict[str, Any] = {
            "sampleRate": sample_rate,
            "format": sample_format,
            "screenSpeech": "true" if screen_speech else "false",
            "includeLnPost": "true" if include_ln_post else "false",
        }
        if languages:
            params["languages"] = ",".join(languages)
            if prompt := language_prompt(languages):
                params["prompt"] = prompt
        if vocabulary:
            params["vocabulary"] = ",".join(vocabulary)
        response = await self.http.post(
            f"{self.base_url}/v1/transcribe",
            params=params,
            content=pcm,
            headers=self._headers({"Content-Type": "application/octet-stream"}),
            timeout=120.0,
        )
        response.raise_for_status()
        if not include_ln_post:
            data = response.json()
            ln_post = None
        else:
            raw = response.content
            if len(raw) < 4:
                raise ValueError("Truncated aligned speech response.")
            meta_len = struct.unpack_from("<I", raw, 0)[0]
            meta_end = 4 + meta_len
            if meta_end > len(raw):
                raise ValueError("Malformed aligned speech metadata header.")
            data = json.loads(raw[4:meta_end].decode("utf-8"))
            frames = int(data.get("lnPostFrames") or 0)
            dim = int(data.get("lnPostDim") or 0)
            expected_bytes = frames * dim * 4
            if frames > 0 and dim > 0 and len(raw) - meta_end >= expected_bytes:
                ln_post = np.frombuffer(
                    raw, dtype="<f4", count=frames * dim, offset=meta_end,
                ).reshape(frames, dim).copy()
            else:
                ln_post = None
        raw_lang = (data.get("language") or "").strip()
        language = LANGUAGES.get(raw_lang, raw_lang) if raw_lang else None
        return {
            "text": str(data.get("text") or "").strip(),
            "language": language,
            "inferenceMs": int(data.get("inferenceMs") or 0),
            "durationMs": int(data.get("durationMs") or 0),
            "source": str(data.get("source") or "offline"),
            "ln_post": ln_post,
            "words": data.get("words") or [],
        }

    async def open_stream(
        self,
        *,
        sample_rate: int = 48_000,
        sample_format: str = "s16le",
        languages: tuple[str, ...] = (),
        vocabulary: tuple[str, ...] = (),
        partials: bool = True,
        screen_speech: bool = True,
    ) -> RustSpeechStream:
        payload: dict[str, Any] = {
            "sampleRate": sample_rate,
            "sampleFormat": sample_format,
            "vocabulary": list(vocabulary),
            "partials": partials,
            "screenSpeech": screen_speech,
        }
        if languages:
            payload["languages"] = list(languages)
            if prompt := language_prompt(languages):
                payload["prompt"] = prompt
        response = await self.http.post(
            f"{self.base_url}/v1/streams",
            json=payload,
            headers=self._headers(),
            timeout=5.0,
        )
        response.raise_for_status()
        data = response.json()
        return RustSpeechStream(
            self,
            int(data["id"]),
            str(data["ownerToken"]),
            native_streaming=bool(data.get("nativeStreaming", False)),
            partials=bool(data.get("partials", partials)),
        )


class RustSpeakerSession:
    """Zero-PyTorch drop-in replacement for `diarization.SpeakerSession` backed by `jaro-speech`."""

    FRAME_DURATION = 160 / SAMPLE_RATE  # 0.01 s per Nemotron-3 output frame

    def __init__(self, diarizer: RustDiarizer, session_id: int, *, live: bool = False):
        self._diarizer = diarizer
        self._session_id = session_id
        self._live = bool(live)
        self._closed = False
        self.frame_duration = self.FRAME_DURATION
        self.received = 0
        self.blocks: deque[tuple[int, Any]] = deque()
        self.offset = -1
        self.previous_speaker = None
        self.last_speaker = None

    def push(self, pcm: bytes, offset=None, *, final: bool = False) -> None:
        import numpy as np

        if self._closed:
            raise RuntimeError("Rust diarizer session is closed.")
        n_samples = len(pcm) // 4
        if offset is not None:
            offset_int = int(offset)
            if offset_int > self.received:
                # Live was off during the gap. Keep the voice cache and start a new
                # acoustic window at the current recording time.
                self.blocks.clear()
                self.received = offset_int
            skip = max(0, self.received - offset_int)
            self.received += max(0, n_samples - skip)
        else:
            offset_int = None
            self.received += n_samples

        try:
            raw = self._diarizer._push_raw(self._session_id, pcm, offset=offset_int, final=bool(final))
        except httpx.HTTPStatusError as error:
            if error.response is None or error.response.status_code != 404:
                raise
            # Session was reaped after a very long silence; transparently recreate it.
            self._session_id = self._diarizer._create_session_id(live=self._live)
            raw = self._diarizer._push_raw(self._session_id, pcm, offset=offset_int, final=bool(final))
        if len(raw) < 4:
            raise ValueError("Truncated diarizer response from jaro-speech.")
        n_blocks = struct.unpack_from("<I", raw, 0)[0]
        header_end = 4 + n_blocks * 12
        if header_end > len(raw):
            raise ValueError("Malformed diarizer block header from jaro-speech.")
        block_meta = [
            struct.unpack_from("<qi", raw, 4 + i * 12)
            for i in range(n_blocks)
        ]
        total_frames = sum(length for _, length in block_meta)
        expected_end = header_end + total_frames * 8 * 4
        if expected_end > len(raw):
            raise ValueError("Truncated diarizer probabilities from jaro-speech.")
        if total_frames > 0:
            probs = np.frombuffer(
                raw, dtype="<f4", count=total_frames * 8, offset=header_end,
            ).reshape(total_frames, 8).copy()
            cursor = 0
            for start_frame, length in block_meta:
                if length > 0:
                    self.blocks.append((int(start_frame), probs[cursor:cursor + length]))
                    cursor += length

        cutoff = (self.received / SAMPLE_RATE - 100) / self.frame_duration
        while self.blocks and self.blocks[0][0] + len(self.blocks[0][1]) <= cutoff:
            self.blocks.popleft()

    def covers(self, end_sample: int) -> bool:
        if not self.blocks:
            return False
        start, activity = self.blocks[-1]
        return round((start + len(activity)) * self.frame_duration * SAMPLE_RATE) >= end_sample

    def intervals(self, offset: int, duration: float):
        """Threshold each speaker independently so simultaneous voices survive."""
        import numpy as np

        start = offset / SAMPLE_RATE
        end = start + duration
        turns = []
        for frame, activity in self.blocks:
            left = max(0, int(np.floor(start / self.frame_duration)) - frame)
            right = min(len(activity), int(np.ceil(end / self.frame_duration)) - frame)
            if right <= left:
                continue
            mask = activity[left:right] > 0.5
            edges = np.diff(np.pad(mask, ((1, 1), (0, 0))), axis=0)
            for channel in range(mask.shape[1]):
                for onset, stop in np.flatnonzero(edges[:, channel]).reshape(-1, 2):
                    first = max(start, (frame + left + int(onset)) * self.frame_duration)
                    last = min(end, (frame + left + int(stop)) * self.frame_duration)
                    if last > first:
                        turns.append({"speaker": channel + 1, "start": round(first, 4), "end": round(last, 4)})
        return turns

    def _speaker(self, start: float, end: float, previous=None):
        import numpy as np

        first = max(0, round(start / self.frame_duration))
        last = max(first + 1, round(end / self.frame_duration))
        scores = np.zeros(8, dtype=np.float32)
        for block_start, activity in self.blocks:
            left = max(0, first - block_start)
            right = min(len(activity), last - block_start)
            if right > left:
                frames = activity[left:right]
                scores += np.where(frames > 0.5, frames, 0).sum(axis=0)
        if not scores.any():
            return None
        best = int(scores.argmax())
        if previous and scores[previous - 1] >= scores[best] * 0.9:
            return previous
        return best + 1

    def label(self, text: str, words, offset: int, duration: float, *, include_word_times: bool = False):
        from speaker_alignment import word_records

        if not text:
            return [], []
        if offset > self.offset:
            self.previous_speaker = self.last_speaker
            self.offset = offset

        start = offset / SAMPLE_RATE
        records = word_records(text, words, start, duration)
        previous = self.previous_speaker
        timed_speakers = []
        for word in records:
            speaker = self._speaker(word["start"], word["end"], previous) if word["start"] is not None else None
            timed_speakers.append(speaker)
            previous = speaker or previous

        first_timed = next((item for item in timed_speakers if item), None)
        if first_timed:
            speaker = self.previous_speaker or first_timed
        else:
            # With no word anchors, the audio can still identify the voice in this block.
            speaker = self._speaker(start, start + duration, self.previous_speaker) or self.previous_speaker or 1
        pieces = []
        for word, timed_speaker in zip(records, timed_speakers, strict=True):
            next_speaker = timed_speaker or speaker
            word_start, word_end = word["start"], word["end"]
            if not pieces or next_speaker != speaker:
                pieces.append({
                    "speaker": next_speaker,
                    "start": word_start if word_start is not None else round(start, 3),
                    "end": None,
                    "text": "",
                })
            pieces[-1]["text"] += word["text"] + word["separator"]
            if word_end is not None:
                pieces[-1]["end"] = word_end
            word["speaker"] = next_speaker
            speaker = next_speaker
        self.last_speaker = speaker
        for piece in pieces:
            piece["text"] = piece["text"].strip()
        return pieces, records if include_word_times else []

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        with suppress(Exception):
            self._diarizer._delete_session(self._session_id)

    def __del__(self):
        self.close()


class RustDiarizer:
    """Zero-PyTorch drop-in replacement for `diarization.Diarizer` backed by `jaro-speech` Metal Nemotron-3."""

    def __init__(
        self,
        base_url: str,
        token: str | None,
        model_path: Path | str,
        *,
        http: httpx.Client | None = None,
        trust_env: bool = False,
    ):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.model_path = str(Path(model_path))
        self._owns_http = http is None
        self._http = http or httpx.Client(timeout=120.0, trust_env=trust_env)
        self._closed = False
        try:
            caps_resp = self._http.get(
                f"{self.base_url}/capabilities",
                headers=self._headers(),
                timeout=5.0,
            )
            caps_resp.raise_for_status()
            caps = caps_resp.json()
            if not caps.get("diarizerSupported"):
                raise RuntimeError("This jaro-speech daemon does not support native Nemotron-3 diarization.")
            load_resp = self._http.post(
                f"{self.base_url}/v1/diarize/load",
                json={"modelPath": self.model_path},
                headers=self._headers(),
                timeout=30.0,
            )
            load_resp.raise_for_status()
            data = load_resp.json()
            self.device = str(data.get("device") or "cpu")
        except BaseException:
            if self._owns_http:
                with suppress(Exception):
                    self._http.close()
            self._closed = True
            raise

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers: dict[str, str] = {}
        if self.token:
            headers["X-Jard-Token"] = self.token
        if extra:
            headers.update(extra)
        return headers

    def _create_session_id(self, *, live: bool = False) -> int:
        if self._closed:
            raise RuntimeError("Rust diarizer is closed.")
        resp = self._http.post(
            f"{self.base_url}/v1/diarize/sessions",
            json={"modelPath": self.model_path, "live": bool(live)},
            headers=self._headers(),
            timeout=30.0,
        )
        resp.raise_for_status()
        return int(resp.json()["id"])

    def session(self, live: bool = False) -> RustSpeakerSession:
        return RustSpeakerSession(self, self._create_session_id(live=live), live=live)

    def _push_raw(self, session_id: int, pcm: bytes, *, offset: int | None, final: bool) -> bytes:
        params: dict[str, Any] = {"final": "true" if final else "false"}
        if offset is not None:
            params["offset"] = int(offset)
        resp = self._http.post(
            f"{self.base_url}/v1/diarize/sessions/{session_id}/push",
            params=params,
            content=pcm,
            headers=self._headers({"Content-Type": "application/octet-stream"}),
            timeout=120.0,
        )
        resp.raise_for_status()
        return resp.content

    def _delete_session(self, session_id: int) -> None:
        if self._closed:
            return
        with suppress(Exception):
            self._http.delete(
                f"{self.base_url}/v1/diarize/sessions/{session_id}",
                headers=self._headers(),
                timeout=5.0,
            )

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            with suppress(Exception):
                self._http.post(
                    f"{self.base_url}/v1/diarize/unload",
                    headers=self._headers(),
                    timeout=5.0,
                )
        finally:
            if self._owns_http:
                with suppress(Exception):
                    self._http.close()

    def __del__(self):
        self.close()


async def stop_speech_process(process: asyncio.subprocess.Process) -> None:
    if process.returncode is not None:
        return
    process.stdin.close()
    try:
        await asyncio.wait_for(process.wait(), 2)
    except TimeoutError:
        with suppress(ProcessLookupError):
            process.kill()
        await process.wait()


async def download_rumble_gguf(directory: Path) -> Path:
    return await download_gguf(directory, RUMBLE_GGUF_NAME, RUMBLE_GGUF_BYTES, RUMBLE_GGUF_SHA256, RUMBLE_GGUF_URL)


async def download_cohere_gguf(directory: Path, model: str, *, allow_download: bool, source: Path | None = None) -> Path:
    variant, revision, size, sha256 = COHERE_MODELS[model]
    filename = cohere_filename(model)
    url = f"https://huggingface.co/handy-computer/{variant}-gguf/resolve/{revision}/{filename}"
    if not allow_download:
        return await download_gguf(directory, filename, size, sha256, url, allow_download=False)
    from filelock import AsyncFileLock

    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    async with AsyncFileLock(str(directory / f"{filename}.lock")):
        if source is not None:
            url = (source / filename).resolve(strict=True).as_uri()
        return await download_gguf(directory, filename, size, sha256, url)


async def download_gguf(
    directory: Path, filename: str, size: int, sha256: str, url: str, *, allow_download: bool = True,
) -> Path:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    model = directory / filename

    def verified(path: Path) -> bool:
        if not path.is_file() or path.stat().st_size != size:
            return False
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest() == sha256

    if await asyncio.to_thread(verified, model):
        return model
    if not allow_download:
        raise ValueError(f"{filename} is missing or failed verification.")

    partial = model.with_suffix(".partial")
    if partial.is_file() and partial.stat().st_size >= size:
        if await asyncio.to_thread(verified, partial):
            partial.replace(model)
            return model
        partial.unlink()
    curl = "/usr/bin/curl" if Path("/usr/bin/curl").is_file() else shutil.which("curl")
    if not curl:
        raise RuntimeError("Curl is required to download the Rust speech weights.")
    download = await asyncio.create_subprocess_exec(
        curl, "--disable", "--fail", "--location", "--silent", "--show-error",
        "--connect-timeout", "15", "--speed-limit", "1024", "--speed-time", "30",
        "--retry", "3", "--continue-at", "-",
        "--output", partial, url,
    )
    try:
        if await download.wait():
            raise RuntimeError(f"Could not download {filename}.")
    finally:
        if download.returncode is None:
            with suppress(ProcessLookupError):
                download.kill()
            await download.wait()
    if not await asyncio.to_thread(verified, partial):
        partial.unlink(missing_ok=True)
        raise ValueError("The downloaded Rust speech model failed verification.")
    partial.replace(model)
    return model


async def start_bundled_speech(
    resources: Path, library: Path,
) -> tuple[RustSpeechClient, asyncio.subprocess.Process] | None:
    binary = resources.parent / "Helpers/jaro-speech"
    if not binary.is_file():
        return None
    model = await download_rumble_gguf(library / "speech-models")
    return await start_speech_process(binary, model)


async def start_speech_process(binary: Path, model: Path, *, idle_unload_seconds: int | None = None):
    token = token_hex(32)
    with temporary_directory(prefix="jaro-speech-") as folder:
        ready = Path(folder) / "port"
        options = ["--idle-unload-secs", str(idle_unload_seconds)] if idle_unload_seconds else []
        process = await asyncio.create_subprocess_exec(
            binary, "serve", "--port", "0", "--model", model, "--ready-file", ready, *options,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL,
            env={**os.environ, "JARD_SPEECH_TOKEN": token},
        )
        try:
            async with asyncio.timeout(20):
                while not ready.is_file() and process.returncode is None:
                    await asyncio.sleep(0.05)
                if process.returncode is not None:
                    raise RuntimeError("The bundled Rust speech process exited before startup.")
                port = int(ready.read_text())
                return RustSpeechClient(f"http://127.0.0.1:{port}", token, trust_env=False), process
        except BaseException:
            await stop_speech_process(process)
            raise
