"""Write Linux microphone and playback inputs on one recording clock."""

import asyncio
from collections import deque
from contextlib import suppress
from dataclasses import dataclass
import json
import os
import re
from shutil import which

import numpy as np

import meeting_output
from linux_capture import (LinuxRecording, active_playback_sinks, audio_tool_output, default_microphone,
                           default_output_monitor, monitor_receives_playback, pulse_info)
from portable_capture import CaptureError, PortableRecording, SAMPLE_RATE


PACKET_FRAMES = SAMPLE_RATE // 50
CAPTURE_LAG = SAMPLE_RATE // 4
JITTER = SAMPLE_RATE // 8
ROUTE_INTERVAL = 1
PLAYBACK_STALL = 3 * SAMPLE_RATE
PIPEWIRE_STREAM_END = re.compile(rb"(?:stream node [0-9]+ (?:error: [^\n]*|unconnected)\n)+$")


def meeting_monitors(sinks, default, active):
    monitors = {}
    for sink in sinks:
        if not isinstance(sink, dict):
            continue
        name, source = sink.get("name"), sink.get("monitor_source")
        if not isinstance(name, str) or not isinstance(source, str) or source in ("", "n/a", "default"):
            continue
        properties = sink.get("properties")
        monitors[name] = (source, isinstance(properties, dict) and bool(properties.get("device.api")),
                          monitor_receives_playback(sink, active))
    # A virtual effect or combined sink can forward the same signal to hardware.
    hardware = {source: active for source, device_backed, active in monitors.values() if device_backed}
    if hardware or default not in monitors:
        return hardware
    source, _, active = monitors[default]
    return {source: active}


async def list_sinks():
    data = json.loads(await pulse_info("--format=json", "list", "sinks"))
    if not isinstance(data, list):
        raise ValueError("Expected Linux output devices.")
    return [sink for sink in data if isinstance(sink, dict)]


async def playback_outputs():
    default = (await pulse_info("get-default-sink")).strip()
    outputs = []
    for sink in await list_sinks():
        name, monitor = sink.get("name"), sink.get("monitor_source")
        if not isinstance(name, str) or not name or not isinstance(monitor, str) or monitor in ("", "n/a", "default"):
            continue
        label = sink.get("description")
        outputs.append({"id": name, "label": meeting_output.device_label(label) if isinstance(label, str) and label else name,
                        "default": name == default})
    return outputs


async def read_monitors():
    data, default, active = await asyncio.gather(list_sinks(), pulse_info("get-default-sink"), active_playback_sinks())
    return meeting_monitors(data, default.strip(), active)


@dataclass(frozen=True)
class AppStream:
    serial: int


def pipewire_number(value):
    if type(value) is int and value > 0:
        return value
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 20:
        return int(value) or None
    return None


def group_app_streams(graph):
    if not isinstance(graph, list):
        raise ValueError("Expected the PipeWire audio graph.")
    clients = {}
    outputs = []
    for item in graph:
        if not isinstance(item, dict) or not isinstance(info := item.get("info"), dict):
            continue
        props = info.get("props")
        if not isinstance(props, dict):
            continue
        if item.get("type") == "PipeWire:Interface:Client":
            if client := pipewire_number(item.get("id")):
                clients[client] = props
        elif (item.get("type") == "PipeWire:Interface:Node" and info.get("state") == "running"
              and props.get("media.class") == "Stream/Output/Audio"):
            outputs.append(props)

    groups = {}
    for props in outputs:
        serial = pipewire_number(props.get("object.serial"))
        if serial is None:
            continue
        identity = {**clients.get(pipewire_number(props.get("client.id")), {}), **props}
        if pipewire_number(identity.get("application.process.id")) == os.getpid():
            continue
        binary = identity.get("application.process.binary")
        if binary in ("jaro", "Jaro"):
            continue
        name = identity.get("application.name")
        key = next((value for field in ("application.id", "application.process.binary", "application.name")
                    if isinstance(value := identity.get(field), str) and value.strip()), "")
        if not key or len(key) > 4092 or any(mark in key for mark in "\0\r\n"):
            continue
        names, streams = groups.setdefault("app:" + key, (set(), set()))
        if isinstance(name, str) and (label := meeting_output.device_label(name)):
            names.add(label)
        streams.add(serial)

    return {key: (min(names) if names else meeting_output.device_label(key[4:]),
                  tuple(AppStream(serial) for serial in sorted(streams)))
            for key, (names, streams) in groups.items()}


