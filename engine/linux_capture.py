"""Capture Linux audio through the local Pulse server."""
import asyncio
from contextlib import suppress
import hashlib
import json
import re
import os
from pathlib import Path

from portable_capture import CaptureError, FRAME_BYTES, SAMPLE_RATE, VOICE_FRAME, PortableRecording


async def pulse_info(*arguments):
    return await audio_tool_output("pactl", *arguments)


async def audio_tool_output(*command, env=None, include_stderr=False):
    try:
        process = await asyncio.create_subprocess_exec(
            *command, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT if include_stderr else asyncio.subprocess.DEVNULL, env=env,
        )
        try:
            output, _ = await asyncio.wait_for(process.communicate(), 2)
        finally:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
        if process.returncode == 0:
            return output.decode()
    except (OSError, TimeoutError, UnicodeError):
        pass
    raise CaptureError("Jaro could not reach the Linux audio service.")


async def default_device(kind):
    name = (await pulse_info(f"get-default-{kind}")).strip()
    try:
        devices = json.loads(await pulse_info("--format=json", "list", kind + "s"))
    except ValueError:
        return None
    if not name or not isinstance(devices, list):
        return None
    return next((item for item in devices if isinstance(item, dict) and item.get("name") == name), None)


def microphone_source(source):
    name = source.get("name") if isinstance(source, dict) else None
    return (isinstance(name, str) and bool(name) and not name.endswith(".monitor")
            and (source.get("properties") or {}).get("device.class") != "monitor"
            and source.get("monitor_of_sink") in (None, "n/a", 4294967295))


async def microphone_sources():
    try:
        sources = json.loads(await pulse_info("--format=json", "list", "sources"))
        if not isinstance(sources, list):
            raise ValueError("Expected a list of Pulse sources.")
        return [source for source in sources if microphone_source(source)]
    except (ValueError, AttributeError):
        raise CaptureError("Jaro could not read the available microphones.") from None


async def microphone_inputs():
    sources = await microphone_sources()
    try:
        default = (await pulse_info("get-default-source")).strip()
    except CaptureError:
        default = ""
    return [{"id": source["name"], "label": source.get("description") or source["name"],
             "default": source["name"] == default} for source in sources]


DIRECT_PREFIX = "jaro-airpods:"
AAP_UUID = "74ec2172-0bad-4d01-8f77-997b2be0722a"
BEATS_PRODUCTS = {0x2003, 0x2005, 0x2006, 0x2009, 0x200B, 0x200C, 0x200D, 0x2010, 0x2011,
                  0x2012, 0x2016, 0x2017, 0x201D, 0x2025, 0x2026, 0x202F, 0x2038}


def airpods_targets(objects):
    """Accept only paired and currently connected BlueZ devices advertising AAP."""
    devices = {}
    for interfaces in objects.values():
        props = {key: variant.value for key, variant in interfaces.get("org.bluez.Device1", {}).items()}
        if not props.get("Paired") or not props.get("Connected") or not props.get("ServicesResolved", True):
            continue
        if AAP_UUID not in (u.lower() for u in props.get("UUIDs", [])):
            continue
        product = re.match(r"bluetooth:v004cp([0-9a-f]{4})", props.get("Modalias", ""), re.I)
        if product and int(product[1], 16) in BEATS_PRODUCTS:
            continue
        address = props.get("Address", "").upper()
        if not re.fullmatch(r"(?:[0-9A-F]{2}:){5}[0-9A-F]{2}", address):
            continue
        # Keep the hardware address out of workspace settings, logs and process arguments.
        device = DIRECT_PREFIX + hashlib.sha256(address.encode("ascii")).hexdigest()
        devices[device] = (address, (props.get("Alias") or "AirPods")[:100])
    return devices


def airpods_helper():
    path = Path(os.environ.get("JARO_AIRPODS", ""))
    return path if path.is_absolute() and path.is_file() else None


async def connected_airpods():
    if not airpods_helper():
        return {}
    from dbus_fast import BusType, Message, MessageType
    from dbus_fast.aio import MessageBus
    from dbus_fast.errors import DBusError

    bus = None
    try:
        async with asyncio.timeout(.65):
            bus = MessageBus(bus_type=BusType.SYSTEM)
            await bus.connect()
            response = await bus.call(Message(destination="org.bluez", path="/",
                                              interface="org.freedesktop.DBus.ObjectManager", member="GetManagedObjects"))
            if response.message_type == MessageType.METHOD_RETURN and response.signature == "a{oa{sa{sv}}}":
                return airpods_targets(response.body[0])
    except (DBusError, OSError, EOFError, ValueError, AttributeError, TypeError, IndexError):
        pass
    finally:
        if bus:
            bus.disconnect()
    return {}


async def dictation_inputs():
    try:
        regular = await microphone_inputs()
    except CaptureError:
        direct = await connected_airpods()
        if not direct:
            raise
        regular = []
    else:
        direct = await connected_airpods()
    return regular + [{"id": device, "label": f"{alias} (AirPods Direct)", "default": False}
                      for device, (_, alias) in direct.items()]


async def uncorked_audio_streams(kind):
    streams = json.loads(await pulse_info("--format=json", "list", kind))
    if not isinstance(streams, list):
        raise ValueError("Expected a list of audio streams.")
    return [stream for stream in streams if isinstance(stream, dict)
            and stream.get("corked") in (False, "false", "no")]


