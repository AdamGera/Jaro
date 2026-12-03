# Jaro release notes

## 0.0.17 · December 3, 2026

### macOS

- Dictation opens the selected microphone independently of the Mac’s playback device. This addresses the failure where AirPods in Bluetooth call mode could prevent Jaro from recording through the MacBook microphone.
- Jaro waits for microphone audio before showing Listening. If audio never arrives, it shows a microphone error with Sound settings guidance when the Bluetooth headset appears to be in call mode.
- Jaro recognizes WhatsApp calls sooner when both microphone and playback are active. Automatic recording keeps its settings when you retry after granting permission. Brief gaps in call detection are less likely to stop a recording early.
- Meeting transcription can recover speech from the separate microphone and Mac audio tracks when a loud remote speaker masks quieter speech in the mix. Jaro keeps usable live text if the final pass comes back empty.
