# Documentation

## Use Jaro

- [Capture, meeting and dictation changes from the Hex update](hex-sync.md)
- [Install and use the Mac app](../README.md)
- [Install and use the Linux app](../desktop/portable/linux/README.md)
- [System Dictation setup, shortcuts, and settings](system-dictation.md)
- [Optional Gemini Transcribe 1 for meetings and dictation](gemini-transcription.md)
- [TypeScript SDK and local transcription service](../sdk/typescript/README.md)

### CLI tab completion

Once `jardctl` is on your PATH, run the line for your shell to enable Tab
completion for commands, flags, and named arguments in the current terminal.
Put the same line in your shell's startup file to enable it in new terminals.
Jaro can stay closed.

| Shell | Setup |
| --- | --- |
| Bash | `eval "$(jardctl completions bash)"` |
| Zsh | `autoload -Uz compinit && compinit && eval "$(jardctl completions zsh)"` |
| Fish | `jardctl completions fish \| source` |
| Elvish | `eval (jardctl completions elvish \| slurp)` |
| PowerShell | `jardctl completions powershell \| Out-String \| Invoke-Expression` |

## Develop and release

- [Build Jaro for iOS and Android](../mobile/README.md)
- [Repository layout and development checks](../CONTRIBUTING.md)
- [Shared Sessions and Meetings architecture](recording-workspace.md)
- [Build and test the signed Mac app](../desktop/build-tools/README.md)
- [Security reporting](../SECURITY.md)
- [Roadmap](../ROADMAP.md)

## Desktop workspace parity

The macOS, Windows, and Linux builds share the session workspace. Keep transcript
search and copy, overview actions, and timeline regeneration in the top toolbar.
Verify the transcript search shortcut (Command+F on macOS, Ctrl+F on Windows and
Linux) and the hover tooltips on each desktop build.

Run the playback regression in `desktop/tests/web_parity.py` with `--playback`.
It verifies that a session already open during processing can play audio and show
the waveform as soon as it completes. Use the optional Chromium driver for
additional coverage, then check playback in the packaged Windows and Linux apps.
