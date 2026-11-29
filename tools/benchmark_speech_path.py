"""Stage 0 baseline & A/B experiment benchmark for Jaro's Rumble2 Flash speech path.

Measures audio I/O, Rumble2 Flash inference, CTC alignment, Nemotron diarization,
MPS/RSS memory, and independent experiments (static KV cache on live, CTC silence
screening, periodic MPS cache trim, and in-process streaming WAV decoding).
"""
from __future__ import annotations

import argparse
import asyncio
from contextlib import nullcontext
import json
from pathlib import Path
import resource
import subprocess
import sys
import tempfile
import time
import wave

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "engine"))

from audio_file import audio_blocks, audio_duration, decimate_pcm16_to_16k_f32  # noqa: E402
from diarization import Diarizer  # noqa: E402
from live_preview import CommitAction, LiveWindowPlanner, SkipAction, TentativeAction  # noqa: E402
from rumble_model import MAX_SAMPLES, SAMPLE_RATE, RumbleModel, language_prompt  # noqa: E402
from server import SpeechInference  # noqa: E402


RATE_48K = 48_000


def rss_mb() -> float:
    # macOS ru_maxrss is in bytes; Linux is in KiB.
    raw = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return raw / (1024 * 1024) if sys.platform == "darwin" else raw / 1024


def mps_mem_mb(torch_mod) -> tuple[float, float]:
    if not torch_mod.backends.mps.is_available():
        return 0.0, 0.0
    cur = torch_mod.mps.current_allocated_memory() / (1024 * 1024)
    drv = torch_mod.mps.driver_allocated_memory() / (1024 * 1024)
    return round(cur, 1), round(drv, 1)


def synth_clip(voice: str, text: str, out_wav: Path, *, rate: int = RATE_48K) -> None:
    aiff = out_wav.with_suffix(".aiff")
    subprocess.run(["say", "-v", voice, "-o", str(aiff), text], check=True)
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-i", str(aiff), "-ac", "1", "-ar", str(rate), "-f", "wav", str(out_wav)],
        check=True,
    )
    aiff.unlink(missing_ok=True)


