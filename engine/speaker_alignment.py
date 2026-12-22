import ctypes
import json
import re
import struct
import sys
from contextlib import contextmanager
from functools import cache
from itertools import pairwise
from pathlib import Path

import numpy as np

# Preserve exact text slices, including punctuation and languages without spaces.
WORDS = re.compile(r"[\u3040-\u30ff\u3400-\u9fff]|[^\s\u3040-\u30ff\u3400-\u9fff]+")
SCREEN_FRAMES = 32


def word_records(text, words, start, duration):
    """Keep untimed words and preserve the original separators for display."""
    if not words:
        words = [(match.start(), None) for match in WORDS.finditer(text)]
    bounds = [left for left, _ in words] + [len(text)]
    records = []
    for (_, timing), (left, right) in zip(words, pairwise(bounds), strict=True):
        piece = text[left:right]
        records.append({
            "text": piece.rstrip(),
            "separator": piece[len(piece.rstrip()):],
            "start": round(start + min(timing[0], duration), 3) if timing else None,
            "end": round(start + min(timing[1], duration), 3) if timing else None,
            **({} if timing else {"blockStart": start}),
        })
    return records


class _SpeakerBlock(ctypes.Structure):
    _fields_ = [("start", ctypes.c_int64), ("length", ctypes.c_size_t), ("frames", ctypes.c_void_p)]


@cache
def speaker_worker():
    from engine_paths import ENGINE_ROOT, WORKSPACE_ROOT

    if sys.platform == "darwin":
        if WORKSPACE_ROOT != ENGINE_ROOT:
            return None
        path = WORKSPACE_ROOT.parent.parent / "Helpers/jaro-speakers.dylib"
    else:
        path = WORKSPACE_ROOT / "bin" / ("jaro-desktop.dll" if sys.platform == "win32" else "jaro-desktop.so")
    if not path.is_file():
        return None
    try:
        worker = ctypes.CDLL(str(path)).jaro_assign_speakers
    except (AttributeError, OSError):
        return None
    worker.argtypes = (ctypes.POINTER(_SpeakerBlock), ctypes.c_size_t, ctypes.POINTER(ctypes.c_int64),
                       ctypes.c_size_t, ctypes.c_uint8, ctypes.POINTER(ctypes.c_uint8))
    worker.restype = ctypes.c_bool
    return worker


def frame_span(start, end, stride):
    first = max(0, round(start / stride))
    return first, max(first + 1, round(end / stride))


def _speaker(blocks, first, last, previous):
    scores = np.zeros(8, dtype=np.float32)
    for block_start, activity in blocks:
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


def assign_speakers(blocks, spans, previous):
    if not spans or not blocks:
        return [None] * len(spans)
    # Keep a strong reference to all NumPy storage while ctypes releases the GIL.
    blocks = tuple(blocks)
    worker = speaker_worker()
    if worker and all(a.ndim == 2 and a.shape[1] == 8 and a.dtype == np.float32
                      and a.flags.c_contiguous and a.flags.aligned for _, a in blocks):
        refs = (_SpeakerBlock * len(blocks))(*((start, len(a), a.ctypes.data) for start, a in blocks))
        bounds = (ctypes.c_int64 * (len(spans) * 2))(*(frame for pair in spans for frame in pair))
        output = (ctypes.c_uint8 * len(spans))()
        if worker(refs, len(blocks), bounds, len(spans), previous or 0, output):
            return [number or None for number in output]
    speakers = []
    for first, last in spans:
        speaker = _speaker(blocks, first, last, previous) if first >= 0 else None
        speakers.append(speaker)
        previous = speaker or previous
    return speakers


