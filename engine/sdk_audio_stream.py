"""Leased, caller-supplied audio for the local desktop SDK."""

import asyncio
import logging
from secrets import token_hex
from uuid import uuid4

import numpy as np
from fastapi import HTTPException

from audio_file import MAX_AUDIO_SECONDS
from live_preview import CommitAction, LiveWindowPlanner, TentativeAction
from rumble_model import MODEL_ID, SAMPLE_RATE

LEASE_SECONDS = 10
MAX_PACKET_BYTES = 256 * 1024
BACKLOG_SECONDS = 120
EVENT_PAGE = 64
logger = logging.getLogger(__name__)


class StreamError(HTTPException):
    def __init__(self, status, code, message):
        super().__init__(status, {"code": code, "message": message})


class AudioStream:
    def __init__(self, sample_format, languages):
        self.id = str(uuid4())
        self.owner = token_hex(32)
        self.sample_format = sample_format
        self.languages = languages
        self.samples = 0
        self.audio = bytearray()
        self.finishing = False
        self.terminal = None
        self.segments = []
        self.changed = asyncio.Event()
        self.events_changed = asyncio.Event()
        self.ended = asyncio.Event()
        self.events = [{"type": "ready", "id": self.id, "model": MODEL_ID, "sampleRate": SAMPLE_RATE,
                        "sampleFormat": sample_format, "partials": True}]
        self.uploading = False
        self.decoding = False
        self.lease = None
        self.renew()

    def renew(self):
        if self.terminal:
            raise StreamError(409, "stream-ended", "This stream has ended.")
        if self.lease:
            self.lease.cancel()
        self.lease = asyncio.get_running_loop().call_later(
            LEASE_SECONDS, self.fail, "lease-expired", "The audio stream expired without a heartbeat.",
        )

    def push(self, raw):
        self.require_open()
        dtype = "<i2" if self.sample_format == "s16le" else "<f4"
        width = np.dtype(dtype).itemsize
        if not raw or len(raw) % width:
            raise StreamError(400, "invalid-audio", "Send a nonempty packet containing whole PCM samples.")
        count = len(raw) // width
        if self.samples + count > MAX_AUDIO_SECONDS * SAMPLE_RATE:
            raise StreamError(413, "audio-too-long", "The stream reached Jaro’s audio duration limit.")
        if len(self.audio) // 4 + count > BACKLOG_SECONDS * SAMPLE_RATE:
            raise StreamError(429, "stream-backlog-full", "Wait for Jaro to catch up before sending more audio.")
        samples = np.frombuffer(raw, dtype=dtype)
        if self.sample_format == "s16le":
            samples = samples.astype("<f4") / np.float32(32768)
        else:
            if not np.isfinite(samples).all():
                raise StreamError(400, "invalid-audio", "Audio samples must be finite.")
            samples = np.clip(samples, -1, 1)
        self.audio.extend(samples.astype("<f4", copy=False).tobytes())
        self.samples += count
        self.renew()
        self.changed.set()

    def require_open(self):
        if self.terminal or self.finishing:
            raise StreamError(409, "stream-ended", "This stream is no longer accepting audio.")

    def emit(self, event):
        self.events.append(event)
        self.events_changed.set()

    def end(self, event):
        if self.terminal:
            return
        self.lease.cancel()
        self.audio.clear()
        self.terminal = event
        self.emit(event)
        self.changed.set()
        self.ended.set()

    def fail(self, code, message):
        self.end({"type": "error", "code": code, "message": message})

    async def page(self, after):
        if after > len(self.events):
            raise StreamError(400, "invalid-cursor", "Use the cursor returned by the previous event request.")
        if after == len(self.events) and not self.terminal:
            self.events_changed.clear()
            try:
                await asyncio.wait_for(self.events_changed.wait(), 2)
            except TimeoutError:
                pass
        events = self.events[after:after + EVENT_PAGE]
        cursor = after + len(events)
        return {"events": events, "cursor": cursor, "done": bool(self.terminal and cursor == len(self.events))}

    async def finish(self):
        if not self.terminal and not self.finishing:
            self.finishing = True
            self.renew()
            self.changed.set()
        try:
            await asyncio.wait_for(self.ended.wait(), 120)
        except TimeoutError as error:
            raise StreamError(504, "stream-finish-timeout", "Jaro is still finishing the stream.") from error
        if self.terminal["type"] == "final":
            return {field: self.terminal[field] for field in ("transcript", "segments", "durationMs")}
        if self.terminal["type"] == "cancelled":
            raise StreamError(409, "stream-cancelled", "This stream was cancelled.")
        raise StreamError(409, self.terminal["code"], self.terminal["message"])

    async def run(self, decode, busy):
        planner = LiveWindowPlanner(SAMPLE_RATE, max_backlog_seconds=BACKLOG_SECONDS)
        partial = ""

        def read_pcm16(start, count):
            offset = (start - planner.cursor) * 4
            data = np.frombuffer(self.audio[offset:offset + count * 4], dtype="<f4")
            return np.clip(data * 32768, -32768, 32767).astype("<i2").tobytes()

        try:
            while not self.terminal:
                if self.finishing and not self.audio:
                    self.end({"type": "final", "transcript": " ".join(part["text"] for part in self.segments),
                              "segments": self.segments, "durationMs": round(self.samples * 1000 / SAMPLE_RATE)})
                    return
                if self.audio and busy():
                    await asyncio.sleep(.1)
                    continue
                action = planner.plan(self.samples, read_pcm16, show_live=not self.finishing)
                if self.finishing and not isinstance(action, CommitAction):
                    action = planner.plan(self.samples, read_pcm16, show_live=False, cut_frame=self.samples)
                if not isinstance(action, (CommitAction, TentativeAction)):
                    self.changed.clear()
                    await self.changed.wait()
                    continue
                pcm = bytes(self.audio[:action.frames * 4])
                self.decoding = True
                try:
                    text = await decode(pcm, self.languages)
                finally:
                    self.decoding = False
                if self.terminal:
                    return
                if text is None:
                    await asyncio.sleep(.1)
                    continue
                end = action.start + action.frames
                segment = len(self.segments)
                if isinstance(action, TentativeAction):
                    planner.mark_tentative(end)
                    if text != partial:
                        partial = text
                        self.emit({"type": "partial", "segment": segment, "stable": "", "tentative": text})
                else:
                    planner.mark_committed(end)
                    del self.audio[:action.frames * 4]
                    if text:
                        part = {"segment": segment, "startMs": round(action.start * 1000 / SAMPLE_RATE),
                                "endMs": round(end * 1000 / SAMPLE_RATE), "text": text}
                        self.segments.append(part)
                        self.emit({"type": "segment", **part})
                    elif partial:
                        self.emit({"type": "partial", "segment": segment, "stable": "", "tentative": ""})
                    partial = ""
        except asyncio.CancelledError:
            self.fail("engine-stopping", "Jaro is preparing to restart.")
            raise
        except Exception:
            logger.exception("Could not transcribe the SDK audio stream.")
            self.fail("transcription-failed", "Jaro could not transcribe the audio stream.")
