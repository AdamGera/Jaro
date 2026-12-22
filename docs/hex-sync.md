# Desktop and keyboard changes

This tracks Jaro’s implementation against the Hex development range `d4dc5ca73..d36b0d6f4`. The mobile ports retain Jaro’s app identities, model choices and storage. Desktop uses Rust workers for speech processing, CLI operations, audio mixing and video editing. The existing platform hosts own device permissions, native controls and clipboards. The workspace and local engine still use React and Python.

## Capture and edit

Open **Annotate → Quick Access** to take a screenshot, import a picture or reopen a recording. With this pane active and the search cleared, press **⌘⇧1** on Mac or **Ctrl+Shift+1** on Windows and Linux for the screenshot menu. Press **⌘⇧2** or **Ctrl+Shift+2** for an area capture or the desktop portal picker. The existing Annotate recording shortcut still works outside the app.

On Mac, Windows and X11, enable **Settings → Annotate → System-wide screenshot shortcuts** to use these keys outside Jaro. On Mac, grant accessibility and screen recording access. On Windows and X11 the keys register together. If another application owns one, Jaro releases the other. On Wayland the screenshot actions are part of desktop shortcut approval. The desktop can decline a key or assign a different one. A shortcut opens the capture interface and expires if the workspace cannot open promptly.

- On Mac, turn on **Use macOS screenshot keys in Jaro** to capture a display with **⌘⇧3**, select an area with **⌘⇧4** or open the capture menu with **⌘⇧5**. Jaro intercepts these combinations only while enabled and running. It leaves system preferences untouched. Use Shift to draw a square, the arrow keys to nudge the selection or Space while dragging to move it.
- The Mac shortcut opens a Quick Access card for 12 seconds. Choose **Edit** to crop, cover or highlight a selection and undo up to six operations. Choose **Save copy** to keep the result in Quick Access.
- Screenshots stay in the local library until removed. They use the session gallery’s JPEG limits of 1,600 pixels per edge and 512 KiB. You can crop, mark up, combine, copy or export them. The original remains available when you save an edited copy.
- Open a recording and choose **Edit video**. Select a time range, adjust zoom and color, or add up to twelve independently timed masks and highlights. Reorder or remove layers before exporting. Trimming limits effects to the clip. Check the exported file before sharing it. Changing a clip leaves the original recording and its audio intact.
- On Mac, **Record camera for this take** records a separate video track with the screen. Camera capture is optional and requires camera permission. **Sharing the original can share camera footage** even when the player only shows the screen. Choose whether to include the camera in the edited export. You can also overlay an external MP4 or MOV in the workspace editor.
- On Mac, **Open in video editor…** opens a native window. Trim the clip, mix the audio tracks, select a camera position, adjust the picture or apply a timed mask. **Preview edits** renders up to five seconds from the selected start point using the export settings. Check anything outside that interval in the saved copy.
- Agent handoff uses an inline PNG contact sheet when available. The image stays subject to the existing size limit and destination rules.
- On Mac, recordings made with separate narration and computer audio preserve the default mix and both labelled source tracks. Sharing an original can share **all three tracks**. Use an edited export to share only the selected mix. Recordings that contain only one track support overall gain.

## Meetings and dictation

