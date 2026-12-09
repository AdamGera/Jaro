# Jaro implementation plan

Use the [requirements](requirements.md) as the compatibility contract and the [design](design.md) for code entry points and Hex references. Start on macOS where capture, paste, and call detection have distinct native paths. Run the portable History change independently on Windows and Linux. Mobile and other optional work follow their own validation schedules.

## 0. Establish the baseline

- [ ] **0.1** Reproduce the slow-editor paste, cold Bluetooth startup, soft final word, and Phone call without FaceTime running on the installed 0.0.17 or a disposable build at `bc278466`. Record which failures reproduce and capture content-free timing for shortcut to usable audio, release to insertion, and meeting stop to playable and transcribed states. _Requirements 1–3, 5._
- [ ] **0.2** Capture baseline behavior for Hold, hands-free, Raw, Cancel, Paste Last, fast consecutive takes, secure or changed focus, and app or device handoff. Cover microphone-only Sessions, mixed Meetings, offline file import, and one Annotate export and agent handoff. Use disposable libraries and the same fixtures across revisions. _Requirements 1–5._

## 1. First delivery — dictation and meetings

- [ ] **1.1** Update cue readiness on the existing macOS capture path. Extend `desktop/capture/tests/` and the native dictation fixtures with near-silent Bluetooth startup, route loss, cancellation, and a quiet working stream. Replay quiet opening and final words, speech after a preview pause, and cue-only audio. Adjust the release tail or decoder gate only where the recordings reproduce a miss. _Requirements 1.1–1.2._
- [ ] **1.2** Implement read-aware macOS clipboard restoration in `desktop/system_dictation.m`. Verify real slow editors, text and rich clipboard formats, clipboard-manager reads, a menu tracking the run loop, rapid consecutive paste, a new user copy, focus changes, and secure input. Verify Paste Last still recovers a blocked paste. _Requirements 2.1, 5.2._
- [ ] **1.3** Extend `desktop/tests/meeting_presence.m` and `desktop/tests/meeting_capsule.m`. Cover Phone and FaceTime through helper processes, Meet in a browser and installed app, incidental mic use, transient loss, real call end, and a delayed stop from an earlier take. Exercise each changed detection path with a real call before shipping it. _Requirements 3.1, 5.2._
- [ ] **1.4** Extend `tests/test_native_engine.py`, `tests/test_session_store.py`, `tests/test_mixed_meeting_echo.py`, and `tests/test_recording_preview.py`. Force partial, empty, and failed final decode, retry after restart, and verify a user edit made before retry. Compare original tracks byte for byte and check time alignment with delayed echo and overlapping voices. Fix gaps through the existing shared Sessions and Meetings code. _Requirements 3.2, 5._
- [ ] **1.5** Pin wording and vocabulary with `tests/test_dictation_output.py` and `tests/test_dictation_fastpath.py`. Include imported personal terms, negation, numbers, speech repetitions, and explicit rewrites. Make targeted cleanup changes where fixtures expose wording loss. _Requirement 1.3._

## 2. Remove History storage from the portable insertion path

- [x] **2.1** Add the ordered persistence lane around `PortableDictationHistory`. Extend `tests/test_portable_dictation_history.py` and `tests/test_concurrent_dictation.py` with a blocked writer, rapid consecutive dictations, retention disabled, history cleared from CLI while work is queued, a write failure, and a quit and update drain. Test both paste and command output while storage is delayed. _Requirements 2.2, 5._
- [ ] **2.2** Smoke-test on installed Windows and Linux, including X11 and supported Wayland routes touched by shared code. Include slow storage and the Windows late-click or modifier case for held dictation. Compare release-to-insertion timing on the same inputs. If measurement also ties Mac History to input lag, qualify a separate macOS change. _Requirements 1.2, 2.2, 5.2._

## 3. Mobile reliability and opt-in evaluations

