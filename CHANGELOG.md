# Jaro release notes

## 0.0.20

### Windows 11 x64 beta

- Try system-wide dictation, local transcription, meeting recording, and the Annotate workspace for screen recordings with narration.
- Dictation gives slower editors more time to read pasted text and restores the previous clipboard when it still owns it. Bluetooth start cues can wait for usable microphone audio.
- Dictation and command output can complete while History saves in the background. Clear History and new takes are processed in order.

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
