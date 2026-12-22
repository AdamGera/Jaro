# Sessions and Meetings

A Meeting is a Session with call metadata and meeting controls. On macOS, Windows, and Linux, **New session** and **Record Meeting** use the same live transcript format, finalization pipeline, session library, and review workspace. Browser recordings use the same engine and review workspace with browser microphone capture.

| Layer | Shared behavior |
| --- | --- |
| Audio | The [macOS helper](../desktop/capture/), [Windows capture adapter](../engine/windows_capture.py), and [Linux capture adapters](../engine/linux_capture.py) handle OS permissions and devices. Use the synchronized mix for transcription and speaker labels when both inputs are active. Preserve the original tracks when the capture adapter provides them. The browser uses the microphone APIs in [`src/audio.ts`](../src/audio.ts). |
| Live transcript | Use Rumble2 Flash and the same timestamped turn format. The macOS bridge and the Windows and Linux engine save complete preview blocks to a rolling transcript. The browser can stream microphone samples to the same engine. |
| Finalization | Both recording paths enter `accept_audio` and `process_saved_audio` in [the engine](../engine/server.py). Use the saved audio for final transcription and Nemotron speaker labels when enabled. [Optional Gemini processing](gemini-transcription.md) changes only the meeting speech recognition step. [`SessionStore`](../engine/session_store.py) commits each final transcript block and its checkpoint together. After a restart the engine resumes an accepted recording under the same ID. Provisional text stays readable while the final pass runs. |
| Workspace | [`ResultsPanel`](../src/components/results-panel.tsx) and [`TimedTranscript`](../src/components/timed-transcript.tsx) share turn grouping, speaker bubbles, pause dividers, and search. The workspace uses the same playback, notes, and Overview for both recording types. It refreshes as finalization advances. |

Meeting-only behavior belongs in metadata, policy, or controls. Examples include call detection, automatic titles, transcript editing where available, exports, and retention. Existing recordings with **You** and **Them** speaker names keep those labels. Live transcript visibility does not disable the meeting excerpt used by Copy New and Copy All. **Open in Jaro** on a recording card shows the active meeting’s Conversation while recording continues.

With an empty **Meetings** list, **Before your first meeting** puts call detection and default call behavior next to **Record Meeting**. On macOS, the same panel offers system audio permission and calendar connection. These controls share their settings with **Open Meeting Settings**. When macOS refuses recording, open its privacy settings and retry from the Meetings pane.

On macOS, connect Calendar and turn on **Settings → Meetings → Calendar → Show upcoming meetings in the menu bar** to see the next five meetings from your included calendars in the Jaro menu. Selecting a meeting with a call link joins the call. The menu switch and Calendar reminders work independently.

Choose **Meetings → Import audio…** to turn an existing audio file into a meeting. Jaro keeps the original file in its local library and uses the same transcription, speaker labels, notes, exports, and retention as a recorded meeting. If processing is interrupted after Jaro accepts the file, it resumes from the saved audio. **Open audio** on Home imports an ordinary Session.

Open a saved Session or Meeting while it is processing from the sidebar, Meetings, or search. You can play the saved audio, read available text, and continue writing in **My Notes** as the transcript finishes. Copying from the Meetings list and moving the item to Trash become available after finalization.

On macOS, Jaro tries to reload the workspace after its WebKit process stops. If it stops again, choose **File → Reload Workspace** to reopen the current recording view. Native recordings continue while the workspace reloads.

Under **Settings → Meetings → Recording**, enable **Choose meeting audio** to limit computer audio to one playback device. The switch starts off. You can change the device during a meeting. If it disconnects, Jaro records silence on the computer-audio track and keeps the microphone on the same recording clock. On macOS, choosing a specific device requires System Audio Recording permission.

On macOS, Windows 11, and Linux with PipeWire and `pipewire-bin`, you can also select an app under **Apps playing audio**. Start playback in the app so it appears in the list. Jaro keeps the selection if the app pauses or quits and resumes capture when that app plays audio again.

If Stop is requested while a meeting is still starting, Jaro holds it for that recording. `jardctl meetings status` reports `stopping` while capture closes. A repeated Stop leaves the current save in progress, and Record returns busy until Jaro accepts the recording.

