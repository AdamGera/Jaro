"""Locations shared by source runs and the packaged engine."""
import ctypes
import os
from pathlib import Path
import sys
import tempfile

ENGINE_ROOT = Path(__file__).resolve().parent
# The signed bundle includes engine files but omits the checkout manifest.
WORKSPACE_ROOT = ENGINE_ROOT.parent if (ENGINE_ROOT.parent / "pyproject.toml").is_file() else ENGINE_ROOT
_TEMP_ENV_KEYS = ("TMPDIR", "TEMP", "TMP")
_CS_DARWIN_USER_TEMP_DIR = 65537


def darwin_user_temp_dir():
    if sys.platform != "darwin":
        return None
    try:
        libc = ctypes.CDLL(None)
        libc.confstr.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_size_t]
        libc.confstr.restype = ctypes.c_size_t
        size = libc.confstr(_CS_DARWIN_USER_TEMP_DIR, None, 0)
        if not size:
            return None
        buffer = ctypes.create_string_buffer(size)
        if libc.confstr(_CS_DARWIN_USER_TEMP_DIR, buffer, size):
            path = os.fsdecode(buffer.value)
            if path and os.path.isdir(path):
                return path
    except OSError:
        pass
    return None


def windows_user_temp_dir():
    if os.name != "nt":
        return None
    base = os.environ.get("LOCALAPPDATA")
    candidate = os.path.join(base, "Temp") if base else os.path.join(os.path.expanduser("~"), "AppData", "Local", "Temp")
    return candidate if os.path.isdir(candidate) else None


def daemon_temp_env(env):
    """Ensure a detached background engine does not inherit a dead or ephemeral TMPDIR."""
    updated = dict(env)
    for key in _TEMP_ENV_KEYS:
        value = updated.get(key)
        if value is not None and (not value or not os.path.isdir(value)):
            updated.pop(key, None)
    if sys.platform == "darwin" and "RUMBLE_DATA_DIR" not in updated:
        if system_temp := darwin_user_temp_dir():
            updated["TMPDIR"] = system_temp
            updated.pop("TEMP", None)
            updated.pop("TMP", None)
    elif os.name == "nt" and not updated.get("TEMP") and not updated.get("TMP"):
        if win_temp := windows_user_temp_dir():
            updated["TEMP"] = win_temp
            updated["TMP"] = win_temp
    return updated


def sanitize_tempdir(*, prefer_system=False):
    """Drop dead temp env vars and reset Python's cached tempdir if it vanished."""
    for key in _TEMP_ENV_KEYS:
        value = os.environ.get(key)
        if value is not None and (not value or not os.path.isdir(value)):
            os.environ.pop(key, None)
    if prefer_system:
        if system_temp := darwin_user_temp_dir():
            os.environ["TMPDIR"] = system_temp
            os.environ.pop("TEMP", None)
            os.environ.pop("TMP", None)
        elif win_temp := windows_user_temp_dir():
            os.environ["TEMP"] = win_temp
            os.environ["TMP"] = win_temp
            os.environ.pop("TMPDIR", None)
        else:
            for key in _TEMP_ENV_KEYS:
                os.environ.pop(key, None)
    elif sys.platform == "darwin" and not os.environ.get("TMPDIR"):
        if system_temp := darwin_user_temp_dir():
            os.environ["TMPDIR"] = system_temp
    elif os.name == "nt" and not os.environ.get("TEMP") and not os.environ.get("TMP"):
        if win_temp := windows_user_temp_dir():
            os.environ["TEMP"] = win_temp
            os.environ["TMP"] = win_temp
    cached = tempfile.tempdir
    if prefer_system or (cached is not None and not os.path.isdir(cached)):
        tempfile.tempdir = None
    return tempfile.gettempdir()


def temporary_directory(*, prefix=None, suffix=None, dir=None):
    """Create a TemporaryDirectory even if an inherited TMPDIR disappeared after startup."""
    if dir is not None:
        return tempfile.TemporaryDirectory(suffix=suffix, prefix=prefix, dir=dir)
    if (tempfile.tempdir is not None and not os.path.isdir(tempfile.tempdir)) or any(
        (value := os.environ.get(key)) is not None and (not value or not os.path.isdir(value))
        for key in _TEMP_ENV_KEYS
    ):
        sanitize_tempdir()
    try:
        return tempfile.TemporaryDirectory(suffix=suffix, prefix=prefix)
    except (FileNotFoundError, NotADirectoryError, PermissionError):
        sanitize_tempdir(prefer_system=True)
        return tempfile.TemporaryDirectory(suffix=suffix, prefix=prefix)


def library_path():
    if configured := os.environ.get("RUMBLE_DATA_DIR"):
        return Path(configured).expanduser().resolve()
    if sys.platform == "darwin":
        return (Path.home() / "Library/Application Support/Rumble").resolve()
    if os.name == "nt":
        default = Path.home() / "AppData/Local"
        base = Path(os.environ.get("LOCALAPPDATA", default))
        return ((base if base.is_absolute() else default) / "Jaro").resolve()
    default = Path.home() / ".local/share"
    base = Path(os.environ.get("XDG_DATA_HOME", default))
    return ((base if base.is_absolute() else default) / "jaro").resolve()