def label_speakers(session, text, words, offset, duration, sample_rate, include_word_times):
    if not text:
        return [], []
    if offset > session.offset:
        session.previous_speaker = session.last_speaker
        session.offset = offset

    start = offset / sample_rate
    records = word_records(text, words, start, duration)
    spans = [frame_span(word["start"], word["end"], session.frame_duration)
             if word["start"] is not None else (-1, 0) for word in records]
    timed_speakers = assign_speakers(session.blocks, spans, session.previous_speaker)
    first_timed = next((item for item in timed_speakers if item), None)
    if first_timed:
        speaker = session.previous_speaker or first_timed
    else:
        # With no word anchors, the audio can still identify the voice in this block.
        speaker = assign_speakers(session.blocks, [frame_span(start, start + duration, session.frame_duration)],
                                  session.previous_speaker)[0] or session.previous_speaker or 1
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
    session.last_speaker = speaker
    for piece in pieces:
        piece["text"] = piece["text"].strip()
    return pieces, records if include_word_times else []


def native_word_spans(text, rows):
    """Convert native word times to character offsets, retaining any untimed text."""
    words = []
    cursor = 0
    for row in rows:
        token = row["text"].strip()
        start, end = row["startMs"], row["endMs"]
        if not token or not 0 <= start <= end:
            continue
        left = text.find(token, cursor)
        if left < 0:
            continue
        words.extend((match.start(), None) for match in WORDS.finditer(text, cursor, left))
        words.append((left, (start / 1000, end / 1000)))
        cursor = left + len(token)
    words.extend((match.start(), None) for match in WORDS.finditer(text, cursor))
    return words


def ctc_path(scores, labels, blank):
    """Return the CTC state selected for each frame, or None if no path fits."""
    expanded = np.full(2 * len(labels) + 1, blank)
    expanded[1::2] = labels
    skip = np.zeros(len(expanded), dtype=bool)
    skip[3::2] = labels[1:] != labels[:-1]
    frames = len(scores)
    if not frames:
        return None

    history = np.zeros((frames, len(expanded)), dtype=np.uint8)
    previous = np.full(len(expanded), -np.inf, dtype=np.float32)
    previous[:2] = scores[0, expanded[:2]]
    for frame in range(1, frames):
        step = np.r_[-np.inf, previous[:-1]]
        jump = np.r_[-np.inf, -np.inf, previous[:-2]]
        candidates = np.stack((previous, step, np.where(skip, jump, -np.inf)))
        history[frame] = candidates.argmax(axis=0)
        previous = candidates.max(axis=0) + scores[frame, expanded]

    state = len(expanded) - 2 + int(previous[-1] >= previous[-2])
    if not np.isfinite(previous[state]):
        return None
    path = np.empty(frames, dtype=np.int32)
    for frame in range(frames - 1, -1, -1):
        path[frame] = state
        state -= int(history[frame, state])
    return path


def _align_word_spans(text, sequence, logits, labels, fps):
    path = ctc_path(logits, labels, blank=0)
    if path is None:
        return []

    tokens = []
    for index, (_, span) in enumerate(sequence):
        frames = np.flatnonzero(path == 2 * index + 1)
        if frames.size and np.max(logits[frames, labels[index]] - logits[frames, 0]) >= -6:
            tokens.append((*span, frames[0] / fps, (frames[-1] + 1) / fps))

    words = []
    for match in WORDS.finditer(text):
        anchors = [token for token in tokens if token[1] > match.start() and token[0] < match.end()]
        timing = (float(anchors[0][2]), float(anchors[-1][3])) if anchors else None
        words.append((match.start(), timing))
    return words


