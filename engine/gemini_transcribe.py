"""Optional final-pass speech recognition. Live and SDK paths never open a batch."""
import asyncio
import base64
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import dataclass
import io
import logging
import re
import sys
import wave

import httpx

from rumble_model import LANGUAGES, SAMPLE_RATE

MODEL = "gemini-transcribe-1"
BASE = "https://generativelanguage.googleapis.com/v1beta"
SERVICE = "ai.jard.jaro.gemini"
ACCOUNT = "GEMINI_API_KEY"
PARALLEL = 3
logger = logging.getLogger(__name__)


class SettingsError(Exception):
    pass


def credential(action, *args):
    # Select a system backend explicitly. Never use a plugin or file fallback.
    try:
        if sys.platform == "darwin":
            from keyring.backends.macOS import Keyring
        elif sys.platform == "win32":
            from keyring.backends.Windows import WinVaultKeyring as Keyring
        elif sys.platform == "linux":
            from keyring.backends.SecretService import Keyring
        else:
            raise RuntimeError()
        return getattr(Keyring(), action + "_password")(SERVICE, ACCOUNT, *args)
    except Exception:
        raise SettingsError("Unlock your system credential store or set GEMINI_API_KEY and restart Jaro.") from None


def client():
    return httpx.AsyncClient(timeout=httpx.Timeout(30, connect=5), trust_env=False, follow_redirects=False)


async def verify(key):
    if not isinstance(key, str) or not re.fullmatch(r"[!-~]{10,512}", key):
        raise SettingsError("Enter a valid Gemini API key.")
    try:
        async with client() as http:
            response = await http.get(f"{BASE}/models/{MODEL}", headers={"x-goog-api-key": key}, timeout=10)
    except httpx.HTTPError:
        raise SettingsError("Couldn’t reach Google to check the key. Try again.") from None
    if not response.is_success:
        raise SettingsError("Couldn’t verify access to Gemini Transcribe 1. Check the key and project access.")


class Settings:
    def __init__(self, library, environment_key):
        self.library = library
        self._environment_key = environment_key.strip()
        self.lock = asyncio.Lock()
        self.slots = asyncio.Semaphore(PARALLEL)
        self.warning = None
        with library.connection() as db:
            row = db.execute("SELECT meetings,dictation FROM gemini_preference WHERE id=1").fetchone()
        self.enabled = dict(meetings=bool(row and row[0]), dictation=bool(row and row[1]))

    async def key(self):
        return self._environment_key or await asyncio.to_thread(credential, "get")

    async def status(self):
        try:
            source = "environment" if self._environment_key else None
            if source is None and await self.key():
                source = "system"
        except SettingsError:
            source = "unavailable"
        return {**self.enabled, "source": source, "warning": self.warning}

    def persist(self, meetings, dictation):
        with self.library.connection() as db:
            db.execute("INSERT OR REPLACE INTO gemini_preference VALUES(1,?,?)", (meetings, dictation))
        self.enabled = dict(meetings=meetings, dictation=dictation)

    async def update(self, change):
        async with self.lock:
            if not isinstance(change, dict) or len(change) != 1:
                raise SettingsError("Choose one Gemini setting.")
            field, value = next(iter(change.items()))
            if field in self.enabled and type(value) is bool:
                if value:
                    await verify(await self.key())
                self.persist(**{**self.enabled, field: value})
            elif field == "key" and not self._environment_key:
                if value is None:
                    self.persist(False, False)
                    if await self.key():
                        await asyncio.to_thread(credential, "delete")
                elif isinstance(value, str):
                    await verify(value.strip())
                    await asyncio.to_thread(credential, "set", value.strip())
                else:
                    raise SettingsError("Enter a valid Gemini API key.")
            else:
                raise SettingsError("Invalid Gemini setting.")
            self.warning = None
            return await self.status()

    def warn(self):
        self.warning = "Gemini was unavailable. Jaro used local transcription for affected audio."
        logger.warning(self.warning)


@dataclass
class Transcript:
    text: str
    words: list
    languages: list