async def playing_apps():
    return group_app_streams(json.loads(await audio_tool_output("pw-dump", "-N")))


async def playback_apps():
    if not which("pw-record") or not which("pw-dump"):
        return None
    apps = await playing_apps()
    return [{"id": key, "label": label, "default": False}
            for key, (label, _) in sorted(apps.items(), key=lambda item: (item[1][0].casefold(), item[0]))]


class Source:
    def __init__(self, name, clock, *, optional=False, start_frame=0, raw_args=()):
        self.name = name
        self.clock = clock
        self.optional = optional
        self.start_frame = start_frame
        self.raw_args = raw_args
        self.packets = deque(maxlen=200)
        self.through = None
        self.last_packet = start_frame
        self.active_since = None
        self.received = False
        self.available = False
        self.failed = isinstance(name, AppStream)
        self.task = asyncio.create_task(self.read())

    def push(self, data, *, end_frame=None):
        samples = np.frombuffer(data, dtype="<i2")
        self.last_packet = self.clock()
        arrived = (self.last_packet if end_frame is None else end_frame) - len(samples)
        # Small dispatch jitter should not insert gaps into adjacent packets.
        # A delayed or restarted stream is placed back on the meeting clock.
        if self.through is not None and abs(arrived - self.through) <= JITTER:
            start = self.through
        else:
            start = max(arrived, self.through or self.start_frame)
        self.through = start + len(samples)
        self.packets.append((start, samples))
        self.received = True
        self.available = True
        self.failed = False

    def stalled(self, now, active):
        if not active:
            self.active_since = None
            return False
        if self.active_since is None:
            self.active_since = now
        return now - max(self.active_since, self.last_packet) >= PLAYBACK_STALL

    def command(self, environment):
        if isinstance(self.name, AppStream):
            # stdout is raw by default before PipeWire 1.4.
            return ("pw-record", *self.raw_args, "--rate", str(SAMPLE_RATE), "--channels", "1",
                    "--format", "s16", "--media-category", "Capture", "--latency", "20ms", "-P",
                    f"{{ node.name = jaro-meeting-app-{self.name.serial} node.dont-move = true "
                    "node.dont-fallback = true node.dont-reconnect = true "
                    f'target.object = "{self.name.serial}" }}', "-")
        # PipeWire can move a Pulse stream when the default input changes or its target disappears.
        properties = environment.get("PULSE_PROP", "")
        environment["PULSE_PROP"] = (properties + " node.dont-move=true node.dont-reconnect=true node.dont-fallback=true").strip()
        helper = environment.get("JARO_LINUX_PULSE_CAPTURE")
        if helper and os.access(helper, os.X_OK):
            return helper, self.name
        # Keep source checkouts usable without building the native helpers.
        return (
            "ffmpeg", "-v", "error", "-nostdin", "-probesize", "32", "-analyzeduration", "0",
            "-f", "pulse", "-sample_rate", str(SAMPLE_RATE), "-channels", "1",
            "-fragment_size", str(PACKET_FRAMES * 2), "-i", self.name, "-flush_packets", "1",
            "-f", "s16le", "pipe:1",
        )

    async def read_legacy_pipewire(self, reader):
        # Older pw-record writes stream-disconnect messages to the raw audio pipe.
        # Keep one packet in reserve so a final message can straddle two reads.
        packet_bytes = PACKET_FRAMES * 2
        pending = b""
        at = None
        while True:
            try:
                block = await reader.readexactly(packet_bytes)
            except asyncio.IncompleteReadError as error:
                tail = pending + error.partial
                if message := PIPEWIRE_STREAM_END.search(tail):
                    tail = tail[:message.start()]
                tail = tail[:len(tail) // 2 * 2]
                if tail:
                    end_frame = self.clock() if at is None else at + (len(tail) - len(pending)) // 2
                    self.push(tail, end_frame=end_frame)
                return
            if pending:
                self.push(pending, end_frame=at)
            pending, at = block, self.clock()

    async def read(self):
        environment = os.environ.copy()
        command = self.command(environment)
        delay = 0.5
        while True:
            process = None
            self.through = None
            try:
                process = await asyncio.create_subprocess_exec(
                    *command,
                    stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                    env=environment,
                )
                if isinstance(self.name, AppStream) and not self.raw_args:
                    await self.read_legacy_pipewire(process.stdout)
                    self.failed = True
                    return
                while True:
                    read = process.stdout.readexactly(PACKET_FRAMES * 2)
                    data = await (read if self.optional else asyncio.wait_for(read, timeout=3))
                    self.push(data)
                    delay = 0.5
            except (OSError, EOFError, TimeoutError):
                self.failed = True
            finally:
                self.available = False
                if process is not None:
                    if process.returncode is None:
                        with suppress(ProcessLookupError):
                            process.kill()
                    await process.wait()
            # Revalidate app membership before trying again. A new PipeWire
            # server can reuse serials from the old graph.
            if isinstance(self.name, AppStream):
                return
            await asyncio.sleep(delay)
            delay = min(delay * 2, 5)

    def add(self, target, start):
        end = start + len(target)
        while self.packets:
            at, samples = self.packets[0]
            last = at + len(samples)
            if at >= end:
                break
            left, right = max(start, at), min(end, last)
            if left < right:
                target[left - start:right - start] += samples[left - at:right - at]
            if last > end:
                break
            self.packets.popleft()


class LinuxDualRecording(PortableRecording):
    def __init__(self, key, path, mode, **kwargs):
        super().__init__(key, path, mode, **kwargs)
        self.mic = None
        self.next_mic = None
        self.outputs = {}
        self.retired_outputs = []
        self.end_frame = None
        self.pipewire_raw = None

    @property
    def unavailable(self):
        missing = set()
        if self.mic is None or not self.mic.available:
            missing.add("mic")
        # An idle monitor may deliver no packets until an app plays audio.
        if all(source.failed for source in self.outputs.values()):
            missing.add("system")
        return missing

    def clock(self):
        return round((asyncio.get_running_loop().time() - self.epoch) * SAMPLE_RATE)

    async def spawn(self):
        self.epoch = asyncio.get_running_loop().time()

    async def playback_sources(self):
        monitor, active = await default_output_monitor()
        return {monitor: active}

    async def select_microphone(self, name):
        if self.next_mic and self.next_mic.name != name:
            previous, self.next_mic = self.next_mic, None
            await self.close_sources((previous,))
        if self.mic is None:
            self.mic = Source(name, self.clock)
        elif self.mic.name != name and self.next_mic is None:
            if self.mic.received:
                self.next_mic = Source(name, self.clock)
            else:
                # A stream that has never delivered a packet cannot start the writer.
                previous, self.mic = self.mic, Source(name, self.clock)
                await self.close_sources((previous,))

    async def select_playback(self, monitors):
        cutover = self.clock()
        outgoing = [self.outputs.pop(name) for name, source in tuple(self.outputs.items())
                    if name not in monitors or (isinstance(name, AppStream) and source.task.done())
                    or source.stalled(cutover, monitors[name])]
        # Drain audio from the previous route up to the same frame where additions can start.
        self.retired_outputs.extend((source, cutover) for source in outgoing if source.packets)
        for name in monitors:
            if name not in self.outputs:
                self.outputs[name] = Source(name, self.clock, optional=True, start_frame=cutover,
                                            raw_args=self.pipewire_raw or ())
        await self.close_sources(outgoing)

    def mix_playback(self, target, start):
        for source in self.outputs.values():
            source.add(target, start)
        end = start + len(target)
        remaining = []
        for source, cutover in self.retired_outputs:
            if cutover > start:
                source.add(target[:cutover - start], start)
                if cutover > end and source.packets:
                    remaining.append((source, cutover))
        self.retired_outputs = remaining

    async def watch_route(self, discover, select):
        while self.end_frame is None:
            try:
                devices = await discover()
            except (CaptureError, ValueError):
                pass
            else:
                await select(devices)
            await asyncio.sleep(ROUTE_INTERVAL)

    async def watch_routes(self):
        # A slow lookup on either route must not delay starting the other.
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(self.watch_route(default_microphone, self.select_microphone))
            tasks.create_task(self.watch_route(self.playback_sources, self.select_playback))

    @staticmethod
    async def close_sources(sources):
        tasks = [source.task for source in sources]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def capture_blocks(self, block_bytes, frame_bytes):
        watcher = asyncio.create_task(self.watch_routes())
        try:
            # A monitor can stay silent until playback begins. Either source
            # can start the recording once it delivers audio.
            while not ((self.mic and self.mic.received) or
                       any(source.received for source in self.outputs.values())):
                if self.end_frame is not None:
                    return
                await asyncio.sleep(0.02)
            frames = block_bytes // frame_bytes
            written = 0
            limit = self.seconds * SAMPLE_RATE
            while written < limit:
                if self.end_frame is not None:
                    limit = min(limit, self.end_frame)
                count = min(frames, limit - written)
                if self.clock() - CAPTURE_LAG < written + count:
                    await asyncio.sleep(0.02)
                    continue
                system = np.zeros(count, dtype=np.int32)
                self.mix_playback(system, written)
                mic = np.zeros(count, dtype=np.int32)
                candidate = self.next_mic
                # Keep the previous stream until the replacement can fill a block on this clock.
                if (candidate and candidate.available and candidate.packets
                        and candidate.packets[0][0] <= written and candidate.through >= written + count):
                    previous, self.mic, self.next_mic = self.mic, candidate, None
                    await self.close_sources((previous,))
                if self.mic:
                    self.mic.add(mic, written)
                interleaved = np.empty((count, 2), dtype="<i2")
                interleaved[:, 0] = mic
                interleaved[:, 1] = np.clip(system, -32768, 32767)
                written += count
                if count:
                    yield interleaved.tobytes()
        finally:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
            await self.close_sources([source for source in [self.mic, self.next_mic, *self.outputs.values()] if source])
            self.retired_outputs.clear()

    async def stop(self):
        if not self.worker:
            return
        if self.end_frame is None:
            self.end_frame = self.clock()
        await self.worker


class LinuxMeetingRecording(LinuxDualRecording):
    meeting_output_settings = None
    output_choice = meeting_output.DEFAULT

    @property
    def unavailable(self):
        missing = super().unavailable
        enabled, scope, _ = self.output_choice
        # A selected app may have no playback stream until it plays again.
        if enabled and scope.startswith("app:") and not self.outputs:
            missing.discard("system")
        return missing

    async def playback_sources(self):
        was_scoped, previous, _ = self.output_choice
        if self.meeting_output_settings:
            with suppress(OSError, ValueError):
                self.output_choice = meeting_output.read(self.meeting_output_settings, fallback=self.output_choice)
        enabled, device, _ = self.output_choice
        scope = device if enabled else ""
        # Retire the old route even if the new scope's inventory is unreadable.
        if self.outputs and scope != (previous if was_scoped else ""):
            await self.select_playback({})
        # A failed lookup leaves running routes alone. A successful empty
        # lookup confirms absence and lets the writer use silence.
        if scope.startswith("app:"):
            selected = (await playing_apps()).get(scope)
            if not selected:
                return {}
            if self.pipewire_raw is None:
                help_text = await audio_tool_output("pw-record", "--help", include_stderr=True,
                                                    env={**os.environ, "LC_ALL": "C"})
                self.pipewire_raw = ("--raw",) if "--raw" in help_text else ()
            return dict.fromkeys(selected[1], True)
        if scope:
            sinks, active = await asyncio.gather(list_sinks(), active_playback_sinks())
            return {sink["monitor_source"]: monitor_receives_playback(sink, active) for sink in sinks
                    if sink.get("name") == scope and isinstance(sink.get("monitor_source"), str)
                    and sink["monitor_source"] not in ("", "n/a", "default")}
        try:
            return await read_monitors()
        except (CaptureError, ValueError):
            if self.outputs:
                raise
            return await super().playback_sources()


def linux_recording(key, path, mode, **options):
    recorder = LinuxDualRecording if mode == "both" else LinuxRecording
    return recorder(key, path, mode, **options)
