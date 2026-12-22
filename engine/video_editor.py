"""Desktop media editor. Paths come from the library and native choosers only."""
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys

from pydantic import BaseModel, ConfigDict, Field, model_validator

from audio_file import stop_process
from engine_paths import WORKSPACE_ROOT


class VideoEdits(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    volume: int = Field(default=100, ge=0, le=200)
    mic: int = Field(default=100, ge=0, le=200)
    system: int = Field(default=100, ge=0, le=200)
    zoom: int = Field(default=100, ge=100, le=400)
    x: int = Field(default=50, ge=0, le=100)
    y: int = Field(default=50, ge=0, le=100)
    saturation: int = Field(default=100, ge=0, le=200)
    brightness: int = Field(default=0, ge=-50, le=50)
    maskX: int = Field(default=0, ge=0, le=100)
    maskY: int = Field(default=0, ge=0, le=100)
    maskWidth: int = Field(default=0, ge=0, le=100)
    maskHeight: int = Field(default=0, ge=0, le=100)
    maskStart: int = Field(default=0, ge=0, le=10_802_000)
    maskEnd: int = Field(default=0, ge=0, le=10_802_000)
    recordedCamera: int = Field(default=0, ge=0, le=1)
    corner: int = Field(default=0, ge=0, le=4)
    size: int = Field(default=25, ge=10, le=50)

    layers: list[list[int]] = Field(default_factory=list, max_length=12)

    @model_validator(mode="after")
    def mask_bounds(self):
        if self.maskX + self.maskWidth > 100 or self.maskY + self.maskHeight > 100:
            raise ValueError("Keep the mask inside the video.")
        for layer in self.layers:
            if len(layer) != 7:
                raise ValueError("Invalid video effect.")
            x, y, w, h, a, b, style = layer
            if not (0 <= x < x + w <= 100 and 0 <= y < y + h <= 100
                    and 0 <= a < b <= 10_802_000 and style in (0, 1)):
                raise ValueError("Invalid video effect.")
        return self

    def arguments(self, start, end):
        if self.maskWidth and not (self.maskHeight and start <= self.maskStart < self.maskEnd <= end):
            raise ValueError("Keep the mask inside the clip.")
        if any(layer[4] < start or layer[5] > end for layer in self.layers):
            raise ValueError("Keep all effects inside the clip.")
        return tuple(map(str, (start, end, self.volume, self.mic, self.system, self.zoom, self.x, self.y,
                               self.saturation, self.brightness, self.maskX, self.maskY, self.maskWidth,
                               self.maskHeight, self.maskStart, self.maskEnd, self.corner, self.size))) + tuple(
            ",".join(map(str, layer)) for layer in self.layers)


def executable():
    if sys.platform == "darwin" and os.environ.get("JARD_EMBEDDED_HELPER"):
        return Path(os.environ["JARD_EMBEDDED_HELPER"]).with_name("jaro-video")
    return WORKSPACE_ROOT / "bin" / ("jaro-video.exe" if os.name == "nt" else "jaro-video")


async def worker(program, *args, timeout):
    if not program.is_file():
        raise ValueError("The video editor is unavailable in this build.")
    child = await asyncio.create_subprocess_exec(
        program, *args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    try:
        async with asyncio.timeout(timeout):
            data, _ = await child.communicate()
        return data if child.returncode == 0 else None
    except TimeoutError as error:
        raise ValueError("Video processing timed out. Try a shorter selection.") from error
    finally:
        await stop_process(child)


async def capabilities(source):
    data = await worker(executable(), source, timeout=10)
    if not data:
        raise ValueError("Could not read the video tracks.")
    return json.loads(data)


async def render(source, target, start, end, edits, camera=None, *, helpers=None):
    if camera is not None and (not camera.is_absolute() or not camera.is_file() or camera.suffix.lower() not in (".mp4", ".mov", ".m4v")):
        raise ValueError("Choose a local MP4 or MOV camera video.")
    program = helpers / "jaro-video" if helpers else executable()
    if helpers:
        encoders = ["h264_videotoolbox"]
    elif os.name == "nt":
        from screen_draft import windows_h264_encoder
        encoders = [await asyncio.to_thread(windows_h264_encoder), await asyncio.to_thread(windows_h264_encoder, True)]
    else:
        from screen_draft import linux_h264_encoder
        encoders = [await asyncio.to_thread(linux_h264_encoder)]
    if target.exists():
        raise ValueError("Choose a new export file.")
    for encoder in dict.fromkeys(encoders):
        if not encoder:
            continue
        overlay = "@recorded" if edits.recordedCamera else camera or "-"
        result = await worker(program, source, target, encoder, overlay, *edits.arguments(start, end), timeout=3600)
        if result is not None and target.is_file() and target.stat().st_size:
            return
        target.unlink(missing_ok=True)
    raise ValueError("Could not export the video. Check the clip range, camera duration and available storage.")
