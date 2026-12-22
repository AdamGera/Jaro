"""Start the portable Jaro engine and open it in the Native SDK host."""
import argparse
from contextlib import suppress
from http.client import HTTPConnection
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
# The Windows embedded runtime does not put the script directory on sys.path.
sys.path[:0] = [str(HERE), str(ROOT / "engine")]

from sdk_embedded import owned_service, verify_service
from engine_paths import library_path
from linux_direct import APP_ID, STARTUP_ENV, STARTUP_RECEIPT, WINDOW_REQUEST, WINDOW_STARTUP_SECONDS, WORKSPACE_CONNECTED
from desktop_instance import STARTUP_VARIABLES, claim_desktop, startup_environment
from desktop_owner import read_private, replace_private


def desktop_argument(value):
    value = str(value)
    if any(ord(character) < 32 for character in value):
        raise ValueError("The Jaro desktop launcher path contains an unsupported control character.")
    # Exec quoting is applied after Desktop Entry string escapes have been read.
    escaped = "".join("\\" + character if character in '\\$"\x60' else character for character in value)
    return '"' + escaped.replace("\\", "\\\\").replace("%", "%%") + '"'


def ensure_wayland_desktop_entry(host):
    if sys.platform != "linux" or not (
        os.environ.get("WAYLAND_DISPLAY") or os.environ.get("XDG_SESSION_TYPE", "").lower() == "wayland"
    ):
        return
    default = Path.home() / ".local/share"
    data = Path(os.environ.get("XDG_DATA_HOME", default))
    applications = (data if data.is_absolute() else default) / "applications"
    applications.mkdir(parents=True, exist_ok=True)
    command = " ".join(map(desktop_argument, (sys.executable, Path(__file__).resolve(), host)))
    entries = {f"{APP_ID}.desktop": ""}
    if kde_desktop():
        entries[APP_ID] = "NoDisplay=true\n"
    for name, options in entries.items():
        with suppress(FileExistsError):
            with (applications / name).open("x", encoding="utf-8") as file:
                file.write("[Desktop Entry]\nType=Application\nName=Jaro\nComment=Local recordings and dictation\n"
                           f"Exec={command}\nTerminal=false\nStartupNotify=true\nStartupWMClass={APP_ID}\n{options}")


def kde_desktop():
    return "kde" in os.environ.get("XDG_CURRENT_DESKTOP", "").lower().split(":")


def start_windows_update(staging):
    command = [sys.executable, "-B", "-X", "utf8", ROOT / "engine/portable_update.py", staging, str(os.getppid())]
    flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    streams = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        subprocess.Popen(command, creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB, **streams)
    except PermissionError:
        # The probe's job would kill a worker that inherits it when Jaro exits.
        if os.environ.get("JARO_UPDATE_PROBE") == "1":
            raise
        subprocess.Popen(command, creationflags=flags, **streams)


def open_workspace(host, *, installed=False, background=False):
    with claim_desktop(library_path()) as instance:
        if not instance.primary:
            if not background:
                instance.activate()
            return 0
        return run_owned_workspace(instance, host, installed=installed, background=background)