- Expand the Mac meeting capsule to pause or resume recording, or mute just the meeting mic. Pause removes time from the recording. Mute keeps the call track and its timing.
- **Meetings → Voice input → Exclude dictation from meetings** silences the meeting mic while Jaro dictation captures speech. This applies to new meetings. Sound already present on the computer audio track remains audible.
- Slack and Blood Slack share one desktop huddle rule. The microphone must stay active for about 20 seconds before Jaro offers or starts a recording. Web huddles keep their URL-based detection.
- On Mac, **Hide unanswered invitations** removes pending invitations from upcoming meetings, reminders and call matching. Declined meetings remain hidden.
- **Dictation → Voice input → My languages** accepts several hints. **Only my languages** limits detection on compatible local models. If the recognizer ignores the list, Jaro retries with a preferred language and excludes a forced result from English cleanup decisions. A real English test clip still produced English words with only French and Spanish enabled. Detection hints cannot ensure output in a particular language.
- On Mac, choose **Speech model** from the Jaro menu bar item to switch between installed local models. Use Settings for new downloads.
- **Raw shortcut mode** allows a separate activation gesture from normal dictation on all three desktops. Configure the raw shortcut first. On Mac, **Stop immediately in Toggle mode** cuts off the microphone on the second press. Hold mode keeps its usual short release delay.
- On Mac, **Backup microphone** opens the built-in microphone alongside an external input for failover. **Use names from the focused window** uses local OCR with screen recording permission. It sends up to 16 name hints to the local recognizer. **Translate held dictation** uses the local writing model for held takes. Locked and raw dictations keep the original language. Enable **Read translations aloud** for playback using a voice available on the Mac. Starting another dictation stops playback. A failed translation keeps the original text and skips playback.
- To release memory after one minute of inactivity, launch with `JARO_SPEECH_IDLE_SECONDS=60`. Values from 60 to 86,400 seconds override the existing managed speech worker timeout. An empty or invalid value keeps the default. The next dictation may take longer while the model loads.
- On Linux, select a connected headset labelled **AirPods Direct** under dictation microphones to try the Rust Bluetooth receiver. It opens for the duration of one take. If direct startup fails, Jaro attempts the ordinary system input and retains the saved choice. Paired and connected devices must advertise the Apple accessory service.
- On Wayland, **Use compositor shortcuts** opts into xx-hotkey-v1 when available. A denied binding is excluded from restore. A revocation disables automatic restore. Use the regular desktop portal on unsupported systems.
- Windows has separate [proxy settings for app updates and pinned model downloads](../desktop/portable/windows/README.md#optional-proxy-for-updates). The update watcher starts without opening a console.
- **Dictation audio limit** retains 1, 5, 10, 25, 50 or 100 recent clips. By default only the existing 24-hour expiry applies. Lowering the limit deletes older recordings immediately and keeps the text. Turning the limit off cannot restore removed audio.
- **Paste dictation audio into OpenCode** is off by default. On Mac, eligible pastes into the same OpenCode Desktop process include a 16 kHz mono WAV on the temporary local clipboard. OpenCode may forward it to a model provider. An unavailable, late or oversized recording falls back to text. Paste Last never adds audio.
- Search settings with **⌘K** or **Ctrl+K**. Display language and speech hints are independent. The workspace reads system text size on Mac activation or portable startup. Linux uses the GNOME desktop schema where available.

## Native CLI and local service

See the [Jaro skill](../skills/jaro/SKILL.md) for command details. The following commands are available in packaged desktop builds. Windows and Linux use the Rust library helper for tags, import staging and saved recording frame extraction. Replace ID with a meeting or annotation ID.

```sh
jardctl meetings tags add ID Design
jardctl meetings list --tag Design
jardctl meetings import ./interview.wav --language en
jardctl meetings retranscribe ID
jardctl history --limit 5 --compare
jardctl annotate zoom ID --at 00:01:12 --frames 3
jardctl annotate frames ID --from 5 --to 7 --fps 4
```

Import and re-transcription queue a new meeting with the configured provider, which may be hosted. The original transcript, tags and notes stay in place.

To process existing text, launch the desktop engine with `JARO_SDK_OUTPUT_PROCESSING=1`. Check the SDK capability `outputProcessing`. Use the existing authenticated desktop SDK connection to send a JSON request to `POST /api/sdk/v1/processing?process=global&language=en` with body `{"text":"hello comma world"}`. Read `processed` and `warnings` in the response. Only built-in steps in the default profile run. Scripts and rewrites are rejected. The limit is one request at a time, 65,536 characters and 256 KiB per body.

## Platform scope

The Mac build targets Apple Silicon and macOS 15.2 or later. The screen picker uses ScreenCaptureKit selection APIs introduced in 15.2. Compatibility on a physical Mac running 15.2 still needs verification. The [Android](../mobile/android/README.md) and [iOS](../mobile/ios/README.md) guides describe the keyboard features and opt-in experiments.

## Verification boundaries

Jaro retains its own interface, model choices and native hosts. These differences remain relevant when checking the Hex release notes.

- The workspace includes shared capture history and composition tools. The Mac shortcut card edits a single screenshot. Video effects remain editable during the current editing session. Exports are flattened copies.
- The Windows and Linux trays offer locally installed speech models while idle. The one-minute idle setting and Windows proxy settings use environment variables. The speech worker’s selected language list cannot guarantee the output language.
- Local audio-only speaker labeling uses Nemotron and a Rust word-to-speaker matcher. Direct AirPods capture starts on demand.

Local recordings and synthetic inputs covered media processing. Actual camera and backup microphone permissions, audio routing on real AirPods, a live LM Studio handoff, a managed Windows proxy, native Windows installation and physical mobile keyboards still need device testing.

## Earlier verification for this update

| Environment | Result |
| --- | --- |
| Apple Silicon, macOS 26 | 84 Rust tests passed across speech, CLI, media, meeting audio, shortcut and updater components. The opt-in Cohere Transcribe 2 test needs separate model and audio fixtures. Python discovery passed 802 tests and skipped 121. A separate installed-only model switch test passed. |
| Local Mac app bundle | Startup and signature verification passed. Real Rumble and Nemotron fixtures covered transcription, streaming, two speakers, recovery, retention and embedded helpers. The Rust worker loaded Rumble, unloaded it after 60 idle seconds and reloaded it on request. WebKit exercised the workspace, the translation playback setting and the refresh after a menu selection. After changing the speaker library’s install name, the final preview passed startup, signature checks and 52 focused speech tests. The 30 fps video test checked contact-sheet timestamps to within one frame. |
| Debian ARM64 in Docker | 354 tests passed with two skips. After the model proxy changes, all 106 update and call tests passed in a focused rerun that overlaps this count. A separate Xvfb recording interruption test passed. All 22 Rust AirPods tests passed, including a socket-pair simulation of the headset. The Wayland test server exercised grant, denial, repeated key presses, restart and revocation. Some cases overlap the Mac suite. |
| Windows x64 | Cross-build passed. Nine Rust tests, a DLL smoke test, tag listing and file staging ran under Wine. Wine reported a 32-bit setup warning under Rosetta. Native Windows hardware, permissions and installer behavior remain unverified. |
| Android, JDK 17 | 614 debug, 617 preview and 614 release unit tests passed. Debug APK signature verified. |
| iOS 26.5 simulator | 1,034 passed and 4 skipped. The simulator used a temporary cleanup model fixture. No physical keyboard device testing or store signing was performed. |

On the Apple Silicon test host, 100 warm authenticated Rust processing requests for 1,000 characters of French text took 0.71 ms at the median and 1.09 ms at the 95th percentile. The stereo PCM split and mix benchmark used 100 ms blocks and four runs of 10,000 calls. Best per-call times were 2.19 µs with Rust and 23.86 µs with NumPy. These measurements exclude microphone, speech recognition and paste latency.

For a synthetic batch of 72 word spans over 100 blocks of eight-speaker probabilities, median assignment time over 200 warm runs was 0.096 ms with the packaged Rust helper and 0.671 ms with the NumPy implementation. Both assigned the same labels. This measurement excludes neural inference.
