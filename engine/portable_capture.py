"""Write live portable desktop audio to recoverable drafts."""
import asyncio
import ctypes
from functools import cache
from engine_paths import WORKSPACE_ROOT
from collections import deque
from contextlib import ExitStack, aclosing, contextmanager, suppress
import os
from time import monotonic
import wave

import numpy as np

from native_recordings import (open_portable_recording_marker, portable_draft_frames as draft_frames,
                               recording_marker, recording_metadata, repair_portable_draft, source_tracks,
                               trim_portable_pcm, write_recording_metadata)
from meeting_rolling import rolling_path
from rumble_model import SAMPLE_RATE


FRAME_BYTES = 2
BLOCK_BYTES = SAMPLE_RATE * FRAME_BYTES // 10
HISTORY_BLOCKS = 30
VOICE_FRAME = SAMPLE_RATE // 50
RELEASE_BASE = SAMPLE_RATE // 5
RELEASE_CAP = 3 * RELEASE_BASE
QUIET_TAIL_MINIMUM = 2 * VOICE_FRAME
DICTATION_STALL = 4
BLUETOOTH_AUDIBLE_RMS = 0.00032
BLUETOOTH_CUE_TIMEOUT = 2.5


class CaptureError(RuntimeError):
    pass


class CaptureEndedBeforeAudio(CaptureError):
    """The recorder closed its audio pipe before producing any samples."""


@contextmanager
def private_wav(path):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
    with os.fdopen(fd, "wb") as file, wave.open(file, "wb") as writer:
        writer.setparams((1, FRAME_BYTES, SAMPLE_RATE, 0, "NONE", ""))
        yield writer, file


@cache
def desktop_helpers():
    path = WORKSPACE_ROOT / "bin" / ("jaro-desktop.dll" if os.name == "nt" else "jaro-desktop.so")
    return ctypes.CDLL(str(path)) if path.is_file() else None


def desktop_text_scale():
    helpers = desktop_helpers()
    return helpers.jaro_text_scale_percent() if helpers else 100


@cache
def audio_splitter():
    helpers = desktop_helpers()
    if helpers is None:
        return None
    split = helpers.jaro_split
    split.argtypes = (ctypes.c_char_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_double), ctypes.c_size_t, ctypes.c_bool)
    split.restype = ctypes.c_bool
    return split


def split_audio(block, mute=False):
    frames, remainder = divmod(len(block), 4)
    if not remainder and 0 < frames <= 48000 and (split := audio_splitter()):
        size = frames * 2
        output = ctypes.create_string_buffer(3 * size)
        levels = (ctypes.c_double * 2)()
        if split(bytes(block), output, levels, frames, mute):
            return output[:size], output[size:2 * size], output[2 * size:], tuple(levels)
    # Source installs without native helpers follow the same privacy rule.
    channels = np.frombuffer(block, dtype="<i2").reshape(-1, 2)
    if mute:
        channels = channels.copy()
        channels[:, 0] = 0
    pcm = channels.astype(np.float32)
    mixed = np.rint(pcm.mean(axis=1)).astype("<i2").tobytes()
    levels = np.minimum(1, np.sqrt(np.mean(pcm ** 2, axis=0)) * (5 / 32_768))
    return mixed, channels[:, 0].tobytes(), channels[:, 1].tobytes(), tuple(map(float, levels))


def classify_speech_level(level, floor):
    floor = max(-90, min(level, floor + .06))
    return floor, level > max(-55, floor + 12)