def run_owned_workspace(instance, host, *, installed, background):
    if not installed:
        try:
            ensure_wayland_desktop_entry(host)
        except (OSError, ValueError) as error:
            print(f"Could not register the Jaro desktop launcher: {error}", file=sys.stderr)
    command = [sys.executable, "-B", "-X", "utf8", str(ROOT / "engine/server.py"), "--portable-workspace"]
    environment = dict(os.environ)
    environment.pop("JARO_PORTABLE_RELEASE", None)
    can_stage = False
    direct = None
    metadata = ROOT / "portable-release.json"
    if installed and metadata.is_file():
        environment["JARO_PORTABLE_RELEASE"] = metadata.read_text(encoding="ascii")
        if os.name == "nt":
            from portable_login import installed_launcher

            can_stage = installed_launcher(ROOT) is not None
        elif sys.platform == "linux":
            from linux_direct import ensure_kde_shortcuts_entry, managed_root

            direct = managed_root(ROOT)
            if direct:
                can_stage = True
                if kde_desktop():
                    try:
                        ensure_kde_shortcuts_entry(direct)
                    except (OSError, ValueError) as error:
                        print(f"Could not register the KDE shortcut launcher: {error}", file=sys.stderr)
    if os.name == "nt":
        environment["JARO_WINDOWS_CAPTURE"] = str(host.with_name("jaro-capture.exe"))
        environment["JARO_WINDOWS_DICTATION"] = str(host.with_name("jaro-dictation.exe"))
        environment["JARO_WINDOWS_SCREEN"] = str(host.with_name("jaro-screen.exe"))
        environment["JARO_DICTATION_INDICATOR"] = str(host.with_name("jaro-indicator.exe"))
        environment["JARO_DICTATION_AUDIO"] = str(host.with_name("jaro-audio-control.exe"))
        environment["JARO_CALL_SURFACE"] = str(host.with_name("jaro-call-surface.exe"))
        environment["JARO_TRAY_HELPER"] = str(host.with_name("jaro-tray.exe"))
        environment["JARO_SAVE_VIDEO_DIALOG"] = str(host.with_name("jaro-save-video.exe"))
    elif sys.platform == "linux":
        environment["JARO_LINUX_PULSE_CAPTURE"] = str(host.with_name("jaro-pulse-capture"))
        environment["JARO_SAVE_VIDEO_DIALOG"] = str(host.with_name("jaro-save-video"))
        environment["JARO_LINUX_PEN"] = str(host.with_name("jaro-pen"))
        environment["JARO_AIRPODS"] = str(host.with_name("jaro-airpods"))
        environment["JARO_COMPOSITOR_KEYS"] = str(host.with_name("jaro-compositor-keys"))
        environment["JARO_WAYLAND_FOCUS"] = str(host.with_name("jaro-focused-window"))
        environment["JARO_WAYLAND_CLIPBOARD"] = str(host.with_name("jaro-wayland-clipboard"))
        environment["JARO_DICTATION_INDICATOR"] = str(host.with_name("jaro-indicator"))
        environment["JARO_CALL_SURFACE"] = str(host.with_name("jaro-call-surface"))
    while True:
        environment.pop("JARO_UPDATE_STAGING", None)
        staging = None
        if can_stage:
            try:
                staging = Path(tempfile.mkdtemp(prefix="jaro-update-")).resolve()
                environment["JARO_UPDATE_STAGING"] = str(staging)
            except OSError as error:
                print(f"Could not prepare Jaro update staging: {error}", file=sys.stderr)
                environment["JARO_UPDATE_ERROR"] = "1"
        scheduled = False
        try:
            result = run_workspace(instance, host, command, environment, background=background)
            if not staging or not (staging / "restart.json").is_file():
                return result
            if result:
                if STARTUP_ENV in environment:
                    return result  # Let the update supervisor observe the probe's failure.
                print("Could not close Jaro cleanly for an update.", file=sys.stderr)
            else:
                try:
                    if direct:
                        subprocess.Popen([direct / "manager.py", "apply", staging], start_new_session=True,
                                         stdin=subprocess.DEVNULL)
                    else:
                        start_windows_update(staging)
                except OSError as error:
                    print(f"Could not start the Jaro updater: {error}", file=sys.stderr)
                else:
                    scheduled = True
                    return 0
            # Keep this installation and its desktop lock while reopening.
            environment["JARO_UPDATE_ERROR"] = "1"
            environment.pop(STARTUP_ENV, None)
            background = False
        finally:
            if staging and not scheduled:
                shutil.rmtree(staging, ignore_errors=True)


def run_workspace(instance, host, command, environment, *, background):
    update_startup = None if background else update_startup_folder(environment)
    with tempfile.TemporaryDirectory(prefix="jaro-tray-") as directory:
        tray = Path(directory)
        environment["JARO_DESKTOP_TRAY"] = str(tray)

        def confirm_startup():
            if not confirm_update_startup(update_startup, tray):
                return False
            environment.pop(STARTUP_ENV, None)
            return True

        with owned_service(command, stderr=None, env=environment) as (record, engine):
            result = run_desktop(instance, host, record, engine, tray, background=background,
                                 confirm_startup=confirm_startup if update_startup is not None else None)
        return result or engine.returncode


def take_open(instance, tray, *, window_available=False):
    activation = instance.take_activation()
    if activation is not None:
        return activation
    claimed = tray / (WINDOW_REQUEST + ".received")
    try:
        (tray / WINDOW_REQUEST).replace(claimed)
    except FileNotFoundError:
        pass
    else:
        try:
            action = read_private(claimed, 4)
        finally:
            claimed.unlink(missing_ok=True)
        if action == b"show":
            return b""
        if action == b"hide" and window_available:
            return b"\0\0"  # The command tag is removed before forwarding to the host.
    try:
        (tray / "open").unlink()
    except FileNotFoundError:
        return None
    return b""


