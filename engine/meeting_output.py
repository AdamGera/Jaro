"""Saved computer-audio selection for desktop Meetings."""
from pathlib import Path
from tempfile import NamedTemporaryFile


MAX_BYTES = 8192
DEFAULT = (False, "", "")


class OutputUnavailable(ValueError):
    pass


def settings_path(root: Path) -> Path:
    return root / "meeting-output"


def read(path: Path, *, fallback=DEFAULT) -> tuple[bool, str, str] | None:
    try:
        with path.open("rb") as file:
            raw = file.read(MAX_BYTES + 1)
    except FileNotFoundError:
        return fallback
    enabled, device, label, end = raw.decode("utf-8").split("\n")
    if len(raw) > MAX_BYTES or enabled not in ("0", "1") or end or "\0" in device or "\r" in device:
        raise ValueError("Invalid computer audio selection.")
    return enabled == "1", device, label


def save(path: Path, enabled: bool, device: str, label: str):
    serialized = f"{int(enabled)}\n{device}\n{label}\n".encode("utf-8")
    if len(serialized) > MAX_BYTES or any(mark in device for mark in "\0\r\n") or "\n" in label:
        raise ValueError("Invalid computer audio selection.")
    temporary = NamedTemporaryFile(dir=path.parent, prefix=".meeting-output-", delete=False)
    try:
        with temporary:
            temporary.write(serialized)
        Path(temporary.name).replace(path)
    finally:
        Path(temporary.name).unlink(missing_ok=True)


def device_label(label: str) -> str:
    return " ".join(label.split())[:256]


def update(path, settings, enabled, output_id, devices):
    _, device, label = settings
    if output_id is not None and output_id != device:
        device = output_id
        chosen = next((item for item in devices if item["id"] == device), None)
        if device and not chosen:
            raise OutputUnavailable("This app is not playing audio." if device.startswith("app:")
                                    else "This playback device is unavailable.")
        label = device_label(chosen["label"]) if chosen else ""
    result = enabled, device, label
    save(path, *result)
    return result


def status(settings, devices, *, apps=None):
    enabled, device, label = settings
    result = {"enabled": enabled, "outputId": device, "outputLabel": label, "outputs": devices or [],
              "outputsAvailable": devices is not None}
    if apps is not None:
        result["apps"] = apps
    return result
