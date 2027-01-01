# Jaro release notes

## 0.0.24

### macOS

- Pause recording draft checks during **Restart to Update** and let the update proceed if Jaro’s local engine has already stopped. If another app is using the engine’s port, Jaro identifies the conflict.

## 0.0.23 · December 23, 2026

The Mac installer now supports Apple Silicon Macs running macOS 15.2 or later. You can update directly from 0.0.21. This release also includes the CLI and MCP changes from the unpublished 0.0.22 build.

### Screenshots and recordings

- Open **Annotate → Quick Access** to take a screenshot, reopen a recording or import a picture. Enable system-wide screenshot shortcuts in **Settings → Annotate** to use **⌘⇧1** for the capture menu and **⌘⇧2** to select an area. The floating Mac card lets you copy, crop, mask or highlight a screenshot and save a separate copy.
- Choose **Open in video editor…** on Mac to trim a recording, adjust zoom and color, mix separate microphone and computer audio tracks, or position a recorded camera overlay. Add up to twelve timed masks and highlights. Preview up to five seconds from the selected start time and save an edited copy.
- **Review the export before sharing.** The original recording can retain camera footage and separate microphone and computer audio tracks even when the player only shows the screen.

### Meetings and dictation

- Pause or resume a meeting from the Mac capsule, or mute just the meeting microphone. **Exclude dictation from meetings** keeps dictation off the meeting microphone track while preserving call audio.
- Manage meeting tags, import audio and transcribe saved audio again. Re-transcription creates a new meeting and keeps the original transcript, tags and notes.
- Switch installed speech models from the menu bar and use a separate shortcut for raw dictation. Compare saved dictations, transform text before copying and limit the number of retained audio clips.
- Local transcription remains the default. If you enable [Gemini Transcribe 1](docs/gemini-transcription.md) with your own API key, Jaro sends completed audio for the selected features to Google. Meetings and Dictation have separate switches.

### Settings, CLI and integrations

- Search settings with **⌘K** on Mac or **Ctrl+K** on Windows and Linux. The workspace follows the system display language and text size.
- Use the setup tools for CLI and MCP integrations, or install the [Jaro skill](skills/jaro/SKILL.md). The opt-in SDK endpoint can apply built-in Global mode processing to existing text.
- Use `jardctl transcribe --diarize` for local speaker labels and timestamps, or `--no-diarize` to skip labeling. Both MCP servers support `transcribe_file` with model, language and speaker options. File uploads stream with a free-space reserve.

### Other platforms

- Windows and Linux source builds add standalone screen recording and tray controls for installed speech models. Linux gains Wayland shortcut handling and direct AirPods capture. Windows gains CPU fallback when Vulkan finds no GPU.
- Both mobile keyboards add emoji favorites. Android adds hardware dictation shortcuts, a Korean layout and configurable key height and hold delay. iOS adds opt-in hold-space dictation, live words and period-key punctuation. See the [platform guide](docs/hex-sync.md) for details and test coverage.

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
