"""The portable desktop's per-library ownership lock."""

from contextlib import contextmanager, suppress
import errno
import os
import stat
import tempfile
import time


def replace_private(path, value):
    fd, temporary = tempfile.mkstemp(prefix=".new-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(value)
        os.replace(temporary, path)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(temporary)


def read_private(path, size):
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(fd, "rb") as file:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("Invalid desktop activation record.")
        return file.read(size + 1)


def allow_foreground(pid_file):
    import ctypes
    from ctypes import wintypes

    try:
        value = read_private(pid_file, 10)
        if not value.isdigit() or not 0 < (pid := int(value)) < 0xFFFFFFFF:
            return False
        allow = ctypes.WinDLL("user32").AllowSetForegroundWindow
        allow.argtypes = [wintypes.DWORD]
        allow.restype = wintypes.BOOL
        return bool(allow(pid))
    except OSError:
        return False


@contextmanager
def desktop_lock(root, *, create=False):
    folder = root / ".desktop-instance"
    if create:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        folder.mkdir(mode=0o700, exist_ok=True)
    try:
        info = folder.lstat()
        if (folder.is_symlink() or folder.is_junction() or not stat.S_ISDIR(info.st_mode)
                or (os.name != "nt" and (info.st_uid != os.getuid() or info.st_mode & 0o077))):
            raise OSError("Jaro could not use its private desktop instance directory.")
        flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        if create:
            flags |= os.O_CREAT
        lock = os.open(folder / "lock", flags, 0o600)
    except FileNotFoundError:
        if create:
            raise
        yield None
        return
    try:
        if not stat.S_ISREG(os.fstat(lock).st_mode):
            raise OSError("Invalid desktop instance lock.")
        yield lock
    finally:
        os.close(lock)


def try_desktop_lock(fd):
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        from msvcrt import get_osfhandle

        lock = ctypes.WinDLL("kernel32", use_last_error=True).LockFile
        lock.argtypes = [wintypes.HANDLE, *([wintypes.DWORD] * 4)]
        lock.restype = wintypes.BOOL
        if lock(get_osfhandle(fd), 0, 0, 1, 0):
            return True
        error = ctypes.get_last_error()
        if error == 33:  # ERROR_LOCK_VIOLATION
            return False
        raise ctypes.WinError(error)

    import fcntl

    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as error:
        if error.errno not in (errno.EACCES, errno.EAGAIN):
            raise
        return False
    return True


def unlock_desktop(fd):
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        from msvcrt import get_osfhandle

        unlock = ctypes.WinDLL("kernel32", use_last_error=True).UnlockFile
        unlock.argtypes = [wintypes.HANDLE, *([wintypes.DWORD] * 4)]
        unlock.restype = wintypes.BOOL
        if not unlock(get_osfhandle(fd), 0, 0, 1, 0):
            raise ctypes.WinError(ctypes.get_last_error())


def wait_for_desktop_release(root, timeout=20):
    deadline = time.monotonic() + timeout
    with desktop_lock(root) as lock:
        while lock is not None and not try_desktop_lock(lock):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(.1, remaining))
        if lock is not None:
            unlock_desktop(lock)
    return True
