# Mobile keyboard design

## Architecture

Keep the native system keyboard boundary and baseline speech engines. The iOS and Android projects live under `mobile/` with their platform build instructions. Jaro desktop ships independently.

## Components and interfaces

- `mobile/ios/project.yml` generates the SwiftUI containing app, keyboard, widgets, and XCTest target. The app and keyboard communicate through `group.ai.jard.jaro.ios`. Apple Speech and downloadable FluidAudio Parakeet models retain their existing roles. The distribution keyboard guides users to open the containing app when a warm microphone session is needed. Release ships rules-based cleanup while redistribution terms for the trained cleanup weights are unresolved.
- `mobile/android/app` builds the setup app and input method service under `ai.jard.jaro`. Keep whisper.cpp, bundled Whisper Tiny, the verified optional Small download, and the typing data. APK and Play bundle signing use private release configuration outside the source tree.
- The Android Preview variant has a separate app identity and signing key. It checks Jaro's GitHub release metadata and offers an eligible APK in the browser. Android verifies the signature during installation. The Play variant delegates updates to its store.
- The repository's mobile guides describe device support, setup, local data, distribution, and evidence. The root README links to them and reflects current availability.
- Both apps link to Jaro support. The ports omit the original feedback submission service.

## Optional multilingual model

- `mobile/rumble/` builds the same narrow native inference backend for the iOS containing app and Android ARM64. It accepts mono float PCM at 16 kHz with a 10-second limit for the first experimental build. Longer takes retain their audio and follow the baseline path.
- Both apps pin the Q4_K artifact by revision, size, and SHA-256. Model download and selection belong to app settings. The runtime ships with builds that include the experiment, and subsequent dictation runs offline with the verified weights stored locally.
- On iOS, the containing app uses the existing local transcriber and App Group handoff. The keyboard process does not link the runtime. On Android, the existing speech owner releases the other runtime before loading Rumble2 Flash, and retains the ordinary recognizer for fallback.
- The decoder returns plain text without model control tokens and can provide the model’s detected language separately. Android uses that language for output formatting and text insertion with Automatic selected. App jobs own cancellation, focus, and delivery to the original field. The optional path preserves the existing vocabulary and replacement flow where the selected engine supports it.
- The verified GGUF is 424 MiB. The final offline runtime test included short Spanish and French clips and an exactly ten-second clip. Peak usage for that run was about 720 MiB RSS on the Android ARM64 emulator and 774 MiB physical footprint on iOS Simulator. An earlier 26-second iOS trial reached about 1.17 GiB, motivating the initial duration limit. These measurements come from simulated environments. [Rumble2 Flash model card](https://huggingface.co/Reson8/Rumble-2-Flash) · [Android 16 KiB compatibility](https://developer.android.com/guide/practices/page-sizes) · [Apple keyboard memory guidance](https://developer.apple.com/documentation/uikit/creating-a-custom-keyboard)

## Correctness properties

- Published packages use Jaro app identities and certificates. Retain copyright and third-party notices and include only licensed model artifacts.
- A disabled experiment or unavailable optional model leaves a usable baseline keyboard. On iOS, typing works without Full Access and shipping code follows the keyboard extension's limits on launching other apps. [Apple keyboard review guidelines](https://developer.apple.com/app-store/review/guidelines/#extensions)
- Upgrades preserve the applicable app and keyboard settings through the existing platform storage boundaries.

## Testing strategy

Build all targets and run the project tests. Verify model preparation, typed input, microphone permission recovery, and offline recognition in disposable device or emulator data. For Rumble2 Flash compare cold and warm multilingual recognition on both platforms, including quiet audio, cancellation, and a take that falls back due to length or device memory. Before release, run the complete signed package on a physical device, dictate into another app, test accessibility and platform-specific recovery, and exercise an in-place upgrade.
