"""Read the local path selected in the portable desktop file dialog."""
import asyncio
from contextlib import suppress
import json
import ntpath
import os
from pathlib import Path, PureWindowsPath
import sys

from audio_file import stop_process
from engine_paths import WORKSPACE_ROOT
from session_images import image_for_reveal, stage_image_preview


def file_dialog():
    name = "jaro-save-video.exe" if os.name == "nt" else "jaro-save-video"
    helper = Path(os.environ.get("JARO_SAVE_VIDEO_DIALOG") or WORKSPACE_ROOT / "bin" / name)
    return helper if helper.is_file() else None


async def choose_file(dialog, argument, *arguments):
    process = await asyncio.create_subprocess_exec(
        dialog, argument, *arguments, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        data, _ = await process.communicate()
    finally:
        await stop_process(process)
    if process.returncode:
        raise ValueError("Jaro could not open the desktop file dialog.")
    if data:
        path = Path(os.fsdecode(data) if os.name != "nt" else data.decode("utf-8"))
        if not path.is_absolute():
            raise ValueError("The desktop file dialog returned an invalid path.")
        return path
    return None


async def reveal_folder(folder):
    if os.name == "nt":
        await asyncio.to_thread(os.startfile, folder, "explore")
        return
    if not await _file_manager_command("gio", "open", folder):
        raise OSError("Could not reveal the Annotations folder.")


async def _file_manager_command(*command):
    process = await asyncio.create_subprocess_exec(
        *command, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        async with asyncio.timeout(10):
            return await process.wait() == 0
    finally:
        await stop_process(process)


async def reveal_file(path):
    if os.name == "nt":
        await asyncio.to_thread(reveal_windows_file, path)
        return
    if sys.platform == "darwin":
        if not await _file_manager_command("/usr/bin/open", "-R", path):
            raise OSError("Could not show the file in Finder.")
        return
    if sys.platform == "linux":
        # The desktop file manager selects the item when it implements the standard D-Bus method.
        with suppress(OSError):
            if await _file_manager_command("gdbus", "call", "--session",
                                          "--dest", "org.freedesktop.FileManager1",
                                          "--object-path", "/org/freedesktop/FileManager1",
                                          "--method", "org.freedesktop.FileManager1.ShowItems",
                                          "--timeout", "3", json.dumps([path.as_uri()]), "''"):
                return
    await reveal_folder(path.parent)


async def reveal_session_image(library, key, **selection):
    path, temporary = await asyncio.to_thread(image_for_reveal, library, key, **selection)
    try:
        await reveal_file(path)
    except (OSError, TimeoutError, asyncio.CancelledError):
        if temporary:
            with suppress(OSError):
                path.unlink()
        raise


async def open_image_preview(root, name, data):
    path = await asyncio.to_thread(stage_image_preview, root, name, data)
    try:
        if os.name == "nt":
            await asyncio.to_thread(os.startfile, path)
        else:
            command = ("/usr/bin/open", "-b", "com.apple.Preview") if sys.platform == "darwin" else ("gio", "open")
            process = await asyncio.create_subprocess_exec(*command, path, stdin=asyncio.subprocess.DEVNULL,
                                                           stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            try:
                async with asyncio.timeout(10):
                    if await process.wait():
                        raise OSError("Could not open the image in the system viewer.")
            finally:
                await stop_process(process)
    except (OSError, TimeoutError, asyncio.CancelledError):
        with suppress(OSError):
            path.unlink()
        raise


def reveal_windows_file(path):
    import ctypes
    from ctypes import wintypes

    system_directory = ctypes.create_unicode_buffer(32768)
    system_windows_directory = ctypes.windll.kernel32.GetSystemWindowsDirectoryW
    system_windows_directory.argtypes = (wintypes.LPWSTR, wintypes.UINT)
    system_windows_directory.restype = wintypes.UINT
    length = system_windows_directory(system_directory, len(system_directory))
    root = PureWindowsPath(system_directory.value)
    if not 0 < length < len(system_directory) or not root.is_absolute():
        raise OSError("Could not locate Windows Explorer.")
    os.startfile(str(root / "explorer.exe"), "open", f'/select,"{ntpath.normpath(path)}"')
