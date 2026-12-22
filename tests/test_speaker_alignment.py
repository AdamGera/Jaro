import unittest
from unittest.mock import patch

import numpy as np

from speaker_alignment import ctc_path


class DenseSpeechTest(unittest.TestCase):
    def test_backtracking_past_byte_boundary(self):
        labels = np.tile([1, 2], 75)
        scores = np.full((len(labels), 3), -20.0, dtype=np.float32)
        scores[np.arange(len(labels)), labels] = 0
        path = ctc_path(scores, labels, blank=0)
        np.testing.assert_array_equal(path, 2 * np.arange(len(labels)) + 1)


class SpeakerTurnTest(unittest.TestCase):
    def test_brief_replies_near_block_edges_keep_original_text(self):
        from types import SimpleNamespace
        from speaker_alignment import label_speakers

        frames = np.zeros((100, 8), dtype=np.float32)
        frames[:34, 2] = 1
        frames[34:56, 5] = 1
        frames[56:, 2] = 1
        session = SimpleNamespace(blocks=[(300, frames[:45]), (345, frames[45:])],
                                  frame_duration=.01, offset=-1, last_speaker=None)
        turns, words = label_speakers(session, "Ready?  Oui! 好。",
                                      [(0, (0, .34)), (8, (.34, .56)), (13, (.56, 1)), (14, None)],
                                      48000, 1, 16000, True)
        self.assertEqual([w["speaker"] for w in words], [3, 6, 3, 3])
        self.assertEqual([t["text"] for t in turns], ["Ready?", "Oui!", "好。"])
        self.assertEqual([t["start"] for t in turns], [3, 3.34, 3.56])

    def test_native_and_source_scorers_agree_on_overlapping_windows(self):
        import speaker_alignment as scoring

        if not scoring.speaker_worker():
            self.skipTest("requires the native desktop speaker helper")
        rng = np.random.default_rng(40)
        blocks = [(n * 120, rng.random((130, 8), dtype=np.float32)) for n in range(20)]
        spans = [(i, i + 31) for i in range(0, 2400, 15)] + [(-1, 0), (2500, 2550), (0, 18)]
        for previous in (None, 4, 8):
            actual = scoring.assign_speakers(blocks, spans, previous)
            with patch.object(scoring, "speaker_worker", return_value=None):
                self.assertEqual(actual, scoring.assign_speakers(blocks, spans, previous))


class PlaybackTimingTest(unittest.TestCase):
    def test_word_records_preserve_script_spacing_and_absolute_seek_times(self):
        from speaker_alignment import word_records

        text = "你好،  مرحبا!"
        words = [(0, (0.12, 0.25)), (1, (0.25, 0.45)), (2, None), (5, (1.0, 2.2))]
        records = word_records(text, words, start=25, duration=2)
        self.assertEqual("".join(w["text"] + w["separator"] for w in records), text)
        self.assertEqual(records[0]["start"], 25.12)
        self.assertEqual(records[-1]["end"], 27)
        self.assertIsNone(records[2]["start"])
        self.assertEqual(records[2]["blockStart"], 25)
