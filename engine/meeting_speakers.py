"""Use isolated tracks to resolve a single conflated speaker in a mixed meeting."""

from bisect import bisect_right
from contextlib import ExitStack
from itertools import groupby
import math
import wave

import numpy as np

FRAMES_PER_SECOND = 50
QUIET_RMS = 0.001
MIN_SOURCE_FRAMES = 15


def source_activity(mix):
    """Return aligned 20 ms evidence from PCM samples, with both-active frames marked ambiguous."""
    with ExitStack() as stack:
        files = [stack.enter_context(wave.open(str(path), "rb"))
                 for path in (mix, mix.with_name("mic.wav"), mix.with_name("system.wav"))]
        rate = files[0].getframerate()
        frames = files[0].getnframes()
        if rate not in (16_000, 48_000) or not frames or any(
                (stream.getnchannels(), stream.getsampwidth(), stream.getframerate(), stream.getnframes())
                != (1, 2, rate, frames) for stream in files):
            return None

        stride = rate // FRAMES_PER_SECOND
        mask = np.empty((frames + stride - 1) // stride, dtype=np.uint8)
        for frame in range(0, frames, 10 * rate):
            count = min(10 * rate, frames - frame)
            flags = []
            for stream in files[1:]:
                pcm = stream.readframes(count)
                if len(pcm) != count * 2:
                    return None
                samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768
                windows = np.pad(samples, (0, -count % stride)).reshape(-1, stride)
                flags.append(np.mean(windows * windows, axis=1) >= QUIET_RMS**2)
            start = frame // stride
            mask[start:start + len(flags[0])] = flags[0] + 2 * flags[1]
        return mask


def split_activity(activity, mask):
    """Keep Nemotron's activity bounds and cut only at independently active source changes."""
    spans = []
    counts = np.zeros(3, dtype=np.int64)
    for interval in sorted(activity, key=lambda item: item["start"]):
        start, end = interval["start"], interval["end"]
        first = max(0, math.floor(start * FRAMES_PER_SECOND))
        stop = math.ceil(end * FRAMES_PER_SECOND)
        region = mask[first:stop]
        if np.any(region == 3):
            return None
        active = np.flatnonzero(region)
        if not active.size:
            return None
        sources = region[active]
        counts += np.bincount(sources, minlength=3)
        cuts = np.flatnonzero(sources[1:] != sources[:-1]) + 1
        for cut in cuts:
            left, right = int(active[cut - 1]), int(active[cut])
            boundary = round((first + (left + right + 1) / 2) / FRAMES_PER_SECOND, 4)
            if not start < boundary < end:
                return None
            spans.append((start, boundary, int(sources[cut - 1])))
            start = boundary
        spans.append((start, end, int(sources[-1])))
    return spans, counts


def split_single_speaker(chunks, mix):
    """Refine the conflated result only when both tracks independently support speech."""
    activity = [span for chunk in chunks for span in chunk.get("activity", ())]
    speakers = {span["speaker"] for span in activity}
    if len(speakers) != 1:
        return None
    speaker = next(iter(speakers))
    if any(word.get("speaker") != speaker for chunk in chunks for word in chunk["words"]):
        return None
    if any(turn.get("speaker") != speaker for chunk in chunks for turn in chunk["segments"]):
        return None
    try:
        mask = source_activity(mix)
    except (OSError, EOFError, wave.Error):
        return None
    if mask is None:
        return None

    timelines = []
    counts = np.zeros(3, dtype=np.int64)
    for chunk in chunks:
        found = split_activity(chunk.get("activity", ()), mask)
        if found is None:
            return None
        spans, evidence = found
        counts += evidence
        timelines.append(spans)
    if min(counts[1:]) < MIN_SOURCE_FRAMES:
        return None

    first_source = next(spans[0][2] for spans in timelines if spans)
    ids = {first_source: speaker, 3 - first_source: 1 if speaker != 1 else 2}
    anchored_words = [0, 0, 0]
    revised = []
    for chunk, spans in zip(chunks, timelines, strict=True):
        words = chunk["words"]
        starts = [start for start, _, _ in spans]
        sources = []
        for word in words:
            if word["start"] is None or word["end"] is None:
                sources.append(None)
                continue
            middle = (word["start"] + word["end"]) / 2
            index = bisect_right(starts, middle) - 1
            source = spans[index][2] if index >= 0 and middle < spans[index][1] else None
            sources.append(source)
            if source is not None:
                anchored_words[source] += 1
        first = next((source for source in sources if source is not None), None)
        if words and first is None:
            return None
        if "".join(word["text"] + word.get("separator", " ") for word in words).strip() != chunk["text"].strip():
            return None

        labeled = []
        current = first
        for word, source in zip(words, sources, strict=True):
            current = source or current
            labeled.append({**word, "speaker": ids[current]})

        segments = []
        for number, group in groupby(labeled, key=lambda word: word["speaker"]):
            group = list(group)
            start = next((word["start"] for word in group if word["start"] is not None), None)
            end = next((word["end"] for word in reversed(group) if word["end"] is not None), None)
            if start is None or end is None:
                return None
            segments.append({"speaker": number, "start": start, "end": end,
                             "text": "".join(word["text"] + word.get("separator", " ") for word in group).strip()})
        revised.append({**chunk, "words": labeled, "segments": segments,
                        "activity": [{"speaker": ids[source], "start": start, "end": end} for start, end, source in spans]})

    if min(anchored_words[1:]) < 2:
        return None
    return revised, {str(ids[1]): "Microphone", str(ids[2]): "Computer audio"}