def read_wav_i16(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as w:
        assert w.getnchannels() == 1 and w.getsampwidth() == 2
        return np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").copy()


def write_wav_i16(path: Path, samples: np.ndarray, rate: int = RATE_48K) -> None:
    clipped = np.clip(samples, -32768, 32767).astype("<i2")
    with wave.open(str(path), "wb") as w:
        w.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        w.writeframes(clipped.tobytes())


def generate_corpus(folder: Path) -> dict[str, Path]:
    folder.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(42)

    def silence(sec: float, noise_amp: float = 0.0) -> np.ndarray:
        n = int(sec * RATE_48K)
        if noise_amp <= 0:
            return np.zeros(n, dtype=np.float32)
        return rng.normal(0.0, noise_amp * 32768.0, size=n).astype(np.float32)

    paths: dict[str, Path] = {}

    # 1. English multi-utterance with natural pauses + silence gaps
    en_a = folder / "_en_a.wav"
    en_b = folder / "_en_b.wav"
    synth_clip(
        "Daniel",
        "Good morning everyone. Today we are reviewing the audio pipeline latency and memory footprint for local transcription.",
        en_a,
    )
    synth_clip(
        "Kathy",
        "That sounds great. Our priority is keeping live words fast while keeping speaker labels accurate after stop.",
        en_b,
    )
    a_pcm = read_wav_i16(en_a).astype(np.float32)
    b_pcm = read_wav_i16(en_b).astype(np.float32)
    en_full = np.concatenate([silence(0.6, 0.0005), a_pcm, silence(1.4, 0.0005), b_pcm, silence(2.5, 0.0005)])
    paths["en_dialogue"] = folder / "en_dialogue.wav"
    write_wav_i16(paths["en_dialogue"], en_full)

    # 2. Quiet English speech (-24 dB attenuation + -58 dBFS room noise)
    quiet_pcm = a_pcm[: 5 * RATE_48K] * 0.063 + silence(min(5.0, len(a_pcm) / RATE_48K), 0.0012)[: min(len(a_pcm), 5 * RATE_48K)]
    paths["en_quiet"] = folder / "en_quiet.wav"
    write_wav_i16(paths["en_quiet"], np.concatenate([silence(1.0, 0.0012), quiet_pcm, silence(1.0, 0.0012)]))

    # 3. Pure room noise / silence (tests screen_nonspeech speedup)
    paths["room_noise"] = folder / "room_noise.wav"
    write_wav_i16(paths["room_noise"], silence(12.0, 0.0015))

    # 4. Hebrew
    he_raw = folder / "_he.wav"
    synth_clip(
        "Carmit",
        "שלום לכולם, היום אנחנו בודקים את איכות התמלול בעברית ואת מהירות העיבוד המקומי במחשב.",
        he_raw,
    )
    he_pcm = read_wav_i16(he_raw).astype(np.float32)
    paths["he_speech"] = folder / "he_speech.wav"
    write_wav_i16(paths["he_speech"], np.concatenate([silence(0.5), he_pcm, silence(1.0), he_pcm, silence(0.5)]))

    # 5. Arabic
    ar_raw = folder / "_ar.wav"
    synth_clip(
        "Majed",
        "مرحبا بالجميع، اليوم نختبر جودة النسخ الصوتي باللغة العربية وسرعة المعالجة المحلية.",
        ar_raw,
    )
    ar_pcm = read_wav_i16(ar_raw).astype(np.float32)
    paths["ar_speech"] = folder / "ar_speech.wav"
    write_wav_i16(paths["ar_speech"], np.concatenate([silence(0.5), ar_pcm, silence(1.0), ar_pcm, silence(0.5)]))

    # 6. Overlapping 2-speaker clip
    overlap_len = max(len(a_pcm), len(b_pcm)) + 2 * RATE_48K
    mix = np.zeros(overlap_len, dtype=np.float32)
    mix[: len(a_pcm)] += 0.5 * a_pcm
    start_b = min(len(a_pcm) // 2, overlap_len - len(b_pcm))
    mix[start_b : start_b + len(b_pcm)] += 0.5 * b_pcm
    paths["overlap_speakers"] = folder / "overlap_speakers.wav"
    write_wav_i16(paths["overlap_speakers"], mix)

    # 7. Longer dual-source mix (~90 s with ~30% silence)
    long_parts = []
    for i in range(4):
        long_parts.extend([
            0.5 * a_pcm,
            silence(1.8, 0.0008),
            0.5 * b_pcm,
            silence(3.5 if i % 2 == 0 else 1.2, 0.0008),
        ])
    paths["long_dual"] = folder / "long_dual.wav"
    write_wav_i16(paths["long_dual"], np.concatenate(long_parts))

    for tmp in (en_a, en_b, he_raw, ar_raw):
        tmp.unlink(missing_ok=True)
    return paths


def wav_pcm_16k_f32_full(path: Path) -> bytes:
    with wave.open(str(path), "rb") as w:
        rate = w.getframerate()
        raw = w.readframes(w.getnframes())
    out = decimate_pcm16_to_16k_f32(raw, rate)
    assert out is not None
    return out


async def benchmark_io(path: Path) -> dict:
    t0 = time.perf_counter()
    dur_ffprobe = await audio_duration(path)
    t_ffprobe = (time.perf_counter() - t0) * 1000

    t0 = time.perf_counter()
    with wave.open(str(path), "rb") as w:
        dur_wav = w.getnframes() / w.getframerate()
    t_wav_dur = (time.perf_counter() - t0) * 1000

    t0 = time.perf_counter()
    ff_blocks = [b async for b in audio_blocks(path, pause_aware=True, fast_wav=False)]
    t_ffmpeg = (time.perf_counter() - t0) * 1000

    t0 = time.perf_counter()
    inproc = wav_pcm_16k_f32_full(path)
    t_inproc = (time.perf_counter() - t0) * 1000

    return {
        "duration_s": round(dur_wav, 2),
        "ffprobe_ms": round(t_ffprobe, 1),
        "wav_header_ms": round(t_wav_dur, 3),
        "ffmpeg_blocks_ms": round(t_ffmpeg, 1),
        "inproc_decimate_ms": round(t_inproc, 1),
        "ffmpeg_bytes": sum(len(b) for b in ff_blocks),
        "inproc_bytes": len(inproc),
        "dur_match": abs((dur_ffprobe or 0) - dur_wav) < 0.02,
    }


def timed_rumble_call(
    model: RumbleModel,
    pcm: bytes,
    languages: tuple[str, ...] = (),
    *,
    timed: bool = True,
    cache_implementation: str | None = None,
    screen_nonspeech: bool = False,
) -> dict:
    """Measure Rumble decode and CTC alignment separately."""
    audio = model.np.frombuffer(pcm, dtype="<f4").copy()
    if model.np.max(model.np.abs(audio)) < 0.001:
        return {"text": "", "language": None, "words": [], "rumble_ms": 0.0, "ctc_ms": 0.0}

    t0 = time.perf_counter()
    prompt = language_prompt(languages)
    if timed and model.aligner is not None:
        with model.aligner.capture() as states:
            text, language = model._decode(
                audio,
                prompt=prompt,
                cache_implementation=cache_implementation,
                screen_nonspeech=screen_nonspeech,
            )
        t1 = time.perf_counter()
        words = model.aligner.words(text, states[0] if states else None) if text else []
        t2 = time.perf_counter()
        return {
            "text": text,
            "language": language,
            "words": words,
            "rumble_ms": (t1 - t0) * 1000,
            "ctc_ms": (t2 - t1) * 1000,
        }
    text, language = model._decode(
        audio,
        prompt=prompt,
        cache_implementation=cache_implementation,
        screen_nonspeech=screen_nonspeech,
    )
    t1 = time.perf_counter()
    return {
        "text": text,
        "language": language,
        "words": [],
        "rumble_ms": (t1 - t0) * 1000,
        "ctc_ms": 0.0,
    }


async def benchmark_final_pass(
    model: RumbleModel,
    diarizer: Diarizer,
    path: Path,
    languages: tuple[str, ...] = (),
    *,
    screen_nonspeech: bool = False,
    periodic_trim_every: int = 0,
    fast_wav_io: bool = False,
) -> dict:
    t_total_0 = time.perf_counter()
    t_io = 0.0
    t_rumble = 0.0
    t_ctc = 0.0
    t_nemotron = 0.0
    max_block_rumble = 0.0

    speakers = diarizer.session(live=False)
    pending = []
    samples = 0
    texts = []
    word_count = 0
    timed_words = 0
    speaker_turns = []

    peak_mps_cur = 0.0
    peak_mps_drv = 0.0

    def sample_mps():
        nonlocal peak_mps_cur, peak_mps_drv
        cur, drv = mps_mem_mb(model.torch)
        peak_mps_cur = max(peak_mps_cur, cur)
        peak_mps_drv = max(peak_mps_drv, drv)

    t0 = time.perf_counter()
    if fast_wav_io:
        full_pcm = wav_pcm_16k_f32_full(path)
        from audio_file import quiet_sample_boundary

        blocks = []
        off = 0
        limit = MAX_SAMPLES * 4
        while off < len(full_pcm):
            chunk = full_pcm[off : off + limit + 4]
            if len(chunk) > limit:
                cut = quiet_sample_boundary(np.frombuffer(chunk, dtype="<f4", count=MAX_SAMPLES)) * 4
                blocks.append(chunk[:cut])
                off += cut
            else:
                blocks.append(chunk)
                off += len(chunk)
    else:
        blocks = [b async for b in audio_blocks(path, multilingual=len(languages) > 1, pause_aware=True, fast_wav=False)]
    t_io += (time.perf_counter() - t0) * 1000

    blocks_done = 0

    def run_block(pcm: bytes, offset: int):
        nonlocal t_rumble, t_ctc, t_nemotron, max_block_rumble, word_count, timed_words, blocks_done
        res = timed_rumble_call(
            model,
            pcm,
            languages,
            timed=True,
            cache_implementation="static",
            screen_nonspeech=screen_nonspeech,
        )
        t_rumble += res["rumble_ms"]
        t_ctc += res["ctc_ms"]
        max_block_rumble = max(max_block_rumble, res["rumble_ms"] + res["ctc_ms"])
        duration = len(pcm) / (4 * SAMPLE_RATE)
        tn0 = time.perf_counter()
        segs, words = speakers.label(res["text"], res["words"], offset, duration, include_word_times=True)
        _ = speakers.intervals(offset, duration)
        t_nemotron += (time.perf_counter() - tn0) * 1000
        if res["text"]:
            texts.append(res["text"])
        word_count += len(words)
        timed_words += sum(1 for w in words if w["start"] is not None)
        speaker_turns.extend((s["speaker"], s["text"]) for s in segs)
        sample_mps()
        blocks_done += 1
        if periodic_trim_every > 0 and blocks_done % periodic_trim_every == 0:
            model.release_device_cache()
            sample_mps()

    for pcm in blocks:
        offset = samples
        samples += len(pcm) // 4
        tn0 = time.perf_counter()
        speakers.push(pcm)
        t_nemotron += (time.perf_counter() - tn0) * 1000
        pending.append((pcm, offset))
        while pending and speakers.covers(pending[0][1] + len(pending[0][0]) // 4):
            run_block(*pending.pop(0))

    if pending:
        tn0 = time.perf_counter()
        speakers.push(b"", final=True)
        t_nemotron += (time.perf_counter() - tn0) * 1000
        for item in pending:
            run_block(*item)

    stop_to_final_ms = (time.perf_counter() - t_total_0) * 1000
    return {
        "blocks": len(blocks),
        "audio_s": round(samples / SAMPLE_RATE, 2),
        "audio_io_ms": round(t_io, 1),
        "rumble_ms": round(t_rumble, 1),
        "ctc_align_ms": round(t_ctc, 1),
        "nemotron_ms": round(t_nemotron, 1),
        "stop_to_final_ms": round(stop_to_final_ms, 1),
        "max_block_dictation_wait_ms": round(max_block_rumble, 1),
        "words": word_count,
        "timed_words": timed_words,
        "turns": len(speaker_turns),
        "peak_mps_cur_mb": peak_mps_cur,
        "peak_mps_drv_mb": peak_mps_drv,
        "text": " ".join(texts),
    }


def benchmark_live_variants(model: RumbleModel, path: Path, languages: tuple[str, ...] = ()) -> dict:
    """Compare live 4s dynamic vs 4s static vs 8s bounded static vs tentative 2s untimed."""
    full_pcm = wav_pcm_16k_f32_full(path)
    total_samples = len(full_pcm) // 4

    def run_chunks(chunk_s: float, *, cache_impl: str | None, timed: bool, screen: bool) -> dict:
        step = int(chunk_s * SAMPLE_RATE) * 4
        rumble_times = []
        ctc_times = []
        texts = []
        peak_cur = peak_drv = 0.0
        for off in range(0, len(full_pcm), step):
            chunk = full_pcm[off : off + step]
            if len(chunk) < SAMPLE_RATE * 4 // 2:
                continue
            res = timed_rumble_call(
                model,
                chunk,
                languages,
                timed=timed,
                cache_implementation=cache_impl,
                screen_nonspeech=screen,
            )
            rumble_times.append(res["rumble_ms"])
            ctc_times.append(res["ctc_ms"])
            if res["text"]:
                texts.append(res["text"])
            cur, drv = mps_mem_mb(model.torch)
            peak_cur, peak_drv = max(peak_cur, cur), max(peak_drv, drv)
        return {
            "chunks": len(rumble_times),
            "total_rumble_ms": round(sum(rumble_times), 1),
            "p50_rumble_ms": round(float(np.median(rumble_times)), 1) if rumble_times else 0.0,
            "max_rumble_ms": round(max(rumble_times), 1) if rumble_times else 0.0,
            "total_ctc_ms": round(sum(ctc_times), 1),
            "peak_mps_cur_mb": peak_cur,
            "peak_mps_drv_mb": peak_drv,
            "text": " ".join(texts),
        }

    return {
        "audio_s": round(total_samples / SAMPLE_RATE, 2),
        "live_4s_dynamic_timed": run_chunks(4.0, cache_impl=None, timed=True, screen=False),
        "live_4s_static_timed": run_chunks(4.0, cache_impl="static", timed=True, screen=False),
        "live_4s_static_screened": run_chunks(4.0, cache_impl="static", timed=True, screen=True),
        "live_2s_tentative_dynamic": run_chunks(2.0, cache_impl=None, timed=False, screen=True),
        "live_2s_tentative_static": run_chunks(2.0, cache_impl="static", timed=False, screen=True),
        "live_8s_static_screened": run_chunks(8.0, cache_impl="static", timed=True, screen=True),
    }


def benchmark_planned_live_and_dictation(model: RumbleModel, path: Path, languages: tuple[str, ...] = ()) -> dict:
    """Simulate real-time 200 ms arrival through LiveWindowPlanner + measure dictation contention."""
    raw_i16 = read_wav_i16(path)
    raw_bytes = raw_i16.tobytes()
    rate = RATE_48K
    step = rate // 5  # 200 ms
    planner = LiveWindowPlanner(rate)

    def reader(start: int, frames: int) -> bytes | None:
        chunk = raw_bytes[start * 2 : (start + frames) * 2]
        return chunk if len(chunk) == frames * 2 else None

    first_word_audio_s: float | None = None
    first_word_infer_ms: float | None = None
    first_stable_audio_s: float | None = None
    tentative_ms: list[float] = []
    commit_ms: list[float] = []
    committed_texts: list[str] = []

    for avail in range(step, len(raw_i16) + 1, step):
        action = planner.plan(avail, reader, show_live=True, under_load=False)
        if isinstance(action, SkipAction):
            planner.jump_to(action.cursor)
        elif isinstance(action, TentativeAction):
            pcm = decimate_pcm16_to_16k_f32(reader(action.start, action.frames) or b"", rate)
            assert pcm is not None
            res = timed_rumble_call(model, pcm, languages, timed=False, cache_implementation="static", screen_nonspeech=True)
            planner.mark_tentative(action.start + action.frames)
            tentative_ms.append(res["rumble_ms"])
            if first_word_audio_s is None and res["text"]:
                first_word_audio_s = round(avail / rate, 2)
                first_word_infer_ms = round(res["rumble_ms"], 1)
        elif isinstance(action, CommitAction):
            pcm = decimate_pcm16_to_16k_f32(reader(action.start, action.frames) or b"", rate)
            assert pcm is not None
            res = timed_rumble_call(model, pcm, languages, timed=True, cache_implementation="static", screen_nonspeech=True)
            planner.mark_committed(action.start + action.frames)
            commit_ms.append(res["rumble_ms"] + res["ctc_ms"])
            if res["text"]:
                committed_texts.append(res["text"])
                if first_stable_audio_s is None:
                    first_stable_audio_s = round(avail / rate, 2)

    return {
        "audio_s": round(len(raw_i16) / rate, 2),
        "first_tentative_at_audio_s": first_word_audio_s,
        "first_tentative_infer_ms": first_word_infer_ms,
        "first_stable_at_audio_s": first_stable_audio_s,
        "tentative_count": len(tentative_ms),
        "tentative_max_ms": round(max(tentative_ms), 1) if tentative_ms else 0.0,
        "commit_count": len(commit_ms),
        "commit_p50_ms": round(float(np.median(commit_ms)), 1) if commit_ms else 0.0,
        "commit_max_dictation_wait_ms": round(max(commit_ms), 1) if commit_ms else 0.0,
        "committed_text": " ".join(committed_texts),
    }


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--corpus-dir", type=Path, default=None)
    parser.add_argument("--json-out", type=Path, default=None)
    args = parser.parse_args()

    ctx = tempfile.TemporaryDirectory(prefix="jaro-bench-") if args.corpus_dir is None else nullcontext()
    with ctx as tmp:
        corpus_dir = args.corpus_dir or Path(tmp)
        paths = generate_corpus(corpus_dir)

        t0 = time.perf_counter()
        model = RumbleModel()
        model.enable_alignment()
        diarizer = Diarizer(model.device)
        load_ms = (time.perf_counter() - t0) * 1000
        cur, drv = mps_mem_mb(model.torch)

        report: dict = {
            "setup": {
                "device": model.device,
                "load_ms": round(load_ms, 1),
                "post_load_mps_cur_mb": cur,
                "post_load_mps_drv_mb": drv,
                "rss_mb": round(rss_mb(), 1),
            },
            "io": {},
            "live_experiments": {},
            "screen_nonspeech_check": {},
            "final_experiments": {},
        }

        # 1. Audio I/O baseline vs in-process WAV
        report["io"]["long_dual_90s"] = await benchmark_io(paths["long_dual"])

        # Also test a 15-minute synthetic 48 kHz WAV purely for I/O scaling
        wav_15m = corpus_dir / "io_15m.wav"
        write_wav_i16(wav_15m, np.zeros(15 * 60 * RATE_48K, dtype=np.float32))
        report["io"]["synthetic_15m"] = await benchmark_io(wav_15m)
        wav_15m.unlink(missing_ok=True)

        # 2. Live A/B experiments (dynamic vs static KV cache, 2s tentative, 4s, 8s) + planned live simulation
        report["live_experiments"]["en_dialogue"] = benchmark_live_variants(model, paths["en_dialogue"], ("en",))
        report["live_experiments"]["planned_en_dialogue"] = benchmark_planned_live_and_dictation(model, paths["en_dialogue"], ("en",))
        report["live_experiments"]["planned_he_speech"] = benchmark_planned_live_and_dictation(model, paths["he_speech"], ("he",))
        report["live_experiments"]["planned_ar_speech"] = benchmark_planned_live_and_dictation(model, paths["ar_speech"], ("ar",))

        # 3. screen_nonspeech accuracy & false-blank check across slices
        for name, langs in (
            ("room_noise", ()),
            ("en_quiet", ("en",)),
            ("en_dialogue", ("en",)),
            ("he_speech", ("he",)),
            ("ar_speech", ("ar",)),
            ("overlap_speakers", ("en",)),
        ):
            pcm = wav_pcm_16k_f32_full(paths[name])
            unscreened = timed_rumble_call(model, pcm, langs, timed=True, cache_implementation="static", screen_nonspeech=False)
            screened = timed_rumble_call(model, pcm, langs, timed=True, cache_implementation="static", screen_nonspeech=True)
            report["screen_nonspeech_check"][name] = {
                "unscreened_ms": round(unscreened["rumble_ms"], 1),
                "screened_ms": round(screened["rumble_ms"], 1),
                "unscreened_ctc_ms": round(unscreened["ctc_ms"], 1),
                "screened_ctc_ms": round(screened["ctc_ms"], 1),
                "unscreened_words": len(unscreened["words"]),
                "screened_words": len(screened["words"]),
                "text_exact_match": unscreened["text"] == screened["text"],
                "unscreened_text": unscreened["text"][:160],
                "screened_text": screened["text"][:160],
            }

        # 4. Finalization experiments on long_dual + overlap + Hebrew + Arabic
        report["final_experiments"]["long_dual_baseline"] = await benchmark_final_pass(
            model, diarizer, paths["long_dual"], ("en",), screen_nonspeech=False, periodic_trim_every=0, fast_wav_io=False
        )
        report["final_experiments"]["long_dual_screened"] = await benchmark_final_pass(
            model, diarizer, paths["long_dual"], ("en",), screen_nonspeech=True, periodic_trim_every=0, fast_wav_io=True
        )
        report["final_experiments"]["long_dual_periodic_trim"] = await benchmark_final_pass(
            model, diarizer, paths["long_dual"], ("en",), screen_nonspeech=False, periodic_trim_every=2, fast_wav_io=True
        )
        for name, langs in (("overlap_speakers", ("en",)), ("he_speech", ("he",)), ("ar_speech", ("ar",))):
            report["final_experiments"][name] = await benchmark_final_pass(
                model, diarizer, paths[name], langs, screen_nonspeech=False, periodic_trim_every=0, fast_wav_io=True
            )

        report["setup"]["final_rss_mb"] = round(rss_mb(), 1)
        out = json.dumps(report, ensure_ascii=False, indent=2)
        if args.json_out:
            args.json_out.write_text(out, encoding="utf8")
        print(out)


if __name__ == "__main__":
    asyncio.run(main())
