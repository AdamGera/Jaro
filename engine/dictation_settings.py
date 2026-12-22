"""Validation shared by the live and offline dictation settings commands."""
import json
from typing import get_args

from dictation_output import parse_profiles
from rumble_model import LANGUAGES

SETTINGS_LIMIT = 56_000
PORTABLE_COLUMNS = {
    "dictation.languages": "language",
    "dictation.placement": "indicatorPosition",
    "dictation.sound": "soundEnabled",
    "dictation.soundSet": "soundStyle",
    "dictation.soundVolume": "soundVolume",
    "dictation.audioWhileDictating": "otherAudio",
    "dictation.lowerAudioPercent": "otherAudioPercent",
    "dictation.noiseCleanup": "noiseCleanup",
    "dictation.speechCleanup": "speechCleanup",
    "dictation.boostMicrophone": "boostMicrophone",
    "dictation.retention": "retention",
    "dictation.terminalPaste": "terminal",
    "dictation.inputDevice": "microphone",
}
PORTABLE_BOOLEANS = frozenset({"dictation.sound", "dictation.noiseCleanup", "dictation.speechCleanup",
                               "dictation.boostMicrophone", "dictation.terminalPaste"})


def validate_changes(changes):
    if not isinstance(changes, dict) or not changes or len(changes) > 64:
        raise ValueError("Provide a nonempty settings object with up to 64 keys.")
    encoded = json.dumps(changes, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    if len(encoded) > SETTINGS_LIMIT:
        raise ValueError("The settings document exceeds 56,000 bytes.")
    if "dictation.outputProfiles" in changes:
        parse_profiles(changes["dictation.outputProfiles"])
    if "dictation.languages" in changes:
        languages = changes["dictation.languages"]
        if (not isinstance(languages, list) or len(languages) > 25
                or any(not isinstance(code, str) or code not in LANGUAGES for code in languages)
                or len(set(languages)) != len(languages)):
            raise ValueError("Choose supported dictation languages.")
    return encoded


def portable_catalog(audio_modes=None):
    from portable_audio_control import AudioBehavior
    from portable_dictation_sounds import SoundStyle

    percent = {"type": "integer", "minimum": 0, "maximum": 100}
    return {
        **{key: {"type": "boolean"} for key in PORTABLE_BOOLEANS},
        "dictation.languages": {"type": "array", "maxItems": 25},
        "dictation.placement": {"type": "enum", "choices": ["top", "bottom", "off"]},
        "dictation.soundSet": {"type": "enum", "choices": list(get_args(SoundStyle))},
        "dictation.soundVolume": percent,
        "dictation.audioWhileDictating": {
            "type": "enum", "choices": list(get_args(AudioBehavior) if audio_modes is None else audio_modes)
        },
        "dictation.lowerAudioPercent": percent,
        "dictation.retention": {"type": "integer", "choices": [0, 1, 7, 30]},
        "dictation.inputDevice": {"type": "string", "readOnly": True},
        "dictation.shortcutLabel": {"type": "string", "readOnly": True},
        "dictation.enabled": {"type": "boolean", "readOnly": True},
    }


def validate_portable_changes(changes, catalog):
    validate_changes(changes)
    for key, value in changes.items():
        field = catalog.get(key)
        if not field or field.get("readOnly"):
            raise ValueError(f"Unknown or read-only setting: {key}")
        kind = field["type"]
        expected = {"array": list, "boolean": bool, "enum": str, "integer": int}[kind]
        if (type(value) is not expected
                or ("choices" in field and value not in field["choices"])
                or ("maxItems" in field and len(value) > field["maxItems"])
                or ("minimum" in field and not field["minimum"] <= value <= field["maximum"])):
            raise ValueError(f"Invalid value for {key}. See jardctl settings list for supported values.")