class MmapCtcAligner:
    """Zero-PyTorch, CPU memory-mapped CTC word aligner using exact ctc_head weights."""

    def __init__(self, ctc_directory: Path, tokenizer_path: Path):
        from tokenizers import Tokenizer

        ctc_directory = Path(ctc_directory)
        vocab = json.loads((ctc_directory / "ctc_vocab.json").read_text())
        head_path = ctc_directory / "ctc_head.safetensors"
        with head_path.open("rb") as stream:
            header_len = struct.unpack("<Q", stream.read(8))[0]
            header = json.loads(stream.read(header_len))
        data_offset = 8 + header_len
        w_meta = header["weight"]
        b_meta = header["bias"]
        if w_meta["dtype"] != "F32" or b_meta["dtype"] != "F32":
            raise ValueError(f"Unsupported CTC head dtype: {w_meta['dtype']} / {b_meta['dtype']}")
        self._head_path = head_path
        self._weight_offset = data_offset + w_meta["data_offsets"][0]
        self._weight_shape = tuple(w_meta["shape"])
        self.weight = np.memmap(
            head_path, dtype="<f4", mode="r",
            offset=self._weight_offset,
            shape=self._weight_shape,
        )
        self.bias = np.memmap(
            head_path, dtype="<f4", mode="r",
            offset=data_offset + b_meta["data_offsets"][0],
            shape=tuple(b_meta["shape"]),
        )
        self.classes = {token: index for index, token in enumerate(vocab["token_ids"])}
        self.blank = int(vocab["blank"])
        self.fps = float(vocab["frames_per_second"])
        self.tokenizer = Tokenizer.from_file(str(tokenizer_path))

    def confidently_blank(self, states: np.ndarray, *, hint_text: str | None = None) -> bool:
        """Require blank to beat every token on every observed audio frame.

        When `hint_text` is provided (the ASR hypothesis for `states`), check its
        own token rows first (~10-30 rows, <0.2 ms, <100 KB touched). Any frame
        where a hypothesis token is within 2.0 logits of blank mathematically
        refutes `confidently_blank` without scanning the full 341 MB CTC table.
        Only if none of the hypothesis tokens refute it do we run the exact full
        vocabulary scan and immediately advise the OS to drop the clean mmap pages.
        """
        if states is None or not len(states):
            return False
        states = np.ascontiguousarray(states, dtype=np.float32)

        if hint_text:
            encoding = self.tokenizer.encode(hint_text, add_special_tokens=False)
            hint_rows = list(dict.fromkeys([
                self.blank,
                *(self.classes[token] for token in encoding.ids if token in self.classes),
            ]))
            if len(hint_rows) > 1:
                row_idx = np.asarray(hint_rows, dtype=np.intp)
                sub_w = np.asarray(self.weight[row_idx], dtype=np.float32)
                sub_b = np.asarray(self.bias[row_idx], dtype=np.float32)
                for start in range(0, len(states), SCREEN_FRAMES):
                    block = states[start:start + SCREEN_FRAMES]
                    sub_logits = block @ sub_w.T + sub_b
                    blank = sub_logits[:, 0]
                    best_hint = sub_logits[:, 1:].max(axis=1)
                    if not np.all(np.isfinite(blank) & np.isfinite(best_hint) & (blank >= best_hint + 2.0)):
                        return False

        # Exact full-vocabulary check streamed in 4,096-row (~14 MB) chunks so
        # we never fault the entire 341 MB memmap into persistent Python RSS.
        n_vocab, hidden = self._weight_shape
        blank_w = np.asarray(self.weight[self.blank], dtype=np.float32)
        blank_b = float(self.bias[self.blank])
        blank_scores = states @ blank_w + blank_b
        if not np.all(np.isfinite(blank_scores)):
            return False
        threshold = blank_scores - 2.0  # Every non-blank logit must be <= threshold.

        row_chunk = 4096
        buf = bytearray(row_chunk * hidden * 4)
        mv = memoryview(buf)
        bias_all = np.asarray(self.bias, dtype=np.float32)
        with self._head_path.open("rb") as stream:
            stream.seek(self._weight_offset)
            row = 0
            while row < n_vocab:
                count = min(row_chunk, n_vocab - row)
                nbytes = count * hidden * 4
                view = mv[:nbytes]
                got = stream.readinto(view)
                if got != nbytes:
                    raise EOFError("Truncated CTC weight file during blank check.")
                w_chunk = np.frombuffer(view, dtype="<f4").reshape(count, hidden)
                b_chunk = bias_all[row:row + count]
                logits = states @ w_chunk.T + b_chunk
                if row <= self.blank < row + count:
                    logits[:, self.blank - row] = -np.inf
                best = logits.max(axis=1)
                if not np.all(np.isfinite(best) & (best <= threshold)):
                    return False
                row += count
        return True

    def words(self, text: str, states: np.ndarray | None):
        if not text or states is None or not len(states):
            return []
        encoding = self.tokenizer.encode(text, add_special_tokens=False)
        sequence = [
            (self.classes[token], span)
            for token, span in zip(encoding.ids, encoding.offsets, strict=True)
            if token in self.classes and span[1] > span[0]
        ]
        if not sequence or len(sequence) > len(states):
            return []

        rows = list(dict.fromkeys([self.blank, *(token for token, _ in sequence)]))
        columns = {row: index for index, row in enumerate(rows)}
        row_idx = np.asarray(rows, dtype=np.intp)
        states_f32 = np.ascontiguousarray(states, dtype=np.float32)
        logits = states_f32 @ np.asarray(self.weight[row_idx], dtype=np.float32).T + np.asarray(
            self.bias[row_idx], dtype=np.float32
        )
        labels = np.array([columns[token] for token, _ in sequence], dtype=np.int32)
        return _align_word_spans(text, sequence, logits, labels, self.fps)


