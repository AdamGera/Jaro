"""Prepare the pinned speech model through the desktop's verified installer."""
import asyncio
from contextlib import suppress
import json
import os
from pathlib import Path
import platform
import signal
import subprocess
import sys

from engine_paths import WORKSPACE_ROOT
from rumble_model import MODEL_DIR


class ModelUnavailable(RuntimeError):
    def __init__(self):
        super().__init__("Rumble2 Flash is unavailable. Run `jardctl model install` or open Jaro to set up the model.")


def model_command(action, *, all_models=False):
    helper = os.environ.get("JARD_EMBEDDED_HELPER")
    if helper:
        return [helper, action, *([] if all_models else ["--speech-only"])]
    command = [sys.executable, str(WORKSPACE_ROOT / "desktop/build-tools/model_setup.py"), action]
    if all_models:
        machine = platform.machine().lower()
        portable_x64 = sys.platform in ("linux", "win32") and machine in ("x86_64", "amd64")
        linux_arm64 = sys.platform == "linux" and machine in ("aarch64", "arm64")
        if not (portable_x64 or linux_arm64):
            raise RuntimeError("Use an installed macOS, Linux (x64 or ARM64), or Windows (x64) workspace to set up the full local model set.")
        return [*command, "--portable"]
    return [*command, "--speech-only"]


def model_environment():
    return {**os.environ, "JARD_MODEL_DIR": str(MODEL_DIR.resolve())}


def model_status(*, all_models=False):
    result = subprocess.run(model_command("model-status", all_models=all_models),
                            env=model_environment(), capture_output=True, timeout=10,
                            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    try:
        status = json.loads(result.stdout)
        if result.returncode or type(status["ready"]) is not bool or type(status["bytes"]) is not int:
            raise ValueError("Invalid model status.")
        return status
    except (TypeError, KeyError, ValueError) as error:
        raise RuntimeError("Could not read the pinned Jaro model status.") from error


async def install_workspace_models(report, *, repair=False, pause=None):
    return await install_models(report, all_models=True, repair=repair, pause=pause)


async def install_models(report, *, all_models=False, repair=False, source=None, pause=None):
    # Descendants stay in the desktop's owned process group or Windows Job.
    command = model_command("models", all_models=all_models)
    if repair:
        command.append("--repair")
    if pause is not None:
        command.append("--pause-on-parent-close")
    if source is not None:
        command.extend(("--from", str(source.resolve(strict=True))))
    process = await asyncio.create_subprocess_exec(
        *command, env=model_environment(),
        stdin=subprocess.PIPE if pause is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    ready = False
    paused = False
    failure = None
    pause_task = None
    if pause is not None:
        async def close_on_pause():
            await pause.wait()
            process.stdin.close()

        pause_task = asyncio.create_task(close_on_pause())
    try:
        async for line in process.stdout:
            event = json.loads(line)
            match event.get("event"):
                case "progress":
                    report(event["completed"], event["total"])
                case "error":
                    failure = event.get("message")
                case "ready":
                    ready = event.get("ready") is True
                case "paused":
                    paused = pause is not None and pause.is_set()
        if await process.wait() or not (ready or paused):
            raise RuntimeError(failure or "Could not verify the installed models.")
        return ready
    finally:
        if pause_task is not None:
            pause_task.cancel()
            await asyncio.gather(pause_task, return_exceptions=True)
            process.stdin.close()
        if process.returncode is None:
            if pause_task is None:
                with suppress(ProcessLookupError, *((PermissionError,) if os.name == "nt" else ())):
                    process.terminate()
            try:
                await asyncio.wait_for(process.communicate(), timeout=2)
            except TimeoutError:
                with suppress(ProcessLookupError, *((PermissionError,) if os.name == "nt" else ())):
                    process.kill()
                await process.communicate()


def install_model(source=None, *, progress=False, all_models=False, repair=False):
    command = model_command("models", all_models=all_models)
    label = "Jaro’s local models" if all_models else "Rumble2 Flash"
    if repair:
        command.append("--repair")
    if source is not None:
        command.extend(("--from", str(Path(source).resolve(strict=True))))
    failure = None
    installed = None
    shown_progress = False
    try:
        with subprocess.Popen(command, env=model_environment(), stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=os.name != "nt") as process:
            try:
                for line in process.stdout:
                    event = json.loads(line)
                    if event.get("event") == "ready":
                        installed = event
                    elif event.get("event") == "error":
                        failure = event.get("message")
                    elif event.get("event") == "progress" and progress:
                        fraction = event["completed"] / max(event["total"], 1)
                        print(f"\rPreparing {label}… {fraction:.0%}", end="", file=sys.stderr, flush=True)
                        shown_progress = True
                if process.wait() or not installed or installed.get("ready") is not True:
                    raise RuntimeError(failure or f"Could not install {label}. Retry to resume the download.")
            finally:
                if process.poll() is None:
                    with suppress(ProcessLookupError, *((PermissionError,) if os.name == "nt" else ())):
                        if os.name == "nt":
                            process.terminate()
                        else:
                            os.killpg(process.pid, signal.SIGTERM)
                    try:
                        process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        with suppress(ProcessLookupError, *((PermissionError,) if os.name == "nt" else ())):
                            if os.name == "nt":
                                process.kill()
                            else:
                                os.killpg(process.pid, signal.SIGKILL)
    finally:
        if shown_progress:
            print(file=sys.stderr)
    return {key: installed[key] for key in ("ready", "bytes", "directory")}


def ensure_model(*, allow_prompt):
    status = model_status()
    if status["ready"]:
        return
    if allow_prompt and sys.stdin.isatty() and sys.stderr.isatty():
        size = status["bytes"] / 1_000_000_000
        print(f"Download Rumble2 Flash (up to {size:.1f} GB)? [Y/n] ", end="", file=sys.stderr, flush=True)
        answer = sys.stdin.readline()
        if answer and answer.strip().lower() in ("", "y", "yes"):
            install_model(progress=True)
            return
        if not answer:
            print(file=sys.stderr)
    raise ModelUnavailable()
