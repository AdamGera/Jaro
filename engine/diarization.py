from collections import deque

import numpy as np
import torch
from transformers import AutoModelForAudioFrameClassification, AutoProcessor
from transformers.models.nemotron3_diarization.modeling_nemotron3_diarization import (
    Nemotron3DiarizationSpeakerCache,
)

from rumble_model import DIARIZATION_DIR, SAMPLE_RATE
from speaker_alignment import label_speakers


class Diarizer:
    def __init__(self, device):
        self.model = AutoModelForAudioFrameClassification.from_pretrained(
            DIARIZATION_DIR, local_files_only=True,
        ).to(device).eval()
        self.live = AutoProcessor.from_pretrained(DIARIZATION_DIR, local_files_only=True)
        self.final = AutoProcessor.from_pretrained(DIARIZATION_DIR, local_files_only=True)
        config = self.model.config
        self.final.streaming_modes["offline"] = (config.chunk_length, config.chunk_right_context)
        self.final.set_streaming_mode("offline")

    def session(self, live=False):
        processor = self.live if live else self.final
        cache = None
        if not live:
            config = self.model.config
            cache = Nemotron3DiarizationSpeakerCache(
                config.streaming_config,
                fifo_length=config.fifo_length,
                speaker_cache_update_period=config.speaker_cache_update_period,
            )
        return SpeakerSession(self.model, processor, cache)


class SpeakerSession:
    def __init__(self, model, processor, cache):
        self.model = model
        self.processor = processor
        self.cache = cache
        self.buffer = np.empty(0, dtype=np.float32)
        self.received = 0
        self.mel_frame = 0
        self.origin_frame = 0
        self.frame_duration = processor.feature_extractor.hop_length / SAMPLE_RATE
        self.blocks = deque()
        self.offset = -1
        self.previous_speaker = None
        self.last_speaker = None

    @torch.inference_mode()
    def push(self, pcm, offset=None, *, final=False):
        audio = np.frombuffer(pcm, dtype="<f4")
        if offset is not None:
            if offset > self.received:
                # Live was off during the gap. Keep the voice cache and start a new
                # acoustic window at the current recording time.
                self.buffer = np.empty(0, dtype=np.float32)
                self.blocks.clear()
                self.mel_frame = 0
                self.origin_frame = round(offset / SAMPLE_RATE / self.frame_duration)
                self.received = offset
            audio = audio[self.received - offset:]
        self.received += len(audio)
        self.buffer = np.concatenate((self.buffer, audio))
        processor = self.processor
        while True:
            first = self.mel_frame == 0
            size = processor.num_samples_first_audio_chunk if first else processor.num_samples_per_audio_chunk
            if len(self.buffer) < size:
                break
            self._infer(self.buffer[:size], first=first, final=False)
            next_frame = self.mel_frame + processor.num_mel_frames_per_step
            start = 0 if first else processor.audio_chunk_start(self.mel_frame)
            self.buffer = self.buffer[processor.audio_chunk_start(next_frame) - start:]
            self.mel_frame = next_frame
        if final and self.buffer.size:
            minimum = processor.feature_extractor.n_fft
            audio = np.pad(self.buffer, (0, max(0, minimum - len(self.buffer))))
            self._infer(audio, first=self.mel_frame == 0, final=True)
            self.buffer = np.empty(0, dtype=np.float32)

        cutoff = (self.received / SAMPLE_RATE - 100) / self.frame_duration
        while self.blocks and self.blocks[0][0] + len(self.blocks[0][1]) <= cutoff:
            self.blocks.popleft()

    def _infer(self, audio, *, first, final):
        inputs = self.processor(
            audio.copy(), sampling_rate=SAMPLE_RATE, is_streaming=True,
            is_first_audio_chunk=first, is_last_audio_chunk=final,
        ).to(self.model.device, dtype=self.model.dtype)
        output = self.model(**inputs, speaker_cache=self.cache)
        self.cache = output.speaker_cache
        self.blocks.append((self.origin_frame + self.mel_frame, output.logits[0].sigmoid().float().cpu().numpy()))

    def covers(self, end_sample):
        if not self.blocks:
            return False
        start, activity = self.blocks[-1]
        return round((start + len(activity)) * self.frame_duration * SAMPLE_RATE) >= end_sample

    def intervals(self, offset, duration):
        """Threshold each speaker independently so simultaneous voices survive."""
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

    def label(self, text, words, offset, duration, *, include_word_times=False):
        return label_speakers(self, text, words, offset, duration, SAMPLE_RATE, include_word_times)
