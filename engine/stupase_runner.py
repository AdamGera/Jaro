"""Download verified StuPASE weights or run its local, framed PCM worker."""

import os
from pathlib import Path
import struct
import sys

from engine_paths import WORKSPACE_ROOT


REVISION = "539963f425ae201ac8c379b6480e3b182a4840ad"
CHECKPOINTS = (
    ("DeWavLM-R.pt", 1261990714, "4eb21c9e6ab9bf51fe1c24a580e6f4c8f677ad4028e3b997e462e34f17c59ccf"),
    ("CFM.pt", 758024988, "df8e77fcc31554abb1b3481f1f4bc62688e75b9bd83081fb4d336b128f760f5e"),
    ("Vocoder_Mel-16k.pt", 242750990, "2d38b6adfb29129a4c78f7ed030aa75f1a922f71e0fc87f2e59f2c58d04ee13b"),
)
HEADER = struct.Struct("<I")
MAX_PCM_BYTES = 25 * 16000 * 4


def checkpoints_ready(root):
    try:
        return ((root / ".verified").read_text().strip() == REVISION
                and all((root / name).stat().st_size == size for name, size, _ in CHECKPOINTS))
    except (OSError, UnicodeError):
        return False


def download(root):
    if os.name == "nt":
        from windows_job import own_process_tree

        own_process_tree()
    sys.path.insert(0, str(WORKSPACE_ROOT / "desktop/build-tools"))
    from model_setup import fetch, install_lock, valid

    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with install_lock(root / ".lock"):
        if checkpoints_ready(root):
            return
        for name, size, digest in CHECKPOINTS:
            item = {"file": name, "size": size, "sha256": digest,
                    "url": f"https://huggingface.co/cisco-ai/stupase/resolve/{REVISION}/{name}"}
            dest = root / name
            if not valid(dest, item):
                partial = root / (name + ".partial")
                if not valid(partial, item):
                    fetch(item, partial, lambda _size: None)
                if not valid(partial, item):
                    partial.unlink(missing_ok=True)
                    raise ValueError(f"Could not verify {name}.")
                partial.replace(dest)
        marker = root / ".verified.partial"
        marker.write_text(REVISION + "\n")
        marker.replace(root / ".verified")


def _select_device(torch):
    override = os.environ.get("JARD_STUPASE_DEVICE", "").strip().lower()
    if override == "cpu":
        return "cpu", torch.float32
    if sys.platform == "darwin" and getattr(getattr(torch, "backends", None), "mps", None) and torch.backends.mps.is_available():
        return "mps", torch.float16
    return "cpu", torch.float32


def serve(root):
    import gc
    import numpy as np
    import torch
    from stupase_model.stupase import StuPASE

    if not checkpoints_ready(root):
        raise ValueError("StuPASE checkpoints are unavailable.")
    output = sys.stdout.buffer
    sys.stdout = sys.stderr
    torch.set_num_threads(min(6, os.cpu_count() or 1))
    device, dtype = _select_device(torch)
    model = StuPASE(*(root / name for name, _, _ in CHECKPOINTS)).eval()
    if device == "mps":
        try:
            model.to(device=device, dtype=dtype)
            model.vocoder.head.istft.to(device="cpu", dtype=torch.float32)
            # Precompile Metal pipelines on a 0.1 s silent clip during startup.
            with torch.inference_mode():
                _ = model(torch.zeros((1, 1600), device=device, dtype=dtype))
            torch.mps.synchronize()
            torch.mps.empty_cache()
            gc.collect()
        except Exception as exc:
            print(f"StuPASE MPS init failed ({exc}); falling back to CPU.", file=sys.stderr, flush=True)
            device, dtype = "cpu", torch.float32
            model.to(device="cpu", dtype=torch.float32)
    output.write(HEADER.pack(0))
    output.flush()
    while header := sys.stdin.buffer.read(HEADER.size):
        size, = HEADER.unpack(header)
        if size > MAX_PCM_BYTES or size % 4 or size == 0:
            raise ValueError("Invalid StuPASE input length.")
        pcm = sys.stdin.buffer.read(size)
        if len(pcm) != size:
            break
        samples = np.frombuffer(pcm, dtype="<f4")
        count = len(samples)
        if not np.isfinite(samples).all():
            output.write(HEADER.pack(size) + pcm)
            output.flush()
            continue
        # Clamp extreme CoreAudio spikes to [-1, 1] so FP16 attention stays well-conditioned.
        clamped = np.clip(samples, -1.0, 1.0)
        source_peak = float(np.max(np.abs(clamped)))
        if source_peak < 1e-8:
            output.write(HEADER.pack(size) + pcm)
            output.flush()
            continue
        padded = max(count, 1600)
        padded += (80 - padded) % 320
        source_cpu = torch.from_numpy(np.pad(clamped, (0, padded - count))).unsqueeze(0)
        enhanced = None
        if device == "mps":
            try:
                source = source_cpu.to(device=device, dtype=dtype)
                with torch.inference_mode():
                    enhanced_tensor = model(source)
                    torch.mps.synchronize()
                    enhanced = enhanced_tensor[0, :count].float().cpu().numpy()
                    torch.mps.empty_cache()
                if not np.isfinite(enhanced).all():
                    print("StuPASE MPS produced non-finite output; retrying clip on CPU.", file=sys.stderr, flush=True)
                    enhanced = None
                    device, dtype = "cpu", torch.float32
                    model.to(device="cpu", dtype=torch.float32)
                    torch.mps.empty_cache()
                    gc.collect()
            except Exception as exc:
                print(f"StuPASE MPS run failed ({exc}); downgrading worker to CPU.", file=sys.stderr, flush=True)
                enhanced = None
                device, dtype = "cpu", torch.float32
                model.to(device="cpu", dtype=torch.float32)
                torch.mps.empty_cache()
                gc.collect()
        if enhanced is None:
            with torch.inference_mode():
                enhanced = model(source_cpu)[0, :count].numpy()
        peak = float(np.max(np.abs(enhanced)))
        if not np.isfinite(enhanced).all():
            output.write(HEADER.pack(0))
        elif peak < 1e-8:
            output.write(HEADER.pack(size) + pcm)
        else:
            enhanced *= source_peak / peak
            output.write(HEADER.pack(size) + enhanced.astype("<f4", copy=False).tobytes())
        output.flush()


if __name__ == "__main__":
    command, folder = sys.argv[1:]
    if command == "download":
        download(Path(folder))
    elif command == "serve":
        serve(Path(folder))