class CtcAligner:
    def __init__(self, directory, tower, tokenizer):
        from safetensors.torch import load_file

        vocab = json.loads((directory / "ctc_vocab.json").read_text())
        weights = load_file(directory / "ctc_head.safetensors")
        parameter = next(tower.parameters())
        self.weight = weights["weight"].to(parameter.device, parameter.dtype)
        self.bias = weights["bias"].to(parameter.device, parameter.dtype)
        self.classes = {token: index for index, token in enumerate(vocab["token_ids"])}
        self.blank = vocab["blank"]
        self.fps = vocab["frames_per_second"]
        self.tower = tower
        self.tokenizer = tokenizer

    @contextmanager
    def capture(self):
        states = []
        hook = self.tower.ln_post.register_forward_hook(lambda _layer, _args, output: states.append(output))
        try:
            yield states
        finally:
            hook.remove()

    def confidently_blank(self, states):
        """Require blank to beat every token on every observed audio frame."""
        import torch

        if not len(states):
            return False
        with torch.inference_mode():
            for block in states.split(SCREEN_FRAMES):
                count = len(block)
                if count < SCREEN_FRAMES:
                    block = torch.nn.functional.pad(block, (0, 0, 0, SCREEN_FRAMES - count))
                logits = torch.nn.functional.linear(block, self.weight, self.bias)[:count]
                blank = logits[:, self.blank].float().clone()
                logits[:, self.blank] = -torch.inf
                best = logits.amax(dim=1).float()
                # A margin of two logits is required, so an ambiguous frame still goes to ASR.
                if not (torch.isfinite(blank) & torch.isfinite(best) & (blank >= best + 2)).all().item():
                    return False
        return True

    def warm_screen(self):
        self.confidently_blank(self.weight.new_zeros((SCREEN_FRAMES, self.weight.shape[1])))

    def words(self, text, states):
        import torch

        if not text or states is None:
            return []
        encoding = self.tokenizer(text, add_special_tokens=False, return_offsets_mapping=True)
        sequence = [(self.classes[token], span) for token, span in zip(
            encoding.input_ids, encoding.offset_mapping, strict=True
        ) if token in self.classes and span[1] > span[0]]
        if not sequence or len(sequence) > len(states):
            return []

        rows = list(dict.fromkeys([self.blank, *(token for token, _ in sequence)]))
        columns = {row: index for index, row in enumerate(rows)}
        with torch.inference_mode():
            indices = torch.tensor(rows, device=self.weight.device)
            logits = torch.nn.functional.linear(
                states, self.weight.index_select(0, indices), self.bias.index_select(0, indices)
            ).float().cpu().numpy()
        labels = np.array([columns[token] for token, _ in sequence], dtype=np.int32)
        return _align_word_spans(text, sequence, logits, labels, self.fps)