async def audio_stream_processes(kind, sources=None):
    try:
        binaries = {}
        for stream in await uncorked_audio_streams(kind):
            if sources is not None and str(stream.get("source")) not in sources:
                continue
            properties = stream.get("properties") or {}
            pid = str(properties.get("application.process.id", ""))
            if not pid.isascii() or not pid.isdigit() or len(pid) > 10 or int(pid) <= 0:
                continue
            process = Path("/proc") / pid
            with suppress(OSError):
                if process.stat().st_uid == os.getuid():
                    executable = (process / "exe").readlink().name
                    reported = properties.get("application.process.binary")
                    command = (process / "comm").read_text().rstrip("\n")
                    binary = command if command == reported else executable
                    binaries.setdefault(binary, set()).add(int(pid))
        return binaries
    except (AttributeError, ValueError):
        raise CaptureError("Jaro could not identify the active audio streams.") from None


async def microphone_users():
    sources = await microphone_sources()
    try:
        inputs = {str(item["index"]) for item in sources}
    except KeyError:
        raise CaptureError("Jaro could not identify an active microphone.") from None
    return await audio_stream_processes("source-outputs", inputs)


async def playback_users():
    return set(await audio_stream_processes("sink-inputs"))


async def microphone_device(selected):
    if selected:
        for source in await microphone_sources():
            if source["name"] == selected:
                return source
        raise CaptureError("The selected microphone is unavailable.")
    source = await default_device("source")
    if not microphone_source(source):
        raise CaptureError("Select a microphone in your system sound settings, then try again.")
    return source


async def default_microphone():
    return await resolve_microphone("")


async def resolve_microphone(selected):
    return (await microphone_device(selected))["name"]


def is_bluetooth(source):
    properties = source.get("properties") or {}
    return (source["name"].startswith(("bluez_input.", "bluez_source."))
            or properties.get("device.bus") == "bluetooth"
            or properties.get("device.api") in ("bluez", "bluez5"))


async def active_playback_sinks():
    try:
        return {str(stream["sink"]) for stream in await uncorked_audio_streams("sink-inputs") if "sink" in stream}
    except (CaptureError, ValueError):
        return set()


def monitor_receives_playback(sink, active_sinks):
    # A monitor can keep the sink RUNNING by itself on PipeWire.
    return sink.get("state") == "RUNNING" and str(sink.get("index")) in active_sinks


def computer_audio_monitor(sink):
    monitor = sink.get("monitor_source") if sink else None
    if not isinstance(monitor, str) or monitor in ("", "n/a"):
        raise CaptureError("Select an audio output in your system sound settings, then try again.")
    return monitor


async def default_computer_audio():
    return computer_audio_monitor(await default_device("sink"))


async def default_output_monitor():
    sink, active = await asyncio.gather(default_device("sink"), active_playback_sinks())
    return computer_audio_monitor(sink), monitor_receives_playback(sink, active)


async def capture_args(mode, microphone="", *, dictation=False):
    if mode not in ("mic", "system"):
        raise ValueError("Single-source Linux capture requires microphone or computer audio.")
    source = await (resolve_microphone(microphone) if mode == "mic" else default_computer_audio())
    return pulse_capture_options(source, dictation)


def pulse_capture_options(source, dictation):
    if dictation:
        return ("-f", "pulse", "-sample_rate", str(SAMPLE_RATE), "-channels", "1",
                "-fragment_size", str(VOICE_FRAME * FRAME_BYTES),
                "-analyzeduration", "0", "-probesize", "32", "-i", source, "-flush_packets", "1")
    return ("-f", "pulse", "-i", source, "-ac", "1", "-ar", str(SAMPLE_RATE))


class LinuxRecording(PortableRecording):
    async def spawn(self):
        if self.dictation and self.mode == "mic" and self.microphone.startswith(DIRECT_PREFIX):
            helper = airpods_helper()
            device = (await connected_airpods()).get(self.microphone)
            if not helper or not device:
                raise CaptureError("The selected AirPods are unavailable.")
            self.bluetooth_microphone = True
            process = await asyncio.create_subprocess_exec(
                helper, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            try:
                process.stdin.write(device[0].encode("ascii"))
                await process.stdin.drain()
                process.stdin.close()
                return process
            except BaseException:
                with suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
                raise
        if self.watch_microphone or (self.dictation and self.mode == "mic"):
            source = await microphone_device(self.microphone)
            self.capture_source = source["name"]
            self.bluetooth_microphone = is_bluetooth(source)
            options = pulse_capture_options(self.capture_source, self.dictation)
        else:
            options = await capture_args(self.mode, self.microphone, dictation=self.dictation)
        return await asyncio.create_subprocess_exec(
            "ffmpeg", "-v", "error", "-nostdin", *options, "-t", str(self.seconds),
            "-f", "s16le", "pipe:1",
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )

    async def collect(self):
        if not self.watch_microphone:
            await super().collect()
            return
        monitor = asyncio.create_task(self.watch_input())
        try:
            await super().collect()
        finally:
            monitor.cancel()
            await asyncio.gather(monitor, return_exceptions=True)

    async def watch_input(self):
        # Pulse can move a capture to another source without ending the stream.
        while not self.stopping and self.process.returncode is None:
            await asyncio.sleep(.25)
            try:
                await pulse_info("get-source-volume", self.capture_source)
            except CaptureError:
                if not self.stopping:
                    self.interrupted = True
                    self.request_stop()
                return