A new meeting that finishes with no detected speech moves to Trash with its audio and source tracks. Jaro keeps named meetings, meetings with speech in the live preview, and meetings with personal notes or an open notes draft. If Trash is unavailable, Jaro retains the archive locally and retries the move. Ordinary Sessions remain in the library.

When Nemotron assigns a mixed meeting a single speaker, Jaro can use the original tracks to identify clearly separate stretches of speech. The fallback requires aligned words and independent activity from both tracks. It labels those turns **Microphone** and **Computer audio** in the transcript and speaker analytics.

In a saved Session or Meeting, open **Timeline** and choose **Copy section** next to a chapter. The clipboard contains the chapter heading, its description, and the matching transcript with timestamps and speaker labels.

Run `jardctl meetings chapters latest` to list saved chapters, then `jardctl meetings show latest --chapter 2` to print one as Markdown. Use `sessions` in place of `meetings` to include other recordings. Both commands accept `--json` and work with Jaro closed. MCP clients can call `get_chapters` and pass a returned chapter number to `get_transcript`. Chapter offsets are in seconds. A chapter with a null end continues to the end of the transcript.

Choose **Copy agent prompt** in the workspace toolbar for a saved Session or Meeting, or while viewing an active Meeting. Paste it into your agent chat to give it local CLI and MCP instructions for that recording. The clipboard contains the recording ID and commands. The agent reads the transcript through Jaro when you ask.

When a recorded meeting's transcript is ready, its card can open that meeting directly, copy its transcript, or copy its agent prompt. The card stays open while you hover over it. Linux desktops that use system notifications show these actions in the notification.

During a meeting on Windows or Linux, the recording card can copy the timestamped transcript so far or an agent prompt for that meeting. Use **Stop & Save** on the same card when you are done.

Jaro preserves external edits to managed Markdown. If an editor saves while a descriptive filename is changing, both filenames may remain so the edited copy stays available.

Automatic meeting expiry moves the library recording to Trash and keeps exported transcripts and notes in their folders. Choosing **Move to Trash** on a finished meeting also moves its unchanged automatic exports.

## Platform entry points

| Platform | Capture and save |
| --- | --- |
| macOS | The native recorder writes staged audio. The [macOS bridge](../desktop/mac_bridge.py) uses the same staged preview and submission endpoints for Sessions and Meetings. |
| Windows and Linux | Both flows use `/api/portable/recording` for start, preview, and finish. The portable engine selects the OS capture adapter and carries the recording ID from the draft into the saved library entry. Detected calls use the same start and finish functions. |
| Local browser | The browser sends microphone blocks to `/api/transcribe` for live preview and uploads the recording through `/api/transcribe-file` for the final pass. Browser live preview is kept in the open workspace while the upload starts. |

Capture adapters can choose different devices for a call. A regular dual-source Session follows the default playback output on Windows and Linux. A Meeting can also capture audio from a call app using a different output. On macOS, Windows, and Linux, both combined Sessions and Meetings retain the original microphone and computer-audio tracks. Use the audio player to listen to either source or the mix. The synchronized mix drives the timestamped final transcript and speaker analysis.

On Windows and Linux, the live meeting card shows which audio source is reconnecting and clears the warning when it comes back. You can keep recording, open Conversation, or stop and save from the same card.

After an unexpected shutdown on Windows or Linux, Jaro recovers new Sessions and Meetings when the speech model is ready and the recorder is idle. It uses the saved language and speaker settings and attaches any saved My Notes. If Jaro cannot import a recording automatically, Home offers recovery for available audio. Older Session drafts can also be recovered from Home.

When the microphone picks up a clearly matching, delayed copy of computer audio, Jaro reduces that echo for live and final transcription and speaker analysis. Playback and exports use the saved audio. An interrupted finalization resumes with the audio policy it started with.

If macOS grants access to only one input for a combined Session, choose **Record with available audio** in the permission dialog. Both tracks remain on the same recording clock. When you choose to proceed without Mac audio access, its track stays silent for that take.

During a combined capture, Jaro keeps recording the available input while the other reconnects. The missing input contributes silence on the same recording clock. The live workspace identifies the unavailable source. If macOS denies Screen & System Audio Recording permission mid-session, you can save the recording with the microphone audio captured so far.

On macOS, if an app or output device selected for meeting audio closes or disconnects, its track stays silent until that source returns. The microphone keeps recording throughout the gap.