class PortableRecording:
    def __init__(self, key, path, mode, *, seconds=3 * 3600, microphone=""):
        self.key = key
        self.path = path
        self.mode = mode
        self.meeting = False
        self.exclude_dictation = None
        self.mic_guard_until = 0.
        self.seconds = seconds
        self.microphone = microphone
        self.dictation = False
        self.watch_microphone = False
        self.interrupted = False
        self.stopping = False
        self.pcm_epoch = None
        self.speech_floor = None
        self.first_speech_end = None
        self.pcm_updated = asyncio.Event()
        self.blocks = deque(maxlen=HISTORY_BLOCKS)
        self.frames = 0
        self.levels = None
        self.measure_level = False
        self.bluetooth_microphone = False
        self.ready = asyncio.Event()
        self.usable_audio = asyncio.Event()
        self.process = None
        self.worker = None

    async def start(self):
        ended_before_audio = False
        try:
            self.process = await self.spawn()
            self.worker = asyncio.create_task(self.collect())
            await asyncio.wait_for(self.ready.wait(), 5)
            if self.frames and not self.worker.done():
                return
            ended_before_audio = self.dictation and not self.frames and self.process.stdout.at_eof()
        except (OSError, TimeoutError):
            pass
        except asyncio.CancelledError:
            await self.stop()
            raise
        with suppress(OSError):
            await self.stop()
        if not self.frames and not self.meeting:
            clear_draft(self.path)
        label = {"mic": "microphone audio", "system": "computer audio", "both": "both audio sources"}[self.mode]
        failure = CaptureEndedBeforeAudio if ended_before_audio else CaptureError
        raise failure(f"Jaro could not capture {label}. Check your system sound settings and try again.")

    async def spawn(self):
        raise NotImplementedError

    def request_stop(self):
        with suppress(ProcessLookupError):
            self.process.terminate()

    async def capture_blocks(self, block_bytes, frame_bytes):
        while True:
            try:
                async with asyncio.timeout(DICTATION_STALL if self.dictation else None):
                    data = await self.process.stdout.readexactly(block_bytes)
            except TimeoutError:
                self.interrupted = not self.stopping
                return
            except asyncio.IncompleteReadError as error:
                data = error.partial[:len(error.partial) // frame_bytes * frame_bytes]
                if self.dictation and not self.stopping:
                    filled = self.frames + len(data) // frame_bytes
                    self.interrupted = filled + VOICE_FRAME < self.seconds * SAMPLE_RATE
            if data:
                yield data
            if len(data) < block_bytes:
                return

    def meeting_mic_muted(self):
        if self.exclude_dictation is None:
            return False
        # Mute before the first write, including during microphone startup and
        # the capture driver's buffered tail. Never mute while just transcribing.
        now = monotonic()
        if self.exclude_dictation.capture is not None:
            self.mic_guard_until = now + .35
            return True
        return now < self.mic_guard_until

    async def collect(self):
        dual = self.mode == "both"
        frame_bytes = FRAME_BYTES * (2 if dual else 1)
        block_bytes = VOICE_FRAME * FRAME_BYTES if self.dictation else BLOCK_BYTES * (2 if dual else 1)
        if self.dictation:
            self.blocks = deque(maxlen=HISTORY_BLOCKS * 5)
        try:
            async with aclosing(self.capture_blocks(block_bytes, frame_bytes)) as blocks:
                with ExitStack() as files:
                    writer, mixed_file = files.enter_context(private_wav(self.path))
                    if dual:
                        tracks = source_tracks(self.path)
                        mic, mic_file = files.enter_context(private_wav(tracks["mic"]))
                        system, system_file = files.enter_context(private_wav(tracks["system"]))
                    async for block in blocks:
                        if dual:
                            block, microphone, computer_audio, self.levels = split_audio(block, self.meeting_mic_muted())
                            mic.writeframes(microphone)
                            system.writeframes(computer_audio)
                            mic_file.flush()
                            system_file.flush()
                        if self.measure_level and not dual:
                            samples = np.frombuffer(block, dtype="<i2").astype(np.float32)
                            self.levels = (min(1.0, float(np.sqrt(np.mean(samples ** 2))) * (5 / 32_768)),)
                        # Commit the mix last. A recovered take ends at the last committed mix frame.
                        writer.writeframes(block)
                        mixed_file.flush()
                        if self.dictation and self.pcm_epoch is None:
                            self.pcm_epoch = monotonic() - len(block) / (SAMPLE_RATE * FRAME_BYTES)
                        self.blocks.append((self.frames, block))
                        self.frames += len(block) // FRAME_BYTES
                        self.ready.set()
                        if self.dictation:
                            if not self.usable_audio.is_set() and block:
                                raw = np.frombuffer(block, dtype="<i2").astype(np.float32)
                                if float(np.sqrt(np.mean(raw ** 2))) / 32_768 >= BLUETOOTH_AUDIBLE_RMS:
                                    self.usable_audio.set()
                            # Keep evidence of speech after its PCM leaves the rolling buffer.
                            if self.first_speech_end is None and len(block) == block_bytes:
                                samples = np.frombuffer(block, dtype="<i2")
                                level = 20 * np.log10(max(1e-9, np.std(samples) / 32768))
                                floor = self.speech_floor if self.speech_floor is not None else level
                                self.speech_floor, speaking = classify_speech_level(level, floor)
                                if speaking:
                                    self.first_speech_end = self.frames
                            self.pcm_updated.set()
        finally:
            self.ready.set()
            self.usable_audio.set()
            self.pcm_updated.set()

    def recent(self, offset):
        start = min(self.frames, max(offset, self.blocks[0][0] if self.blocks else 0))
        data = b"".join(block[max(0, start - at) * FRAME_BYTES:] for at, block in self.blocks)
        return start, data

    async def stop(self):
        if self.process is None:
            return
        if self.process.returncode is None:
            self.stopping = True
            self.request_stop()
        try:
            await asyncio.wait_for(self.process.wait(), 2)
        except TimeoutError:
            with suppress(ProcessLookupError):
                self.process.kill()
            await self.process.wait()
        if self.worker is not None:
            await self.worker
        if self.dictation:
            normal = (0,) if os.name == "nt" or not self.stopping else (0, -15, 255)
            self.interrupted |= self.process.returncode not in normal

    async def finish_dictation(self, released_at):
        if self.pcm_epoch is None:
            await self.stop()
            return
        release = max(0, round((released_at - self.pcm_epoch) * SAMPLE_RATE))
        window = max(0, (release - 2 * SAMPLE_RATE) // VOICE_FRAME * VOICE_FRAME)
        deadline = released_at + .7  # Includes time for the final audio packet.
        cutoff = None
        while True:
            offset, data = self.recent(window)
            heard_earlier = self.first_speech_end is not None and self.first_speech_end <= offset
            cutoff = release_cutoff(offset, data, release, heard_earlier=heard_earlier)
            left = deadline - monotonic()
            if cutoff is not None or self.worker.done() or left <= 0:
                break
            self.pcm_updated.clear()
            try:
                await asyncio.wait_for(self.pcm_updated.wait(), left)
            except TimeoutError:
                break
        await self.stop()
        if self.interrupted:
            return
        frames = min(self.frames, cutoff if cutoff is not None else release + RELEASE_CAP)
        if frames < self.frames:
            trim_portable_pcm(self.path, frames)
            self.frames = frames


def release_cutoff(offset, data, release, *, heard_earlier=False):
    """Shorten confirmed quiet, or keep the normal tail with room for continuing speech."""
    captured = offset + len(data) // FRAME_BYTES
    base, cap = release + RELEASE_BASE, release + RELEASE_CAP
    if captured < release + QUIET_TAIL_MINIMUM:
        return None
    start = max(0, (base - offset) // VOICE_FRAME)
    count = len(data) // (VOICE_FRAME * FRAME_BYTES)
    samples = np.frombuffer(data, dtype="<i2", count=count * VOICE_FRAME).reshape(-1, VOICE_FRAME)
    levels = 20 * np.log10(np.maximum(1e-9, np.std(samples, axis=1) / 32768))
    # Both capture transports can fill holes with digital silence. Only received signal
    # at the noise floor can confirm quiet on these raw PCM streams.
    signal = np.any(samples, axis=1)
    voice = []
    quiet = []
    floor = levels[0] if len(levels) else -90
    for level, present in zip(levels, signal):
        floor, speaking = classify_speech_level(level, floor)
        voice.append(speaking)
        quiet.append(present and level <= max(-70, floor + 4))

    released = (release - offset) // VOICE_FRAME
    if 0 <= released < count and (heard_earlier or any(voice[:released])):
        quiet_before = 0
        for is_quiet in reversed(quiet[max(0, released - 10):released]):
            if not is_quiet:
                break
            quiet_before += 1
        if quiet_before >= 3:
            cutoff = release + max(QUIET_TAIL_MINIMUM, RELEASE_BASE - quiet_before * VOICE_FRAME)
            last = (cutoff - offset) // VOICE_FRAME
            # The frame containing the deadline must be complete. Also preserve any later
            # energy within the normal grace period that the recorder has already sent.
            if last < count and all(quiet[released:min(count, start + 1)]):
                return cutoff
    if captured < base:
        return None

    heard = gap = 0
    for speaking in reversed(voice[:start]):
        if speaking:
            gap = 0
            heard += 1
            if heard == 5:
                break
        else:
            gap += 1
            if gap > 2:
                break
    if heard < 5:
        return base
    quiet = 0
    for index in range(start, min(count, (cap - offset) // VOICE_FRAME)):
        quiet = 0 if voice[index] else quiet + 1
        if quiet == 8:
            return max(base, offset + (index + 1) * VOICE_FRAME)
    return cap if captured >= cap else None


def draft_tracks(path, committed_frames, *, recovery=False):
    tracks = {}
    for kind, track in source_tracks(path).items():
        if recovery:
            if repair_portable_draft(track, expected_frames=committed_frames) == committed_frames:
                tracks[kind] = track
            continue
        frames = draft_frames(track)
        if frames < committed_frames:
            continue
        if frames > committed_frames:
            trim_portable_pcm(track, committed_frames)
        tracks[kind] = track
    return tracks


def claim_recording_draft(path, metadata):
    marker = recording_marker(path)
    claim = open_portable_recording_marker(marker, create=True)
    try:
        write_recording_metadata(claim, metadata)
    except BaseException:
        claim.close()
        with suppress(OSError):
            marker.unlink()
        raise
    return claim


def draft_metadata(path):
    marker = recording_marker(path)
    if marker.is_symlink():
        return {}
    try:
        with marker.open("rb") as file:
            return recording_metadata(file)
    except OSError:
        return {}


def clear_draft(path):
    for file in (*source_tracks(path).values(), path, recording_marker(path), rolling_path(path)):
        file.unlink(missing_ok=True)
