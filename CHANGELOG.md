# Jaro release notes

## 0.0.23 · Unreleased

- Capture screenshots and recordings from Annotate. Use Quick Access to reopen them. On Mac, enable system-wide screenshot shortcuts for a floating card with Copy, Edit and Open library actions. Save a cropped or marked-up copy while keeping the source.
- Trim recordings, adjust color and zoom, mix separate audio tracks, position a camera overlay and arrange timed masks and highlights. Original recordings can contain all source tracks, including the camera. Review the exported copy before sharing.
- Pause or mute a meeting from the Mac capsule. Exclude dictation from supported meeting microphone tracks, manage tags and transcribe saved meeting audio again.
- Search settings, switch between installed speech models, compare dictations and apply transformations to saved text. An optional Gemini integration can send completed recordings to Google with your own API key. Local processing remains the default.
- Use the CLI and MCP setup tools and the Jaro skill. Desktop Rust workers handle media effects, speaker matching, dictation cleanup and history comparisons.
- Mobile keyboards add emoji favorites and typing improvements. See the [platform notes](docs/hex-sync.md) for shortcut behavior, experiments and supported configurations.

## 0.0.22 · December 10, 2026

### CLI and MCP

- `jardctl transcribe` adds `--diarize` and `--no-diarize` to toggle local Nemotron-3 speaker labels with timestamps, sharing the same stateful diarization pipeline used by Sessions and Meetings across both the running app and the embedded helper.
- `jardctl mcp` adds a read-only `transcribe_file` tool (with `diarize`, `languages`, and `model` options) across both the native Rust and Python MCP servers. Long transcriptions run off the stdio loop so `ping`, other tools, and `notifications/cancelled` stay responsive, with bounded request timeouts.
- File transcription uploads now stream directly without the 64 MiB byte cap while enforcing a free-disk-space staging reserve on the library volume and keeping the numeric SDK v1 `maxUploadBytes` capability contract.

## 0.0.21 · December 10, 2026

### Dictation

- Turn on **Clean up what I say** under **Dictation → Voice input** to remove hesitations, repeated words, and spoken corrections. Cleanup runs locally for dictation with English selected and can format spoken times, numbers, email addresses, and links. The first use downloads the cleanup model. Jaro delivers the transcript if cleanup cannot finish and saves the original alongside the result in History when retention is on.
- Cleanup runs before an output profile's rewrite or local script. **Dictate raw text** and meeting transcripts bypass the new model.

### CLI and local integrations

- `jardctl transcribe` follows the saved speech model and accepts `--model` for a one-file override. `jardctl model list --json` shows model availability and selection, and transcription JSON includes the backends that actually ran. Cohere model setup and status are available where the Jaro speech runtime supports them.
- `jardctl mcp` supports the `2026-07-28` stdio protocol and existing clients that use `initialize`. Transcript pagination can resume inside a long speaker turn while preserving its timestamps.

### Windows and Linux source updates

- Portable dictation can paste or print while History saves in the background. Clearing History also resets Paste Last, and Bluetooth dictation waits for usable audio before playing its start cue.
- Windows capture and clipboard fixes improve recovery during interrupted recording, paste, and shutdown. Portable screen annotations use the shared Annotate workspace.

## 0.0.19 · December 8, 2026

### Bug fixes

- Switching to Cohere Transcribe 2 or Cohere Transcribe 2 Nano no longer fails if the temporary directory inherited at launch is later removed. The background engine now pins its temporary directory to macOS’s persistent per-user temp folder and recovers automatically if a cached temporary directory disappears.
- Quitting Jaro on macOS now stops the idle local engine immediately when no other Jaro tabs, clients, or background jobs are active, and reopening right after quitting waits cleanly for the previous engine to finish shutting down before starting a fresh one.

## 0.0.18 · December 7, 2026

### Workspaces

- Annotate has its own workspace. Start a screen annotation, search saved annotations, copy context and images for an agent, reveal the recording, or move it to Trash.
- Dictation, Meetings, and Annotate put their histories or recordings alongside their own Settings tab. Meeting recording and audio import are available from the workspace header.
- Settings shows the languages supported by each transcription model. Choose Rumble2 Flash or download Cohere Transcribe 2 Nano or Full for dictation and meetings. Rumble2 Flash remains the default and handles language hints Cohere does not support. Cohere provides word timing for meeting transcripts.

### Reliability

- Bluetooth dictation waits for usable microphone audio before playing its start cue. A quiet working stream gets a bounded wait, so the cue can still play without a loud sound.
- Dictation gives slow editors time to read pasted text before restoring the clipboard, preserves newer copies, and keeps queued Paste Last actions in order.
- Meeting detection recognizes Phone relay even when FaceTime is closed. When both are open, shared call audio can keep an existing recording active without starting a new recording under the wrong app's policy.
- Meeting overviews retry when the local writer gets stuck in a repetition loop, merge repeated headings, and keep source links on retained paragraphs. The overview picker shows one Arabic option and keeps previously saved language versions available.

## 0.0.17 · December 3, 2026

### macOS

- Dictation opens the selected microphone independently of the Mac’s playback device. This addresses the failure where AirPods in Bluetooth call mode could prevent Jaro from recording through the MacBook microphone.
- Jaro waits for microphone audio before showing Listening. If audio never arrives, it shows a microphone error with Sound settings guidance when the Bluetooth headset appears to be in call mode.
- Jaro recognizes WhatsApp calls sooner when both microphone and playback are active. Automatic recording keeps its settings when you retry after granting permission. Brief gaps in call detection are less likely to stop a recording early.
- Meeting transcription can recover speech from the separate microphone and Mac audio tracks when a loud remote speaker masks quieter speech in the mix. Jaro keeps usable live text if the final pass comes back empty.
