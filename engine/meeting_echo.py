"""Reduce confirmed computer-audio bleed in the recognition copy of a mix."""
import numpy as np

from audio_file import SAMPLE_RATE, decimate_pcm16_to_16k_f32
from live_preview import read_wav_i16_slice


EARLY = 3 * SAMPLE_RATE // 10
LATE = 6 * SAMPLE_RATE // 10
BLOCK = 4 * SAMPLE_RATE
FADE = SAMPLE_RATE // 100
REFLECTION = 16 * SAMPLE_RATE // 100
FIT_WINDOW = SAMPLE_RATE // 2
MIN_CORRELATION = 0.65


def echo_path(microphone, reference):
    """Find a distinctly aligned, coherent copy of the system signal."""
    width = len(microphone)
    if width < SAMPLE_RATE // 4:
        return None
    remote_power = np.r_[0.0, np.cumsum(reference * reference, dtype=np.float64)]
    energy = remote_power[width:] - remote_power[:-width]
    local = microphone - microphone.mean()
    local_power = float(np.sum(local * local, dtype=np.float64))
    if local_power < width * 1e-6 or energy.max() < width * 1e-6:
        return None
    # Only these shifts fit entirely in the padded reference, so the circular
    # correlation has the same dot products as a direct sliding search.
    size = 1 << (len(reference) - 1).bit_length()
    dots = np.fft.irfft(np.fft.rfft(reference, size) * np.fft.rfft(local, size).conj(), size)[:len(energy)]
    scores = np.abs(dots) / np.sqrt(np.maximum(energy, width * 1e-6) * local_power)
    shift = int(np.argmax(scores))
    score = scores[shift]
    # A tone can correlate at many offsets. Require an identifiable delay.
    distant = max(np.max(scores[:max(0, shift - FADE)], initial=0),
                  np.max(scores[shift + FADE + 1:], initial=0))
    gain = dots[shift] / max(energy[shift], 1e-9)
    if score < MIN_CORRELATION or score - distant < .08 or not .025 <= abs(gain) <= 1.5:
        return None
    return shift, np.float32(gain)


def coherent_echo(microphone, reference):
    path = echo_path(microphone, reference)
    if path is None:
        return None
    shift, gain = path
    width = len(microphone)
    echo = reference[shift:shift + width] * gain
    residual = microphone - echo
    # Fit at most one later reflection from a window dominated by the primary
    # echo. A local voice makes the residual too loud to use for the fit.
    first = max(0, shift - REFLECTION)
    last = shift - FADE
    if first < last:
        for start in range(0, width - FIT_WINDOW + 1, FIT_WINDOW):
            end = start + FIT_WINDOW
            if np.linalg.norm(residual[start:end]) > .4 * np.linalg.norm(echo[start:end]):
                continue
            reflection = echo_path(residual[start:end], reference[first + start:last + end])
            if reflection is not None and abs(reflection[1]) <= .4 * abs(gain):
                delay = first + reflection[0]
                echo += reference[delay:delay + width] * reflection[1]
                break
    return echo


def reduce_mixed_echo(pcm, tracks, start, rate):
    """Return aligned recognition PCM and the reduced mic, without rewriting any take."""
    count = len(pcm) // 4
    if rate not in (SAMPLE_RATE, 3 * SAMPLE_RATE) or count < SAMPLE_RATE // 4:
        return pcm, None
    scale = rate // SAMPLE_RATE
    history = min(start // scale, LATE)
    first = start - history * scale
    # The final 16 kHz sample can represent one or two remaining 48 kHz samples.
    needed = (history + count - 1) * scale + 1
    raw = [read_wav_i16_slice(tracks[name], first, needed) for name in ("system", "mic")]
    if any(data is None for data in raw) or not np.frombuffer(raw[0], dtype="<i2").any():
        return pcm, None
    system, mic = (np.frombuffer(decimate_pcm16_to_16k_f32(data, rate), dtype="<f4") for data in raw)
    microphone = mic[history:]
    reduction = None
    for offset in range(0, count, BLOCK):
        end = min(offset + BLOCK, count)
        left = history + offset - LATE
        right = history + end + EARLY
        reference = np.pad(system[max(0, left):right], (max(0, -left), max(0, right - len(system))))
        echo = coherent_echo(microphone[offset:end], reference)
        if echo is None:
            continue
        if reduction is None:
            reduction = np.zeros(count, dtype=np.float32)
        # Fade at block boundaries without shifting a timestamp or muting the mic.
        edge = min(FADE, len(echo) // 2)
        ramp = np.arange(edge, dtype=np.float32) / edge
        echo[:edge] *= ramp
        echo[-edge:] *= ramp[::-1]
        reduction[offset:end] = echo
    if reduction is None:
        return pcm, None
    mixed = np.frombuffer(pcm, dtype="<f4") - reduction * np.float32(.5)
    return np.clip(mixed, -1, 1).astype("<f4", copy=False).tobytes(), (microphone - reduction).astype("<f4", copy=False).tobytes()
