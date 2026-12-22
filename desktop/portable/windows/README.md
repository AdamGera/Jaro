# Windows x64 desktop package

## Optional proxy for updates

On a managed Windows network, set `JARO_WINDOWS_UPDATE_PROXY` to the trusted intranet HTTP proxy’s `host:port` before launching Jaro. Only use a proxy authorized by your organization. Windows may use your signed-in identity after a proxy challenge. The update helper requests Negotiate first and can use NTLM if that is the only supported choice. It leaves the [Windows intranet logon policy](https://learn.microsoft.com/en-us/windows/win32/winhttp/authentication-in-winhttp#automatic-logon-policy) in force for that retry. Leave the variable unset for the regular update client.

This setting covers Jaro release checks and installer downloads. Redirect restrictions, installer checksums and publisher verification still apply.

### Optional proxy for model downloads

Set `JARO_WINDOWS_MODEL_PROXY` separately to a trusted intranet HTTP proxy in the same `host:port` format. The model installer uses the same Windows sign-in flow for pinned speech, speaker, cleanup and local writing assets. It accepts a limited set of GitHub and Hugging Face destinations. A rejected redirect or proxy failure stops the transfer. Retry to resume a partial file. The installer checks the expected byte count and SHA-256 digest before installing the file.

Neither variable configures transcription providers or user scripts. Leave both unset to keep the standard download clients.


This installer targets Windows 11 x64 and installs for the current user. Jaro uses the system Microsoft Edge WebView2 Evergreen runtime. If it is missing, the launcher can open Microsoft's download page. [Microsoft Edge WebView2 downloads](https://developer.microsoft.com/en-us/microsoft-edge/webview2/#download-section)

The speech runtime requires the Microsoft Visual C++ x64 Redistributable. If it is missing, the launcher can open Microsoft's download page. [Microsoft Visual C++ downloads](https://learn.microsoft.com/cpp/windows/latest-supported-vc-redist)

Build the web workspace with `bun install --frozen-lockfile` and `bun run build`. Use Native SDK CLI 0.11.1, Zig 0.16.0 and Rust with edition 2024 support for the desktop host. On a Unix build machine install the Rust target with `rustup target add x86_64-pc-windows-gnu`.

```sh
python desktop/portable/build.py windows
# Run the codec build on Linux with MinGW x64 C and C++, Meson, Ninja, pkg-config, make, and xz.
bash desktop/build-tools/build-codecs.sh "$PWD/desktop/out/portable/windows/codecs" windows
python desktop/portable/windows/package.py \
  --host desktop/out/portable/windows/bin \
  --sdk "$NATIVE_SDK_PATH" \
  --python-archive /path/to/python-3.13.17-embed-amd64.zip \
  --codecs desktop/out/portable/windows/codecs/ffmpeg-7.1.1 \
  --out desktop/out/portable/windows/installer
```

`NATIVE_SDK_PATH` points to the installed `@native-sdk/cli` package directory. Use a build Python with pip for staging. The builder verifies the upstream CPython archive, targets pinned Windows CPU wheels, and accepts `--wheelhouse /path/to/wheels` for offline builds. [CPython 3.13.17](https://www.python.org/downloads/release/python-31317/)

Run Inno Setup 7.1.1's `ISCC.exe` with the staged `setup.iss` path to produce the installer in the stage's `output` folder. [Inno Setup compiler](https://jrsoftware.org/inno-setup/documentation/topic_compilercmdline.htm)

Keep **Open Jaro** selected when finishing Setup, or open Jaro from Start to begin guided setup. It prepares the local models, points you to **Privacy & security → Microphone** if desktop microphone access is off, and lets you practice with your dictation shortcut.

Choose **Pause download** in setup to stop the transfer and keep the files already downloaded. **Resume download** remains available when you reopen Jaro. If the server cannot resume one file, Jaro downloads that file again and verifies the complete model set before activating it.

Open a new terminal after Setup to run `jardctl` by name. Setup adds Jaro's stable `bin` folder to your user PATH and removes that entry on uninstall. For clients that ask for an absolute path, use `%LOCALAPPDATA%\Programs\Jaro\bin\jardctl.exe`. For an offline install from a pinned model cache, run `jardctl model install --all --from` followed by the cache path.

Choose **Settings → Dictation → Replay setup** or run `jardctl onboarding reset` while Jaro is running. The tour checks your existing models, microphone access, and shortcut. You can skip practice or finish setup later.

Run `jardctl start` to open Jaro from a terminal, or `jardctl start --hidden` to start in the background. If Jaro is already running for the selected library, the command reports that it is running.

Run `jardctl quit` to close the workspace and stop the local engine. Finish active captures and close other Jaro windows or browser tabs first. An open desktop workspace saves its drafts before acknowledging the command.

Run `jardctl restart` to save open drafts, close Jaro, and reopen the workspace with the same library. The same conditions as `jardctl quit` apply. If Jaro is closed, `restart` opens it.

If you installed Rumble2 Flash alone, use **Settings → General → Local models** in the desktop app to add speaker labels, word timing, and writing support. Speech remains available during setup.

If the installed models fail to start, choose **Repair models**. Jaro checks the pinned files and reuses verified copies. You can also quit Jaro and run `jardctl model install --all --repair`. Add `--from` followed by the cache path to repair from an offline cache.

Opening Jaro again brings its running window forward, including when it is minimized. The running engine keeps ownership of the library and any active recording.

**Settings → General → Application → Launch at login** registers Jaro to start in the background when you sign in. It starts off. If you already enabled a dictation shortcut and installed the speech model, dictation can be ready before you open the workspace. Open Jaro from Start to show the workspace. If Windows has turned off the startup entry, use **Open Startup Settings** in Jaro to reach **Settings → Apps → Startup**, then turn on Jaro there.

With Jaro running, use `jardctl launch-at-login` to read the effective setting, or add `on` or `off` to change it. If Windows requires approval, the command reports `approval` and points you to Startup settings.

Close the workspace to keep Jaro in the notification area when the tray is available. From its menu you can open Jaro, record or save a meeting, copy the last transcript, or quit. Closing the workspace exits if Windows cannot register the tray.

For a Session recorded from Home, Jaro follows changes to the Windows default microphone and playback device. It starts the replacement before closing the old stream. When recording both sources, Jaro can start with either input and shows which source is unavailable or reconnecting. The working source keeps recording. The missing track stays in sync and fills with silence until its input returns. Jaro also retries a microphone that stops sending audio while Windows still lists it as connected.

For Sessions, Meetings, and screen recordings, Jaro also retries a computer-audio stream that delivers 15 seconds of all-zero audio after carrying sound. A playback stream that goes idle can stay open until playback resumes.

Open **Meetings → Record Meeting** to capture your microphone and computer audio across active playback devices, including a headset selected by the call app. Use **View live transcript** during capture and **Stop & Save** when finished. The final transcript uses Rumble2 Flash and Nemotron on the mix. The session keeps the microphone and computer audio tracks and offers Markdown and subtitle exports. Interrupted meetings can be recovered from Home.

In **Settings → Meetings → Recording**, turn on **Choose meeting audio** and select an app or playback device. Start playback in an app to find it under **Apps playing audio**. You can switch during a recording. If the selected app quits or the selected device disconnects, the computer-audio track records silence until it returns or you select another source. The microphone continues on the same recording clock.

When a detected call changes outputs, Jaro keeps recording from the working call output until the replacement starts. If no call output is working, Jaro uses available computer audio while it keeps looking for the call output.

If a Meeting loses its microphone or all computer audio, Jaro shows a reconnecting warning and keeps recording the other source. This includes a microphone that is still connected but has stopped sending audio. The microphone warning stays visible until the recording receives audio from that device again. You can still use **Stop & Save** while either source is reconnecting.

Use **New session** for a regular recording. Sessions and Meetings share the same workspace, and saved recordings resume transcription after a restart from their last committed checkpoint. See the [shared recording workflow](../../../docs/recording-workspace.md).

In **Settings → Meetings**, control local Qwen titles and summaries, meeting retention, audio retention, and optional microphone processing. StuPASE and microphone boost start off. Processing changes the audio used for recognition and keeps the original audio available for playback. Jaro uses the Recycle Bin for expired meetings and retains the archive locally while a transfer is pending.

With Jaro running, use `jardctl meetings record --title "Design review"` to record
your microphone and computer audio. The title is optional. Use `jardctl meetings status`
to check the recording, `jardctl meetings stop` to save it, and
`jardctl meetings copy-last` to copy the active transcript once speech is available.

Run `jardctl meetings watch` to receive the ID of each meeting as its final transcript commits. Each event is one JSON line. Use `jardctl meetings show <uuid>` to read the saved recording details. One watcher can connect to the running app at a time.
Before then, Copy Last uses the latest finished transcript. With the engine running,
`jardctl meetings show <uuid>` and `jardctl mcp` can read available live speech while
the workspace is closed.

While the recorder is closing, status reports `stopping` for the same meeting.
Record returns busy, and a repeated Stop leaves the current save in progress.

If Jaro exits during a meeting, the CLI and MCP can read the last saved timed
transcript while the app is closed. `jardctl meetings list --no-in-progress` includes
interrupted meetings and filters out active recordings. On restart, Jaro resumes
meeting recovery under the same ID once the speech model and recorder are ready.
If the draft cannot be imported automatically, use **Recover** on Home.

Use `jardctl meetings list --json` to get the full meeting UUID,
then `jardctl meetings delete <uuid>` to move a settled meeting to the Recycle Bin.
Add `--json` to check whether delivery is pending.

Under **Detected calls**, turn on offers and choose Ask, Always record, or Never offer per supported app or site. The desktop panel can offer to record, stop and save, or keep recording even while the workspace is closed and the login engine is running. Starting from the desktop uses automatic speech language detection.

Open **Options** from a recording offer to choose **Never offer** for that app or site. When **Always record** is available, it starts this recording on request and saves the rule for future calls. Opening or canceling the options leaves the policy alone.

While a supported browser holds the microphone, Jaro checks its visible windows for call sites such as Google Meet and Microsoft Teams. A recognized address can use the site's **Always record** setting. A title-only match needs confirmation, and an unidentified call uses the browser's Ask or Never offer setting. Web Teams shares the desktop Teams policy. Jaro only saves the service name with the meeting.

When you record a detected call, Jaro follows the playback devices used by the process holding the call microphone. If that process only records, Jaro follows the other audio processes from the same app or browser. If Windows cannot identify or open any of those outputs, Jaro can fall back to the available playback devices. Manual meetings continue to capture across active playback devices.

When **Stop when the call ends** is enabled, automatically started meetings keep recording while the call app uses the microphone or plays audio. When both stop, Jaro gives you 30 seconds to use **Keep recording**. A confirmed switch to another Google Meet room can also start the countdown. Resuming call audio after a quiet period or returning to the recorded room cancels the associated countdown.

Use **Settings → Dictation → Voice input** to choose a dictation microphone. Jaro follows the system default until you select one, and falls back to the system default for a take if your selected microphone is unavailable at startup.

**Noise cleanup (StuPASE)** and **Boost microphone (+6 dB)** are independent and both start off. Cleanup downloads 2.3 GB of model weights on first use and runs locally before transcription. Boost applies a peak limiter and stays active if cleanup is unavailable. These settings apply to system-wide dictation, and History keeps the original microphone audio.

Choose **Top**, **Bottom**, or **Off** under **Settings → Dictation → Feedback** to place the recording indicator. It stays above the focused app while Jaro listens or processes speech and lets clicks reach the window underneath.

The visible indicator exposes **Recording** and **Transcribing** to screen readers and announces each phase without moving focus.

Use the same section to mute dictation cues, choose a sound style, preview its start sound, or set cue volume. Jaro uses the default playback device.

Under **While dictating**, choose whether to leave playback alone, mute or lower other apps already playing on the default output, or pause compatible media players. Jaro resumes the players it paused if they are still paused on the same item.

Jaro asks Windows to prevent idle sleep while it records dictation, audio, or video. When recording ends, Jaro releases the request and Windows resumes its usual power policy.

Press **Escape** to discard a hands-free take or cancel a take that is still processing. **Cancel dictation** in **Settings → Dictation** is also available while Jaro starts, listens, or processes the take.

Add names and alternate spellings with **Vocabulary** under **Voice input**. Enter whole-phrase rules such as `kitchen table => studio desk` under **Settings → Dictation → Output and vocabulary corrections**. Rules apply to new system dictations and can hold up to 4,000 characters. History shows the corrected text and keeps the original audio.

In **Settings → Dictation → Output and vocabulary corrections**, assign **Dictate without processing** to a separate shortcut. It starts unassigned and uses your current shortcut mode. The original Rumble2 Flash transcript goes to the active field and appears as **Raw** in History. **Paste Last** inserts that text verbatim.

Use **Settings → Dictation → Shortcuts** to choose **Left Alt**, **Caps Lock**, or a chord such as **Ctrl+Alt+F9**. Jaro uses Caps Lock for dictation without changing its lock state while that shortcut is active. **Hold** is the default. Choose **Tap to start and stop**, **Hold or double-tap**, or **Double-tap only** for hands-free dictation. Tap the shortcut to finish a hands-free take. If the destination field changes, use **Copy last** to recover the transcript.

In Jaro’s desktop window, edit a dictation shortcut and choose **Record mouse button**. Press the button with any modifiers you want, release it, then choose **Save**. Press Escape to cancel. You can also enter **Mouse 2** for right click, **Mouse 3** for middle click, or **Mouse 4** or **Mouse 5** for the side buttons. Combine a button with a modifier, such as **Shift+Mouse 4**, to keep its usual action when pressed alone. **Mouse 1** needs a modifier. The same bindings work for **Dictate without processing**.

Enable the shortcut in **Settings → Dictation**. Jaro remembers your choice and reconnects after restart once the speech model is ready. If the listener cannot start, choose **Enable shortcut** to retry or **Disable on launch** to clear the saved preference.

When the global shortcut ends a take, Jaro keeps 200 ms of audio for the last syllable. If you're still speaking, it waits for a pause for up to 600 ms total. Stopping from the workspace ends capture immediately.

If the microphone stops delivering audio mid-dictation, Jaro transcribes what it heard and copies the text to the clipboard. You can review it in **Dictation → Saved dictations** when History is enabled, or use **Copy last** if the clipboard was unavailable.

You can start another dictation while Jaro processes the first. Results finish in order, and paste waits until the microphone closes. If focus leaves a take's original field, that transcript stays available in History when enabled.

If you dictate with the Windows desktop or taskbar focused, or with no active window, Jaro leaves the transcript on the clipboard for a manual paste as long as the destination stays the same. These copies are excluded from Windows clipboard history and cloud sync.

Back-to-back dictations in the same field join with a space and sentence-aware capitalization. **Paste Last** can continue the same text. Typing, clicking, or switching focus ends the join. History keeps each take's own transcript.

Tap **Ctrl+Left Alt+V** to paste the last dictation. Hold the shortcut for about 200 ms to preview recent dictations. Use the arrow keys or click a row to read the full text. Choose **Paste** or press **Enter** to insert the previewed text into the original field, or choose **Copy** to put it on the clipboard. **Esc**, a click outside the picker, or a change in focus dismisses it. With History off, the picker can show the last dictation from the current run.

Windows can block automatic paste into an app running as administrator. When the clipboard is available, Jaro keeps the dictation there and shows and announces a notice so you can paste manually. If the clipboard is unavailable, use **Copy last** in Dictation to recover the text, even with History off. [Windows input security](https://learn.microsoft.com/en-us/windows/win32/api/winuser/nf-winuser-sendinput)

In the same section, choose **Language** to give Rumble2 Flash a spoken-language hint for system-wide dictation. **Detect automatically** is the default.

With Dictation History on, open **Dictation → Saved dictations** and select an entry to play its original microphone audio for up to 24 hours. Dictation text follows your History retention setting. Deleting an entry or clearing History also deletes its audio.

Use `jardctl history --text` to read retained dictations or `jardctl history clear --yes` to clear them and reset Paste Last. Clear also resets Paste Last when History is off.

With Jaro running and the dictation shortcut enabled, use `jardctl dictation start`, `stop`, `toggle`, `cancel`, or `paste-last`. Pass `--raw` to `start` or `toggle` to skip output processing. `jardctl dictation stop --print` sends the transcript to stdout and saves it as **Printed** when History is on. It leaves the focused field, clipboard, and Paste Last unchanged. Use `--json` for structured output. A silent take exits with code 4.

On Home, open **Record screen** and turn on **Microphone narration** or **Computer audio** to include those inputs. For narration, keep **System default** or choose a microphone for the recording. If that microphone is disconnected before you start, choose another input. Pick a **Display** or **Window** to record. With both audio sources enabled, Jaro saves the two sources and their mix in the MP4 and uses the mix for local transcription. Choose **Stop and save** to open the recording in Sessions. If Jaro closes during capture, reopen it and choose **Recover** under **Interrupted screen recording**. Jaro restores the saved video and aligns the audio that reached disk using its recorded start time. [Windows Graphics Capture](https://learn.microsoft.com/en-us/windows/apps/develop/media-authoring-processing/screen-capture)

Jaro checks Media Foundation encoding before starting a screen recording and uses its bundled OpenH264 encoder if that check fails.

Screen recording follows the Windows default playback device. Narration follows changes to the default microphone when **System default** is selected. A named microphone stays selected for the take.

If an audio source disconnects during screen recording, Jaro keeps recording and tries to reconnect it. That source’s track is silent during the gap. A selected microphone keeps its own track when it returns.

In **Settings → Annotate**, enable the global shortcut. Press **Ctrl+Alt+Shift+F10** to record the display under the pointer with microphone narration. Tap it again or click **Stop & Save** on the recording control. Hold the shortcut during a recording to draw on the display, then release it to keep recording. You can choose a different shortcut independently of dictation.

With Jaro running, `jardctl annotate start` records the display under the pointer with microphone narration. Use `jardctl annotate targets --source window` to list window IDs, then run `jardctl annotate start --source window --target <id>`. For an area, use `--source area` and select it in Jaro. Run `jardctl annotate status`, `jardctl annotate stop`, or `jardctl annotate cancel` to check, save, or discard the active capture. Bind `jardctl annotate toggle` to one key to start the default display capture and press it again to save. A second press while the picker is open leaves the picker open.

Choose **Area** to record part of a display. Select the display, drag on its preview, and choose **Record area**. **Refresh preview** gives you three seconds to switch windows. Jaro records the selected area in display pixels.

During a display or area recording, choose **Toggle pen** in the floating recording controls or **Draw on screen** in the workspace. The floating controls stay clickable while you draw. Choose **Toggle pen** again, press Esc, or right-click in the drawing area to finish drawing while the recording continues. **Stop & Save** saves the recording with its timed strokes.

For a window recording, **Stop & Save** appears on the selected window’s display. Use **Draw** in the workspace to annotate the preview for window recordings or when the desktop pen is unavailable. **Done drawing** closes the preview. Strokes fade after you lift the pointer and appear in the saved MP4. Completed strokes stay with an interrupted recording and are included when you recover it.

If the window closes or its video stream ends unexpectedly, **Manage screen recording** shows the reason and offers **Save recording** when it has playable video.

Open **Images** in the saved recording’s **Overview** to review sampled frames. Select a timestamp to jump in the video or choose **Save contact sheet** to download the PNG.

In Jaro’s desktop window, choose **Save video…** for a full MP4 copy, or choose **Trim video**, set the range, and preview it. **Save clip…** opens the system save dialog. The trimmed copy includes the drawings and all saved audio tracks.

Choose **Export annotation…** to save a `.jaroannotation` folder with the timestamped narration, strokes, and available media and images. The export keeps the original capture in Sessions.

In **Settings → Annotate → Storage**, choose a folder for future captures, reveal it in Explorer, or return to the Session library with **Use Default**. Existing recordings and interrupted takes keep their original destination. If that drive is disconnected, reconnect it to finish recovery or access those recordings. Windows applies the selected folder's permissions. With Jaro running, the same controls are available through `jardctl annotate storage`.

In a saved session’s **Overview**, open **Add images** to capture a window, display, or area. Display screenshots wait three seconds so you can switch windows. For an area screenshot, select and save a crop of the preview. The image appears in that session’s gallery.

In the Jaro desktop window, open **Send to your agent** beside **Images**. Choose Claude Code, Codex, OpenCode, or T3 Code. Select an existing chat and choose **Send context** to share the saved overview, transcript, My Notes, and gallery images.

Install and sign in to the agent you use locally. OpenCode uses its running v2 service. Claude Code, Codex, and T3 Code use their Windows command-line tools. T3 Code receives paths to image files on this computer. For screen annotations sent to OpenCode, **OpenCode deliveries** shows the receipt and any available Undo or correction action.

When you stop an annotation from the desktop shortcut or CLI, Jaro can identify the active app or a verified browser site. In the OpenCode picker, select a chat and choose **Remember destination** to suggest it for future matching annotations. Confirm suggested sends with **Send context**. Choose **Forget** to remove the suggestion.

Open **Settings → Annotate → Manage rules → Add rule** to set up a suggestion before recording. Enter a website domain, a project path such as `github.com/org/repo`, or an app’s executable name such as `ReviewPad.exe`. Then choose an OpenCode chat. Paths match at folder boundaries, and the most specific path wins. Shared services such as GitHub require a project path. Use **Change chat** to update an existing rule. You can remove a suggestion even when OpenCode is closed.

Select **Send automatically** on a saved rule to send future matching annotations. Jaro shows the chosen chat and a three-second countdown after saving the narration. Hover to pause or choose **Cancel send** to keep the annotation in Sessions. Sending requires a visible countdown panel. Run `jardctl annotate route ID` to check its state or add `--cancel` to cancel a pending send.

After OpenCode queues the annotation, the desktop panel offers **Undo send** for five seconds. Hover to keep the button available. The delivery receipt in Sessions and `jardctl annotate undo RECEIPT` can withdraw the annotation while it is still queued, for up to ten minutes.

Choose **Terminal folder** and enter a local drive path such as `C:\work\project`. Stop the annotation with `jardctl annotate stop --from-project` from a Windows shell in that folder or one of its subfolders. Jaro uses the working folder to suggest a chat, and you confirm the send in the gallery.

Choose **Project’s newest chat** to follow the most recently updated open chat in a project, including related Git worktrees. Enter an absolute path as OpenCode sees it. Use a drive path such as `C:\work\project` for native OpenCode or a Linux path such as `/home/user/project` for OpenCode in WSL.

To use OpenCode in your default WSL 2 distribution, turn on **OpenCode in WSL** in **Settings → Annotate → Agent destinations**. The distribution needs `/usr/bin/python3`. When the WSL service is unavailable, the picker can show a native Windows OpenCode service. If you already selected a WSL chat or have a WSL delivery receipt, that action stays tied to its original service. [Microsoft’s WSL commands](https://learn.microsoft.com/en-us/windows/wsl/basic-commands)

From the CLI, use `jardctl annotate destinations` to get the chat and service IDs. Run `jardctl annotate send latest --to SESSION --service SERVICE` to send the latest annotation’s narration and contact sheet. Use `jardctl annotate deliveries latest` to find the receipt. Run `jardctl annotate undo RECEIPT` to withdraw a queued delivery, or `jardctl annotate correct RECEIPT` to ask the chat to disregard a received copy.

Jaro checks for updates shortly after launch and hourly while it is open. Choose **Look for new versions** next to Settings or in **Settings → General** to check immediately. If a newer release ships on another platform first, Jaro checks recent stable releases for a Windows installer. The notification area also offers **Check for Updates**, **Download Update**, or **Restart to Update** when available. Jaro prepares an in-app update when the installer matches its published GitHub digest and Windows validates its Authenticode signature. The verified publisher subject must match the installed launcher's publisher subject. **Restart to Update** confirms that the published installer still matches, waits for the workspace to close, runs Setup, and reopens Jaro. If automatic verification is unavailable, **Download Update** opens the installer download in your browser.

With Jaro running, `jardctl check-for-updates` starts the same check from a terminal. See the result in **Settings → General**.

If GitHub temporarily limits update checks, Jaro waits for the limit to reset and checks again automatically. An update already ready to install can still be applied.

On builds that support startup verification, **Restart to Update** waits for the desktop workspace to connect. If the new launcher exits early or the window times out, Jaro restores the previous version and skips that installer on later checks. A corrected installer can be offered under the same version number. If Setup fails and leaves its active version record missing or unreadable, Jaro restores the version that was running before the update.

If the updater is interrupted, open Jaro again from Start. The launcher keeps a new version whose workspace confirmed startup. If Setup switched versions before that confirmation, the launcher restores the previous version. It clears the update’s installer and startup files from the current Windows temp folder after recovery.

If the updater cannot start, Jaro reopens the current version. Choose **Look for new versions** to retry.

If an in-app download is interrupted, choose **Look for new versions** to resume it. Jaro keeps a complete or partial download when you quit before applying the update. On the next check, it verifies the cached installer against the current release and checks the publisher again.

Before closing the workspace, Jaro verifies that the staged installer still matches its published checksum. After Jaro exits, the updater checks the checksum and publisher again and keeps the installer read-only through Setup. If verification fails, Jaro reopens on the current version. Choose **Look for new versions** to retry.

Choose **Quit Jaro** in the system tray and let CLI jobs finish before installing or uninstalling. If Jaro is already applying an update, wait for it to finish. Setup selects the new version after copying the complete payload. Windows Installed Apps can remove Jaro. Sessions, preferences, and models stay under `%LOCALAPPDATA%\Jaro`.

Setup recreates the Jaro Start Menu entry. It also updates local Start Menu, Desktop, and taskbar shortcuts that point directly to a Jaro version folder. They keep their names, arguments, and custom icons, and the stable launcher follows the active version after an update or rollback.

The installer can be built unsigned for local tests. For release builds, sign and timestamp both executables in the staged `launchers` directory and every executable in `payload/bin` with the Windows release certificate before compiling. This includes the capture and dictation helpers and the locally built FFmpeg and FFprobe.

## Sign a release installer

Compile the staged script with the pinned Inno Setup and pass `SignedEngineDir` as an existing directory.

```powershell
& $iscc "/DSignedEngineDir=$signedEngineDir" $stagedSetupScript
```

The first compile for a given engine stops and writes the executable to sign into that directory. Sign that file in place with the release certificate, then repeat the same compile. Inno Setup embeds that signature in the temporary Setup engine and the installed uninstaller. Sign the resulting installer with the same publisher and verify its Authenticode signature before uploading it. Run the install, update, and uninstall checks on a clean Windows 11 x64 machine with the signed artifacts. [Inno Setup signed uninstaller](https://jrsoftware.org/inno-setup/documentation/topic_setup_signeduninstaller.htm)

Jaro keeps unsaved workspace drafts and its recording source and sidebar preferences in the local library. The default WebView2 data folder is the library’s `.webview2` directory. An explicit `WEBVIEW2_USER_DATA_FOLDER` override still applies.

On a clean Windows 11 x64 test profile with WebView2 and the x64 Visual C++ runtime installed, run the smoke test with two signed installers from the same publisher. Verify the trusted, timestamped signatures and prepare the pinned Rumble2 Flash model directory and a short English speech file with its expected transcript. Disconnect the VM's internet access before running the smoke test so it uses only your fixture installers. Leave `WEBVIEW2_USER_DATA_FOLDER` unset to test Jaro's default. For the first release, sign a lower-version build from the same source using the staging command's `--test-version` option.

The test verifies that the model weights, recording, My Notes, vocabulary, dictation history, and settings survive the update and reinstall. Each workspace must transcribe the clip locally and use the original library's WebView2 profile. The test checks publisher signatures on both installers, the installed launchers and desktop executables, and the uninstaller. It also checks interrupted-update recovery, the version shown in Installed Apps, uninstall guards, and CLI registration.

Before the valid upgrade, the smoke test gives the update worker an incorrect checksum for a copy of the installer. It verifies that the previous workspace reopens, the library and model survive, and the staged update is removed.

For release verification, also supply a signed `-IntermediateInstaller` with a version between the previous installer and the release candidate. The smoke test upgrades to that version and leaves its workspace open. It then seeds the final installer in that workspace’s staging directory and quits through the CLI. This verifies that the intermediate launcher starts the next updater and that the updater survives the launcher’s exit. The smoke test starts at the staged handoff. Verify the release check, download, and **Restart to Update** controls separately against the published feed.

```powershell
.\desktop\portable\tests\windows_installer.ps1 -PreviousInstaller $previousInstaller `
    -IntermediateInstaller $intermediateInstaller -Installer $installer `
    -Version $version -Publisher $publisherSubject -ModelSource $modelDirectory `
    -SpeechFixture $speechWav -ExpectedTranscript $spokenWords
```