- [ ] **3.1** Exercise iOS media resume on a physical device after success, cancel, permission loss, an incoming interruption, and a quick restart. Exercise Android held Delete, Android 12 clipboard access, and selection changes in more than one host editor. Fix reproduced cases before testing new ranking features. Record device and simulator results separately. _Requirements 4.2, 5.2._
- [ ] **3.2** Compare optional live-text, Cohere, AirPods, and contextual swipe candidates against the current Jaro paths using the design’s quality, latency, compatibility, and resource measures. Keep separate decisions for the speech runtime upgrade, model availability, and default selection. Qualify any candidate on eligible hardware with missing, corrupt, or unavailable assets and with the option disabled. _Requirements 4.1, 4.2, 5._
- [ ] **3.3** Measure short and long Annotate captures with concurrent dictation. Evaluate rolling transcription only where stop-to-saved time materially improves. Verify marked frames, segment timing, recovery, media, export, and agent delivery on the affected platforms. _Requirements 4.3, 5._
- [ ] **3.4** Once recorder identity is verified, audit the existing meeting event routes for additive status fields if an automation needs them. Cover compatibility with existing CLI and SDK consumers. Validate any Windows Meet name candidate against unlabeled and overlapping speakers. _Requirements 3.1, 5._

## 4. Release checks for each delivery

- [ ] **4.1** Run the full Python suite, TypeScript and frontend build checks, the SDK suite, and affected native fixtures from [Contributing](../../CONTRIBUTING.md). Run model or media integration checks with a disposable library and pinned assets. _Requirements 1–5._
- [ ] **4.2** Rehearse signed upgrade and rollback using a disposable copy of an older library. Verify settings, permissions, History, cached models, originals, exported files, and unsaved workspace drafts. Run offline checks after upgrade. Compare latency and correctness with Task 0. Hold any change that fails a compatibility or physical-device check, or has a repeatable latency or resource regression without an agreed tradeoff. _Requirement 5._

## Phase 0 and first macOS fixes

The baseline was Jaro `bc278466` on Apple Silicon macOS 26.6.2. The installed bundle reported 0.0.17. The baseline Python suite ran 808 tests with 117 skips and zero failures. The source-built capture suite covered the existing pre-roll and release-tail behavior, interruptions, recording overlap, and source handoffs. The Metal bridge fixture retained the last phrase across a pause and screened near-silence, speech-free noise, and speech starting only after release. A soft final-word loss was not reproduced by those fixtures.

| Reproduced before the fix | Source-built candidate verification |
| --- | --- |
| Near-digital Bluetooth audio triggered the cue early. | Native dictation waits for audible samples or the 2.5-second quiet-stream deadline. Cold and warm cases, an already-ready wired microphone, cancelled and stopped takes, and rapid consecutive holds pass. |
| A fixture editor that waited 650 ms read the original clipboard instead of dictation. | The candidate supplies the text to a separate process after the delay. Native paste checks cover early clipboard observation, ordered Paste Last, a newer user copy, rich clipboard restoration, and a bounded restore when the app never reads. Existing focus, secure-input, typing, meeting excerpt, and annotation routing cases pass. |
| Phone audio from `avconferenced` or `callservicesd` was discarded when FaceTime was closed. | The Core Audio fixture identifies Phone and FaceTime through both helpers, keeps the watched Phone identity when foreground focus changes, and rejects unowned or output-only detection. Meeting presence and capsule fixtures pass. |

The bridge ran in a disposable library and exercised local dictation and file transcription, a microphone-only Session, mixed Meetings with original tracks, and Annotate export and agent handoff using local fixture destinations. The candidate host built, and 116 targeted Python regressions and three SDK tests passed. Live AirPods, a live Phone or installed Google Meet call, installed-app timing, and signed upgrade and rollback remain open. The first changes cover cue readiness, paste, and Phone detection. The existing recovery and cleanup paths passed their targeted checks.

## Release review

The review reproduced a clipboard manager unblocking the next paste before a slow editor read, and an ambiguous Phone or FaceTime helper taking the foreground app's recording policy. The candidate waits for the expected caret movement or the bounded paste window, keeps Paste Last requests in order through a new copy, and reports an unread paste as recoverable. It preserves shared-microphone readiness while Bluetooth cue readiness waits. Ambiguous call-helper audio can maintain an existing recording's identity and cannot start a new recording on its own.