## Saved screen annotations

Open the action menu next to a saved annotation in **Sessions**. **Copy for Agent** copies the saved context and narration. Jaro for macOS also includes the contact sheet when available for rich-text paste. **Show in Finder** or **Show in folder** opens the capture’s saved location from the desktop app.

Open a tile under **Overview → Images** to copy or save that image. An older contact sheet yields the tile you opened. Saving writes a separate file outside the library.

Choose **Open in Preview** on macOS or **Open in system viewer** on Windows and Linux to open a temporary copy. Use **Save image…** for a copy you want to keep.

Choose **Compose image…** to layer other session images or files over the selected image. You can also paste or drop an image onto the canvas. Move, resize, reorder, or remove layers, then copy, save, or open the result as a single PNG. The original images stay in the gallery.

Use **Pen**, **Arrow**, or **Rectangle** to mark the image. Choose **Text** and click where you want a label, or press Enter to place it in the center. Press Enter or Escape to finish the label. The layer picker lets you reorder or remove marks and images. Undo and redo include markup.

Choose **Crop** and drag over the area you want to keep. Use the arrow keys to move the selection, or hold Shift while pressing an arrow key to resize it. **Apply crop** sets the exported area for the composition, including **Add to Images**. To restore the full image, choose **Reset crop** and apply it. Undo and redo include both crop and layer edits.

Choose **Add to Images** to attach the finished composition to the session. The gallery stores it as a JPEG. **Send to your agent** includes it with the session’s other images and saved context.

**Move to Trash** archives the available recording, narration, images, and saved notes before removing the session from Jaro. Save any outstanding Notes or Overview drafts first. If the desktop Trash is unavailable, the annotation stays in the library.

## Add a recording feature

1. Implement common capture, transcription, storage, and workspace behavior once in the layer that owns it. Route both **New session** and **Record Meeting** through that layer.
2. Use input mode and available tracks to select audio behavior. Use meeting metadata for call detection, meeting preferences, exports, and retention.
3. Put OS-specific capture, permissions, and device recovery in the platform adapter. Keep the shared session ID, timed transcript, speaker activity, audio tracks, and workspace contract when porting the feature.
4. Verify both entry points on every affected platform. Include an existing saved recording when changing the data contract, and distinguish fixture coverage from installed-app and hardware verification.

iOS and Android currently use their native keyboards for dictation. If either app adds a recording workspace, adopt the same Session and Meeting contract and use the platform's capture adapter.

## Verify a desktop build

- Run the same checks for a microphone-only Session, a Session with microphone and computer audio, and a Meeting. Toggle Live, stop and keep the workspace open through finalization, then check search, playback, and interrupted recording recovery.
- Check recovery before and after Stop. An interrupted capture can be recovered from its draft. On Windows and Linux, check a draft whose native WAV header still declares an earlier length. Recovery should retain every complete sample written to the mix and align both saved source tracks to it. For audio already saved to the library, restart after a final transcript block has committed and verify that processing resumes under the same ID without repeating text. Check that the original audio and My Notes remain available.
- For mixed audio, feed distinct speech to each input. Play the original tracks and check that the final transcript, speaker timeline, and speaking time use the timestamps from the combined recording.
- On Windows and Linux, choose **Download models** on Home or use `jardctl model install --all` before testing the Quick Brief and Overview. For an offline install, pass `--from` with a complete local model cache, including the platform's writing runtime archive. Check `jardctl model status --all` before running the recording test. A speech-only setup can verify transcription and playback.

The [portable recording preview fixture](../tests/test_recording_preview.py) exercises the Windows and Linux recording endpoints with synthetic inputs. It checks Live, the rolling transcript after Stop, repeated save requests, and preservation of the mix and original tracks. The [checkpoint fixture](../tests/test_transcription.py) uses FFmpeg and a stub speech model to verify restart behavior for microphone recordings and mixed meetings, including the older meeting chunking format. Use native desktop runs to verify audio permissions, device selection, and microphone and speaker capture.

```sh
PYTHONPATH=engine:tests uv run --locked python -m unittest -v \
  test_recording_preview \
  test_transcription.DecoderCacheTests.test_session_and_mixed_meeting_resume_their_persisted_chunking_policy
```