def update_startup_folder(environment):
    if not (value := environment.get(STARTUP_ENV)):
        return None
    folder = Path(value)
    if (not folder.is_absolute() or folder.parent.resolve() != Path(tempfile.gettempdir()).resolve()
            or not folder.name.startswith("jaro-update-") or not folder.is_dir() or folder.is_symlink()):
        raise ValueError("Invalid Jaro update startup folder.")
    return folder


def run_desktop(instance, host, record, engine, tray, *, background, confirm_startup=None):
    connection = HTTPConnection("127.0.0.1", record["port"], timeout=3)
    try:
        verify_service(connection, record)
    finally:
        connection.close()
    key = record.get("workspaceDesktopKey")
    if not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{64}", key):
        raise RuntimeError("Jaro’s workspace did not return a valid connection key.")
    base = {**os.environ, "JARO_WORKSPACE_PORT": str(record["port"]), "JARO_WORKSPACE_KEY": key}
    base.pop(STARTUP_ENV, None)
    result = 0
    activation = None
    if background:
        while (activation := take_open(instance, tray)) is None:
            try:
                return engine.wait(timeout=0.2)
            except subprocess.TimeoutExpired:
                continue
    while engine.poll() is None:
        closed = tray / "workspace-closed"
        closed.unlink(missing_ok=True)
        environment = dict(base)
        if activation is not None:
            for name in STARTUP_VARIABLES:
                environment.pop(name, None)
            environment.update(startup_environment(activation))
        result = run_window(instance, host, engine, tray, environment, confirm_startup=confirm_startup)
        confirm_startup = None
        if result != 0 or engine.poll() is not None:
            return result
        closed.touch()
        while (activation := take_open(instance, tray)) is None:
            try:
                return engine.wait(timeout=0.2)
            except subprocess.TimeoutExpired:
                continue
    return engine.returncode


def confirm_update_startup(folder, tray):
    if not (tray / WORKSPACE_CONNECTED).is_file():
        return False
    replace_private(folder / STARTUP_RECEIPT, b"ready\n")
    return True


def run_window(instance, host, engine, tray, environment, *, confirm_startup=None):
    if sys.platform == "win32":
        # The default WebView2 profile follows the versioned executable path.
        # Keep workspace drafts and preferences with this library across updates.
        environment = environment.copy()
        environment.setdefault("WEBVIEW2_USER_DATA_FOLDER", str(library_path() / ".webview2"))
    startup_deadline = time.monotonic() + WINDOW_STARTUP_SECONDS if confirm_startup is not None else None
    with subprocess.Popen([host], stdin=subprocess.PIPE, bufsize=0, env=environment) as window:
        try:
            with suppress(OSError):
                instance.set_window(window.pid)
                replace_private(tray / "window-pid", str(window.pid).encode("ascii"))
            try:
                os.set_blocking(window.stdin.fileno(), False)
                forwarding = True
            except OSError:
                forwarding = False
            pending = b""
            while engine.poll() is None:
                if confirm_startup is not None and window.poll() is None:
                    if confirm_startup():
                        confirm_startup = None
                    elif time.monotonic() >= startup_deadline:
                        return 1
                if forwarding and not pending and (activation := take_open(instance, tray, window_available=True)) is not None:
                    pending = activation[1:] + b"\n"
                if pending:
                    with suppress(OSError):
                        pending = pending[window.stdin.write(pending) or 0:]
                try:
                    result = window.wait(timeout=0.2)
                except subprocess.TimeoutExpired:
                    continue
                if result == 0 and confirm_startup is not None and not confirm_startup():
                    return 1
                return result
            return 1 if confirm_startup is not None else engine.returncode
        finally:
            with suppress(OSError):
                (tray / "window-pid").unlink(missing_ok=True)
                instance.pid.unlink(missing_ok=True)
            if window.poll() is None:
                window.terminate()
                try:
                    window.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    window.kill()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--installed", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--background", action="store_true", help="Start the engine and wait for a request to open the workspace.")
    parser.add_argument("host", type=Path, help="Path to the built Jaro Native SDK executable.")
    args = parser.parse_args()
    if sys.platform == "linux" and STARTUP_ENV in os.environ:
        signal.signal(signal.SIGTERM, exit_update_probe)
    try:
        return open_workspace(args.host.resolve(strict=True), installed=args.installed, background=args.background)
    except (OSError, RuntimeError, ValueError) as error:
        parser.exit(1, f"{error}\n")


def exit_update_probe(_signal, _frame):
    # Unwind the workspace and engine owners when the updater cancels a probe.
    raise SystemExit(1)


if __name__ == "__main__":
    raise SystemExit(main())