The ad-hoc candidate built with `transcribe.cpp` 0.4.1, passed strict signature verification and packaged startup, and passed the bridge smoke suite using its packaged Rust, transform, and codec helpers. The native dictation and meeting fixtures, 808-test Python suite with 117 skips, three SDK tests, and disposable updater identity, restart, and rollback fixtures passed. The 0.6.0 snapshot passed Rust compilation and the patch dry run. Review identified that its Cohere vocabulary retry could pair the accepted transcript with timestamps from the discarded decode.

On the installed Rust/Metal helper, 12 warm runs per input measured median total times of 54.1 ms and 153.7 ms for 1.55- and 7.85-second synthetic takes. Python plus local HTTP and WAV handling accounted for 2.6 ms and 4.9 ms of those totals. In a separate tail-only test, the direct Rust endpoint returned speech spoken after key-up. The current release-prefix check correctly returned empty text. A 28-second pause-heavy fixture took 465.9 ms after release. Its isolated final phrase took 53.5 ms. The next performance experiment is to reuse completed pause-bounded chunks, with transcript, vocabulary, and release-tail parity checks.

## Cohere timestamp regression

The offline retry preserves word-timestamp mode, and the response takes text and timings from the same accepted decode. An opt-in Rust test feeds the recognized phrase back as vocabulary to trigger the retry. It offsets the first pass's timestamps so retaining them fails even if both real decodes produce the same words. It failed on the previous path and passed with the pinned Nano and full GGUFs.

Run from the repository root with `TRANSCRIBE_DIR` pointing at the patched 0.6.0 install prefix from the macOS build. The WAV can be a short English sentence such as “The library ordered twelve books for Monday,” encoded as mono 16 kHz PCM16.

```sh
JARO_COHERE_TEST_MODEL=/path/to/cohere-transcribe-2.0-nano-Q8_0.gguf \
JARO_COHERE_TEST_WAV=/path/to/phrase.wav \
GGML_METAL_TENSOR_DISABLE=1 \
cargo test --locked --manifest-path desktop/speech-engine/Cargo.toml \
  cohere_vocabulary_retry_uses_accepted_decode_timestamps -- --ignored
```

## macOS release verification with Cohere

An isolated Apple Silicon build of Jaro 0.0.17 passed strict verification with the pinned Jaro publisher certificate for the app and capture helper. Packaged checks used real Rumble2 Flash, Nemotron, Qwen, and both Cohere models. The Cohere checks covered backend selection, English dictation, live meeting word timing, and saved meeting word timing. The full bridge smoke, Swift capture suite, native dictation and meeting fixtures, 803-test Python suite with 118 skips, 15 standard Rust tests, three SDK tests, frontend build, and frontend lint passed. The production updater verified the same publisher and swapped the archived 0.0.17 and a locally re-signed test 0.0.18 in both directions in a disposable directory. Relaunch fixtures passed for Restart, Quit, failed startup, failure after the startup receipt, and intentional early quit. Disposable Ed25519-signed feeds passed signature and archive verification, interrupted download resume, rollout policy, and recovery. The local publisher-signed bundle was rejected by Gatekeeper. Apple's distribution check reported a missing notarization ticket. The Rust formatter reported the same set of formatting differences as the baseline.

The release still needs these checks on an installed candidate and on the distribution artifact where specified.

- Pair physical AirPods and check the cold and warm microphone paths, cue relative to usable audio, quiet opening and final words, disconnect and fallback, and overlap with playback or a recording.
- Use live Phone relay, FaceTime, and an installed Google Meet web app and browser tab. Verify automatic recording preferences, short audio interruptions, and real hang-up.
- On a fresh Apple Silicon user or Mac, download and install the signed app. Verify first launch, microphone, Screen & System Audio Recording, Accessibility and Input Monitoring permissions, and dictation paste into real editors with quick successive takes and a new clipboard copy.
- Test the actual versioned archive and Ed25519-signed feed from 0.0.17. Exercise Restart to Update, update on Quit, and recovery from failed startup. Verify retained permissions, History, drafts, recordings, exports, and cached models. For Developer ID distribution, verify Gatekeeper on the downloaded DMG, notarization, and stapling.
