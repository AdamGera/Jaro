"""Isolated disposable subprocess for PyTorch Nemotron-3 speaker diarization.

Keeps PyTorch and its sticky Apple Silicon Metal heaps completely out of the
main `server.py` process. When a meeting finishes and sits idle, closing the
worker exits the child process so macOS reclaims 100% of its GPU and RAM.
"""
from __future__ import annotations

from contextlib import suppress
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import threading


def _read_exact(stream, size: int) -> bytes:
    buf = bytearray()
    while len(buf) < size:
        chunk = stream.read(size - len(buf))
        if not chunk:
            raise EOFError("Diarizer worker pipe closed.")
        buf.extend(chunk)
    return bytes(buf)


def _write_frame(stream, header: dict, payload: bytes = b"") -> None:
    raw_header = json.dumps(header, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    stream.write(struct.pack("<I", len(raw_header)))
    stream.write(raw_header)
    if payload:
        stream.write(payload)
    stream.flush()


def _read_frame(stream) -> tuple[dict, bytes]:
    header_len = struct.unpack("<I", _read_exact(stream, 4))[0]
    header = json.loads(_read_exact(stream, header_len).decode("utf-8"))
    pcm_len = int(header.get("pcm_len") or 0)
    payload = _read_exact(stream, pcm_len) if pcm_len > 0 else b""
    return header, payload


class SubprocessSpeakerSession:
    """Drop-in proxy for `diarization.SpeakerSession` backed by `diarizer_worker`."""

    def __init__(self, worker: SubprocessDiarizer, session_id: int):
        self._worker = worker
        self._session_id = session_id
        self._closed = False

    def push(self, pcm: bytes, offset=None, *, final: bool = False):
        self._worker._rpc(
            {"op": "push", "id": self._session_id, "offset": offset, "final": bool(final), "pcm_len": len(pcm)},
            pcm,
        )

    def covers(self, end_sample: int) -> bool:
        reply = self._worker._rpc({"op": "covers", "id": self._session_id, "end_sample": int(end_sample)})
        return bool(reply["value"])

    def label(self, text: str, words, offset: int, duration: float, *, include_word_times: bool = False):
        encoded_words = [
            [int(pos), [float(timing[0]), float(timing[1])] if timing is not None else None]
            for pos, timing in (words or ())
        ]
        reply = self._worker._rpc({
            "op": "label",
            "id": self._session_id,
            "text": text,
            "words": encoded_words,
            "offset": int(offset),
            "duration": float(duration),
            "include_word_times": bool(include_word_times),
        })
        return reply["segments"], reply["words"]

    def intervals(self, offset: int, duration: float):
        reply = self._worker._rpc({
            "op": "intervals",
            "id": self._session_id,
            "offset": int(offset),
            "duration": float(duration),
        })
        return reply["intervals"]

    def close(self):
        if self._closed:
            return
        self._closed = True
        with suppress(Exception):
            self._worker._drop_session(self._session_id)

    def __del__(self):
        self.close()


class SubprocessDiarizer:
    """Drop-in proxy for `diarization.Diarizer` running inside a disposable child process."""

    def __init__(self, *, startup_timeout: float = 90.0):
        script = Path(__file__).resolve()
        env = {**os.environ, "PYTHONUNBUFFERED": "1"}
        if sys.platform == "darwin":
            env.setdefault("PYTORCH_MPS_LOW_WATERMARK_RATIO", "0.0")
        env["TRANSFORMERS_OFFLINE"] = "1"
        env["HF_HUB_DISABLE_TELEMETRY"] = "1"
        env["TOKENIZERS_PARALLELISM"] = "false"
        # Ensure `engine/` is importable even when launched via bundled PythonRuntime.
        engine_dir = str(script.parent)
        existing_py = env.get("PYTHONPATH", "")
        if engine_dir not in existing_py.split(os.pathsep):
            env["PYTHONPATH"] = f"{engine_dir}{os.pathsep}{existing_py}" if existing_py else engine_dir

        self._lock = threading.Lock()
        self._closed = False
        self._proc = subprocess.Popen(
            [sys.executable, "-u", str(script)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=sys.stderr,
            env=env,
        )
        try:
            ready_box: list[dict | BaseException] = []

            def wait_ready():
                try:
                    header, _ = _read_frame(self._proc.stdout)
                    ready_box.append(header)
                except BaseException as exc:
                    ready_box.append(exc)

            reader = threading.Thread(target=wait_ready, daemon=True)
            reader.start()
            reader.join(timeout=startup_timeout)
            if not ready_box:
                raise TimeoutError("Timed out starting the speaker diarization worker.")
            if isinstance(ready_box[0], BaseException):
                raise RuntimeError("The speaker diarization worker exited before startup.") from ready_box[0]
            if not ready_box[0].get("ok"):
                raise RuntimeError(ready_box[0].get("error") or "Speaker diarization worker failed to start.")
            self.device = str(ready_box[0].get("device") or "cpu")
        except BaseException:
            self.close()
            raise

    def _rpc(self, header: dict, payload: bytes = b"") -> dict:
        with self._lock:
            if self._closed or self._proc.poll() is not None:
                raise RuntimeError("Speaker diarization worker is not running.")
            _write_frame(self._proc.stdin, header, payload)
            reply, _ = _read_frame(self._proc.stdout)
            if not reply.get("ok"):
                raise RuntimeError(reply.get("error") or "Speaker diarization worker request failed.")
            return reply

    def _drop_session(self, session_id: int) -> None:
        if self._closed or self._proc.poll() is not None:
            return
        if not self._lock.acquire(blocking=False):
            return
        try:
            if self._closed or self._proc.poll() is not None:
                return
            _write_frame(self._proc.stdin, {"op": "drop_session", "id": int(session_id)})
            _read_frame(self._proc.stdout)
        except Exception:
            pass
        finally:
            self._lock.release()

    def session(self, live: bool = False) -> SubprocessSpeakerSession:
        reply = self._rpc({"op": "new_session", "live": bool(live)})
        return SubprocessSpeakerSession(self, int(reply["id"]))

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            proc = self._proc
        try:
            if proc.poll() is None and proc.stdin is not None:
                with suppress(OSError, BrokenPipeError):
                    _write_frame(proc.stdin, {"op": "shutdown"})
                with suppress(OSError):
                    proc.stdin.close()
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                with suppress(OSError):
                    proc.terminate()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    with suppress(OSError):
                        proc.kill()
                    with suppress(Exception):
                        proc.wait(timeout=2.0)
        finally:
            for pipe in (proc.stdin, proc.stdout):
                if pipe is not None:
                    with suppress(OSError):
                        pipe.close()

    def __del__(self):
        self.close()


def _run_worker() -> int:
    # Keep stdin/stdout binary clean; redirect any stray library prints to stderr.
    stdin = sys.stdin.buffer
    stdout = sys.stdout.buffer
    sys.stdout = sys.stderr

    try:
        import torch
        from diarization import Diarizer
        from rumble_model import speech_backend

        device, _ = speech_backend(torch)
        diarizer = Diarizer(device)
    except Exception as exc:
        _write_frame(stdout, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})
        return 1

    _write_frame(stdout, {"ok": True, "device": device})
    sessions = {}
    next_id = 1

    while True:
        try:
            header, payload = _read_frame(stdin)
        except EOFError:
            break
        except Exception as exc:
            with suppress(Exception):
                _write_frame(stdout, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})
            break

        op = header.get("op")
        if op == "shutdown":
            break
        try:
            if op == "new_session":
                sid = next_id
                next_id += 1
                sessions[sid] = diarizer.session(live=bool(header.get("live", False)))
                _write_frame(stdout, {"ok": True, "id": sid})
            elif op == "drop_session":
                sessions.pop(int(header["id"]), None)
                _write_frame(stdout, {"ok": True})
            elif op == "push":
                sess = sessions[int(header["id"])]
                sess.push(payload, header.get("offset"), final=bool(header.get("final", False)))
                _write_frame(stdout, {"ok": True})
            elif op == "covers":
                sess = sessions[int(header["id"])]
                _write_frame(stdout, {"ok": True, "value": bool(sess.covers(int(header["end_sample"])))})
            elif op == "label":
                sess = sessions[int(header["id"])]
                words = [
                    (int(pos), (float(timing[0]), float(timing[1])) if timing is not None else None)
                    for pos, timing in (header.get("words") or ())
                ]
                segments, word_times = sess.label(
                    str(header.get("text") or ""),
                    words,
                    int(header["offset"]),
                    float(header["duration"]),
                    include_word_times=bool(header.get("include_word_times", False)),
                )
                _write_frame(stdout, {"ok": True, "segments": segments, "words": word_times})
            elif op == "intervals":
                sess = sessions[int(header["id"])]
                intervals = sess.intervals(int(header["offset"]), float(header["duration"]))
                _write_frame(stdout, {"ok": True, "intervals": intervals})
            else:
                _write_frame(stdout, {"ok": False, "error": f"Unknown op: {op}"})
        except Exception as exc:
            _write_frame(stdout, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})

    sessions.clear()
    return 0


if __name__ == "__main__":
    raise SystemExit(_run_worker())