def parse(payload, duration):
    """Translate Gemini's UTF-8 byte indices to Jaro's character and second offsets."""
    if payload["status"] != "completed":
        raise ValueError()
    text, words, languages = "", [], []
    for step in payload["steps"]:
        if step["type"] != "model_output":
            continue
        for part in step["content"]:
            if part["type"] != "text" or not part["text"].strip():
                continue
            raw = part["text"].encode()
            cursor = 0
            if text and not text[-1].isspace() and not part["text"][0].isspace():
                text += " "
            first = len(words)
            for item in part["annotations"]:
                if item["type"] != "word_info":
                    continue
                token = item["text"].encode()
                left = item.get("start_index")
                if left is None:
                    left = raw.find(token, cursor)
                right = item.get("end_index", left + len(token))
                if not token.strip() or not cursor <= left < right <= len(raw) or raw[left:right] != token:
                    raise ValueError()
                start, end = (float(item[k].removesuffix("s")) for k in ("start_offset", "end_offset"))
                if not 0 <= start <= end <= duration + .25 or (words and start < words[-1][1][0]):
                    raise ValueError()
                # Never publish partially annotated text as a timed transcript.
                if raw[cursor:left].strip():
                    raise ValueError()
                text += raw[cursor:left].decode()
                words.append((len(text), (start, end)))
                text += token.decode()
                cursor = right
                code = item.get("language_code", "").split("-")[0]
                language = LANGUAGES.get(code, code)
                if language and language not in languages:
                    languages.append(language)
            if first == len(words) or raw[cursor:].strip():
                raise ValueError()
    if not text:
        # Use the local speech screen before treating an empty response as silence.
        return None
    return Transcript(text, words, languages)


def request_body(pcm, languages):
    import numpy as np

    audio = np.frombuffer(pcm, dtype="<f4")
    stream = io.BytesIO()
    with wave.open(stream, "wb") as wav:
        wav.setparams((1, 2, SAMPLE_RATE, 0, "NONE", ""))
        wav.writeframes(np.clip(np.rint(audio * 32768), -32768, 32767).astype("<i2").tobytes())
    config = {"mode": {"type": "verbatim", "timestamp_granularities": ["word"]}}
    if languages:
        config["language_codes"] = list(languages)
    return {
        "model": MODEL, "store": False,
        "input": [{"type": "audio", "mime_type": "audio/wav", "data": base64.b64encode(stream.getvalue()).decode()}],
        "generation_config": {"transcription_config": config},
    }


class Batch:
    """Start requests concurrently but consume them in sample order."""
    def __init__(self, settings, scope, key, http, languages):
        self.settings, self.scope = settings, scope
        self._key, self.http, self.languages = key, http, languages
        self.tasks = deque()
        self.failed = False

    async def recognize(self, pcm):
        async with self.settings.slots:
            if self.failed or not self.settings.enabled[self.scope]:
                return None
            try:
                body = await asyncio.to_thread(request_body, pcm, self.languages)
                if self.failed or not self.settings.enabled[self.scope]:
                    return None
                response = await self.http.post(f"{BASE}/interactions", headers={"x-goog-api-key": self._key}, json=body)
                response.raise_for_status()
                transcript = parse(response.json(), len(pcm) / (4 * SAMPLE_RATE))
                # Google may omit the language when given a single language hint.
                if transcript and not transcript.languages and len(self.languages) == 1:
                    code = self.languages[0]
                    transcript.languages.append(LANGUAGES.get(code, code))
                return transcript
            except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
                # Do not log provider response bodies, headers, audio or exception chains.
                if not self.failed:
                    self.failed = True
                    self.settings.warn()
                return None

    def submit(self, pcm):
        self.tasks.append(asyncio.create_task(self.recognize(pcm)))

    async def take(self):
        return await self.tasks.popleft()

    async def close(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)


@asynccontextmanager
async def batch(settings, scope, languages):
    if not settings or not settings.enabled[scope]:
        yield None
        return
    try:
        key = await settings.key()
    except SettingsError:
        key = None
    if not key or not re.fullmatch(r"[!-~]{10,512}", key):
        settings.warn()
        yield None
        return
    async with client() as http:
        work = Batch(settings, scope, key, http, languages)
        try:
            yield work
        finally:
            await work.close()
