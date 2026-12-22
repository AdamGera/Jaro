#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."
build="$(mktemp -d)"
trap 'rm -rf "$build"' EXIT
rustc --edition=2024 --test meeting_audio.rs -o "$build/audio-tests"
"$build/audio-tests"
rustc --edition=2024 --crate-type=staticlib -O -C panic=abort meeting_audio.rs -o "$build/libaudio.a"
audio=(-import-objc-header meeting_audio.h "$build/libaudio.a")
sources=(Capture.swift Recording.swift MeetingSystemAudio.swift WarmMicrophone.swift MicrophoneStream.swift)
xcrun swiftc -O -swift-version 5 "${audio[@]}" CLI.swift "${sources[@]}" -o "$build/jard-capture"
"$build/jard-capture" devices
xcrun swiftc -O -swift-version 5 "${audio[@]}" "${sources[@]}" tests/CaptureTests.swift -o "$build/tests"
"$build/tests" "$@"
xcrun swiftc -O -swift-version 5 "${audio[@]}" -D JARD_CAPTURE_FIXTURE CLI.swift "${sources[@]}" tests/SyntheticInput.swift -o "$build/lifecycle"
python3 tests/lifecycle.py "$build/lifecycle"
python3 tests/warm_lifecycle.py "$build/lifecycle"
