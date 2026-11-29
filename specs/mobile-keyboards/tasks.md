# Mobile keyboard implementation and release

## Source and build

- [x] 1. Port the native iOS app, keyboard, and widgets and the Android app and keyboard. Set Jaro identities, preserve notices, and document build, setup, and privacy. _Requirements 1.1–1.3, 2.1–2.2_
- [x] 2. Audit the pinned source, including keyboard layouts, speech and Labs controls, bundled resources, and support links. Release excludes the optional trained iOS cleanup weights while their redistribution terms remain unresolved. _Requirements 1.2–1.3, 2.1_
- [x] 3. Build the Android APK and AAB with a disposable key and verify unit tests, lint, packaged offline inference, external-field typing, microphone permission recovery, and an emulator upgrade. _Requirements 1.1–1.4_
- [x] 4. Port the Android Preview version check and download notices. Verify manifest eligibility in unit tests and offline checks and opt-out persistence in the installed Preview. Verify the browser handoff against the published channel during distribution. _Requirements 1.5, 2.1_
- [x] 5. Build the complete iOS Release archive, including both extensions, Metal shaders, and asset catalogs. The current standard iPhone simulator suite ran 984 tests with four optional fixture skips and no failures. The iPad simulator rendered the full keyboard preview with the Jaro mark. _Requirements 1.1–1.3, 2.1_

## Distribution

- [ ] 6. Validate the signed iPhone and iPad package, Full Access behavior, separate-app dictation, screen-lock recovery, offline speech, and upgrade. Verify App Group provisioning. _Requirements 1.1–1.4, 2.1–2.3_
- [ ] 7. Verify the Android distribution certificate, physical microphone-to-field dictation, TalkBack, and a signed upgrade. _Requirements 1.1–1.5, 2.1–2.3_
- [ ] 8. Record each platform's release evidence. Publish through the chosen channel with the corresponding setup and download links. Keep the desktop release paths independent. _Requirements 2.2–2.4_

## Optional Rumble2 Flash

- [x] 9. Verify a pinned quantized checkpoint and exercise native offline recognition, language detection, peak memory, and decode latency on iOS Simulator and Android ARM64 emulator. _Requirements 3.1–3.2, 3.4_
- [x] 10. Build the shared native runtime for the iOS app and Android ARM64, verify Android ELF alignment, and test the bounded PCM interface with cancellation and empty input. Both builds also passed offline Spanish and French detection and a ten-second recording. _Requirements 3.2–3.5_
- [x] 11. Add the iOS and Android opt-in settings and use the existing model and dictation flows. Standard builds passed. The configured iOS host verified offline multilingual recognition, readiness-dependent handoff, and unavailable and over-length rejection. The configured Android app verified automatic and explicit language selection plus offline baseline fallback when disabled, over the duration limit, or low on memory. An installed ARM64 test returned Spanish and French language codes in Automatic mode with English selected on the keyboard. The formatting regression test verified French punctuation with those settings. _Requirements 3.1–3.4_
- [ ] 12. Verify signed packages on supported physical devices. Measure cold and warm insertion latency, peak memory, battery and thermal effects, and multilingual accuracy with a neutral fixture set. Check keyboard handoff, data preservation, and recovery under memory pressure. _Requirement 3.5_

[Platform build and release guides](../../mobile/README.md)
