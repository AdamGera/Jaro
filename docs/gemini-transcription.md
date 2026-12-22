# Gemini Transcribe 1

Jaro uses local speech recognition by default. You can use your own Google API key for final transcription on desktop. Keep the local models installed for live previews, speaker labels and offline fallback.

## Set up a key

1. Create a key for a project with access to Gemini Transcribe 1 in [Google AI Studio](https://aistudio.google.com/apikey). Review [Google’s key guidance](https://ai.google.dev/gemini-api/docs/api-key), billing and data terms before sharing recordings.
2. In Jaro, open **Settings → General → Gemini Transcribe 1**. Paste the key into **Gemini API key** and choose **Verify and save**. Jaro checks access to the model with Google without sending audio.
3. Turn on **Meetings**, **Dictation**, or both. Saving a key leaves both switches off on first setup. Each switch can be turned off independently.

**Meetings** sends the audio of recorded meetings after Stop and of files imported through **Meetings → Import audio**. This includes meetings recorded automatically. **Dictation** sends completed system and note dictations, including practice takes. Make sure you can share this audio with Google. Usage may be billed to your Google project.

Live previews, regular **New session** recordings, **Open audio** files, screen annotations and SDK speech requests continue to use local models. To process a file as a meeting, use **Import audio** in Meetings.

## Credential storage

Jaro uses macOS Keychain, Windows Credential Manager or Linux Secret Service. Use **Replace** to rotate a stored key, or **Remove → Remove key** to delete it and disable both switches. Removing a key from Jaro does not revoke it at Google. Revoke exposed keys in AI Studio.

For a managed launch, inject `GEMINI_API_KEY` from a secret manager into the engine process before startup. Restart the engine to pick up changes. This takes precedence over a saved credential and hides the storage controls until the environment variable is unset. A Finder launch may have a different environment from a terminal. The system credential store is the simplest option for desktop launches. If the credential store is locked or unavailable, unlock it or use the environment variable. Jaro has no plaintext file fallback.

For example, to start the source engine from zsh with a temporary key, first quit the running engine. The prompt hides the key and keeps it out of shell history.

```zsh
(
  read -rs 'GEMINI_API_KEY?Gemini API key: '
  echo
  export GEMINI_API_KEY
  .venv/bin/python engine/server.py
)
```

Avoid putting the key in the repository, a browser environment variable, a shell startup file or a command argument. The engine removes the variable from its environment on startup so its workers do not inherit it. SQLite stores the two preferences and the provider choice for an accepted meeting.

## How final transcription works

- Jaro uses the existing pause-aware audio windows of up to 25 seconds. The engine sends up to three requests concurrently and processes replies in recording order. The request includes 16 kHz mono WAV audio and any selected language codes. Jaro does not attach calendar data, vocabulary, notes, participant names or separate source tracks. Anything spoken in the audio is shared.
- Jaro uses [verbatim mode with word timestamps](https://ai.google.dev/gemini-api/docs/transcribe) and sets [`store=false`](https://ai.google.dev/gemini-api/docs/interactions) to disable saved interaction state. Google still processes the audio under your project’s terms. Jaro uses inline audio and creates no Files API uploads.
- For meetings, Jaro converts UTF-8 byte indices to text positions and adds each chunk’s recording offset to the word times. One local Nemotron session tracks speakers across the recording when speaker labeling is available. Jaro assigns speaker labels locally.
- Jaro commits each block and its checkpoint together. Recovery replays the recorded prefix locally to rebuild the speaker timeline and skips already committed audio for Gemini. Uncommitted requests may be repeated after an interruption. Enabling Gemini later does not convert a previously accepted local job.
- Turning off a switch stops new requests for that mode. Requests already sent can finish. Missing credentials, invalid timing, timeouts and quota errors trigger local fallback. Check General settings for the latest fallback warning. A single transcript can contain both Gemini and local results.
