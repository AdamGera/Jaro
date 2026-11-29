import wave
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import numpy as np

from audio_file import SAMPLE_RATE, decimate_pcm16_to_16k_f32
from meeting_echo import reduce_mixed_echo


def write_track(path, pcm, rate):
    raw = np.rint(pcm * 32768).astype("<i2").tobytes()
    with wave.open(str(path), "wb") as wav:
        wav.setparams((1, 2, rate, 0, "NONE", ""))
        wav.writeframes(raw)
    return raw


class MixedMeetingEchoTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.tracks = {name: root / f"{name}.wav" for name in ("mic", "system")}
        self.random = np.random.default_rng(12)

    def recognize(self, local, remote, rate, start=0):
        write_track(self.tracks["mic"], local, rate)
        write_track(self.tracks["system"], remote, rate)
        original = {name: path.read_bytes() for name, path in self.tracks.items()}
        raw = np.rint((remote[start:] + local[start:]) * 16384).astype("<i2").tobytes()
        mixed = decimate_pcm16_to_16k_f32(raw, rate)
        reduced, microphone = reduce_mixed_echo(mixed, self.tracks, start, rate)
        self.assertEqual(len(reduced), len(mixed))
        self.assertEqual({name: path.read_bytes() for name, path in self.tracks.items()}, original)
        return mixed, reduced, microphone

    def test_confirmed_delayed_echo_is_removed_while_double_talk_stays(self):
        for rate in (16_000, 48_000):
            with self.subTest(rate=rate):
                delay = rate * 83 // 1000
                start = rate // 2
                remote = self.random.normal(0, .07, rate * 3 + 1)
                local = self.random.normal(0, .02, rate * 3 + 1)
                mic = local + .46 * np.r_[np.zeros(delay), remote[:-delay]]
                mixed, reduced, microphone = self.recognize(mic, remote, rate, start)
                ideal_raw = np.rint((remote[start:] + local[start:]) * 16384).astype("<i2").tobytes()
                ideal, old, new = (np.frombuffer(value, dtype="<f4") for value in
                                   (decimate_pcm16_to_16k_f32(ideal_raw, rate), mixed, reduced))
                trimmed = slice(200, -200)  # Ignore intentional edge fades.
                before = np.std((old - ideal)[trimmed])
                after = np.std((new - ideal)[trimmed])
                self.assertLess(after, .04 * before)
                self.assertEqual(len(microphone), len(reduced))

    def test_unrelated_speech_silent_system_and_ambiguous_tone_keep_original_mix(self):
        size = SAMPLE_RATE * 2
        remote = self.random.normal(0, .05, size)
        local = self.random.normal(0, .035, size)
        tone = .08 * np.sin(np.arange(size) * 2 * np.pi / 128)
        for mic, system in ((local, remote), (local, np.zeros(size)), (.5 * tone, tone)):
            mixed, reduced, microphone = self.recognize(mic, system, SAMPLE_RATE)
            self.assertIs(reduced, mixed)
            self.assertIsNone(microphone)

    def test_later_reflection_uses_echo_only_evidence_and_keeps_local_voice(self):
        rate = SAMPLE_RATE
        remote = self.random.normal(0, .07, rate * 3)
        local = self.random.normal(0, .023, rate * 3)
        local[:rate] = 0
        delay = rate // 10
        reflection = delay + rate // 25
        mic = local + .5 * np.r_[np.zeros(delay), remote[:-delay]]
        mic += .1 * np.r_[np.zeros(reflection), remote[:-reflection]]
        mixed, reduced, _ = self.recognize(mic, remote, rate)
        ideal = (remote + local) / 2
        before, after = (np.frombuffer(value, dtype="<f4") - ideal for value in (mixed, reduced))
        self.assertLess(np.std(after[rate:-200]), .04 * np.std(before[rate:-200]))

    def test_incomplete_track_does_not_change_the_mix(self):
        samples = np.full(SAMPLE_RATE, .05)
        remote = write_track(self.tracks["system"], samples, SAMPLE_RATE)
        mix = decimate_pcm16_to_16k_f32(remote, SAMPLE_RATE)
        write_track(self.tracks["mic"], samples[:-16], SAMPLE_RATE)
        self.assertEqual(reduce_mixed_echo(mix, self.tracks, 0, SAMPLE_RATE), (mix, None))
