# Jaro local transcription SDK

Run Jaro, then import `sdk/typescript/index.mjs` from the installed payload in a trusted Node or Electron main process. The client uses the bundled Rumble2 Flash service. Supply audio bytes with `transcribe()`, or request a recording when the running app reports that microphone capture is available.

| Platform | Installed payload |
| --- | --- |
| macOS | `/Applications/Jaro.app/Contents/Resources` |
| Linux package | `/usr/lib/jaro` |
| Linux direct install | `${XDG_DATA_HOME:-$HOME/.local/share}/jaro-app/current` |
| Windows | `%LOCALAPPDATA%\Programs\Jaro\versions\<active version>` from `current-version` |

```js
import { readFile } from "node:fs/promises"
import { connect } from "/Applications/Jaro.app/Contents/Resources/sdk/typescript/index.mjs"

const jard = await connect()
console.log(await jard.health())
console.log(await jard.models.list())
const result = await jard.transcribe(await readFile("note.wav"), {
  languages: ["en"],
  signal: AbortSignal.timeout(60_000),
})
console.log(result.transcript, result.durationMs)
```

`connect({ library })` can target a custom Jaro library. By default it uses `RUMBLE_DATA_DIR` or the platform’s usual Jaro library. The SDK reads an owner-only discovery file on macOS and Linux or a current-user registry record on Windows. It verifies the engine over loopback and sends audio and credentials only on the verified connection.

Transcription accepts a `Uint8Array` or `ArrayBuffer` and returns final text and the duration of decoded audio in milliseconds. `capabilities()` reports the current upload and duration limits. A missing language lets Rumble2 Flash detect the language. Two requests can be admitted at a time. Errors expose `code`, an explanatory message, and an HTTP `status` when available.

File transcription creates no Session or history entry and never pastes. Aborting a request disconnects the client. An inference block already in progress finishes before Jaro discards the request’s temporary audio.

## Stream your own audio

When `capabilities().streams` is true, send 16 kHz mono PCM to the running desktop app and read live transcription events. Request `s16le` for signed 16-bit samples or `f32le` for 32-bit floating-point samples. Supply each packet as bytes with little-endian samples.

```js
const stream = await jard.streams.start({ sampleFormat: "s16le", languages: ["en"] })
const updates = (async () => {
  for await (const event of stream.events) {
    if (event.type === "partial") console.log(event.tentative)
    if (event.type === "segment") console.log(event.startMs, event.text)
  }
})()
try {
  for await (const pcm of pcmPackets) await stream.push(pcm)
  const { transcript, segments, durationMs } = await stream.finish()
  console.log(transcript, segments, durationMs)
  await updates
} finally {
  await stream.cancel().catch(() => {})
}
```

Send packets in order and await each push. A packet can contain up to `stream.maxPacketBytes`. Jaro admits one stream at a time and holds up to 120 seconds of pending audio while system-wide dictation takes priority. If `push()` reports `stream-backlog-full`, retry the same packet after Jaro catches up. Partial text replaces the current tentative text. Finalized segments use millisecond offsets and keep their text. Calling `finish()` includes the last samples, even when they fall short of a preview window.

The SDK renews the stream’s ten-second lease while the handle is open, including while `finish()` waits for queued audio. Call `finish()` or `cancel()` when you are done. An expired stream discards pending audio and ends with a `lease-expired` event. The app keeps the most recent stream’s events in memory until the next stream starts. This workflow uses the running app’s speech model and creates no Sessions, saved dictations, or clipboard entries.

## Record with the desktop app

`connect()` can use Jaro’s microphone access and its selected input device. If `capabilities().serviceCapture` is `true`, request a take when the user chooses to record. The desktop app refuses the request if it needs microphone access or another capture is active. On Windows and Linux, takes last up to two minutes.

```js
const recording = await jard.dictation.start({ source: "My app" })
// When the user chooses Stop:
const { transcript, durationMs } = await recording.finish()
```

Use `recording.cancel()` to discard a take. The handle renews its ten-second lease every three seconds. Use `for await` with `recording.levels` for `rmsDb` and `peakDb`, or `recording.audio` for best-effort mono `Float32Array` batches at `recording.sampleRate`. The reader skips old batches if it falls behind.

If the recorder stops unexpectedly, another take can start right away. Call `finish()` on the interrupted handle to recover the audio already recorded. Jaro keeps the latest interrupted take until its lease expires, you cancel it, or another interrupted take replaces it. Finishing an empty or superseded take returns `microphone-lost`.

A finished take returns raw Rumble2 Flash text only to the caller. It stays out of the clipboard, History, and Sessions.

## Embedded transcription

Use `create()` from the packaged SDK to start a private Rumble2 Flash helper with the previously installed weights. The desktop app can stay closed. A source checkout can pass an explicit command such as `{ command: ["/path/to/.venv/bin/python", "/path/to/engine/server.py", "--embedded"] }`.

```js
import { create } from "/Applications/Jaro.app/Contents/Resources/sdk/typescript/index.mjs"

const jard = await create()
try {
  const result = await jard.transcribe(audio, { languages: ["en"] })
  console.log(result.transcript)
} finally {
  await jard.close()
}
```

Each embedded client owns a helper and an independent port. `close()` waits for that helper to exit. Cancelling an in-flight embedded transcription also closes the helper before the request rejects. Start a new client for the next take. The helper reads existing model files and discards temporary audio on exit. `jardctl transcribe` also uses an owned helper when the shared engine is stopped.

### Prepare the speech model

After the user agrees to install Rumble2 Flash, pass `prepare: true` to download missing pinned speech files before the helper starts. To install from an existing pinned cache, pass `prepare: { from: "/path/to/model-cache" }`. Include `repair: true` in that object to recheck and replace damaged files. Ordinary `create()` and `transcribe()` calls use installed weights.

```js
const jard = await create({
  prepare: true,
  signal: abortController.signal,
  onProgress: event => console.log(event),
})
```

Progress reports `checking`, `installing` with `completedBytes` and `totalBytes`, and `loading`. Preparation defaults to a 30-minute startup timeout. Cancelling startup closes the helper and leaves partial files available for a retry. A custom `command` must launch Jaro’s embedded helper and accept the appended preparation arguments.
