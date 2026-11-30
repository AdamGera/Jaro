// Compiled only in the process-lifecycle tests. Never opens a capture device.
import CoreMedia
import Foundation
import ScreenCaptureKit

private struct SyntheticSystemFallback: MeetingSystemAudioConnection {
    let openedAt = hostSeconds()
    let packets: Task<Void, Never>?
    var onStop: (() -> Void)?
    var failsAfter: Double? = nil
    var hasDeliveredAudio: Bool { packets != nil }

    var readiness: MeetingSystemAudioReadiness {
        if let failsAfter, hostSeconds() - openedAt >= failsAfter { return .failed }
        if packets != nil { return .ready }
        return hostSeconds() - openedAt < 0.4 ? .waiting : .failed
    }

    func stop() async {
        packets?.cancel()
        await packets?.value
        onStop?()
    }
}

func startSyntheticInput(_ recorder: Recorder, input: InputDevice? = nil, usingDefault: Bool? = nil,
                         preRoll: [MicrophonePacket] = [], preRollLimit: Double = 0.45, includeMicrophone: Bool = true,
                         receive: (([Float], Double) -> Void)? = nil) throws {
    let denied = ProcessInfo.processInfo.environment["JARD_TEST_DENIED_SOURCE"].flatMap(Source.init(rawValue:))
    let microphoneDenied = denied == .mic && recorder.canStartWithoutMicrophone
    if let denied, !microphoneDenied { throw RecordingPermissionError(source: denied) }
    if ProcessInfo.processInfo.environment["JARD_TEST_START_DELAY"] == "1" {
        Thread.sleep(forTimeInterval: 0.25)
    }
    if ProcessInfo.processInfo.environment["JARD_TEST_OPEN_FAILURE"] == "1" {
        throw MicrophoneOpenError("The fixture microphone could not open.")
    }
    try recorder.beginWriting(input: microphoneDenied ? .unavailable : input, usingDefault: usingDefault,
                             from: preRoll.first?.time, preRollLimit: preRollLimit, microphonePermissionDenied: microphoneDenied)
    if recorder.skipSystemAudio { recorder.startSupervisedSystemAudio() }
    for packet in preRoll { recorder.enqueue(packet.samples, at: packet.time, from: .mic) }
    let start = CMClockGetTime(CMClockGetHostTimeClock()).seconds
    let fail = ProcessInfo.processInfo.environment["JARD_TEST_INPUT_LOSS"] == "1"
    let handoff = ProcessInfo.processInfo.environment["JARD_TEST_MIC_HANDOFF"] == "1"
    let systemRestart = ProcessInfo.processInfo.environment["JARD_TEST_SYSTEM_RESTART"] == "1"
    let latePackets = ProcessInfo.processInfo.environment["JARD_TEST_LATE_PACKETS"] == "1"
    let micGap = ProcessInfo.processInfo.environment["JARD_TEST_SESSION_MIC_GAP"] == "1"
    let fallback = ProcessInfo.processInfo.environment["JARD_TEST_SYSTEM_FALLBACK"]
    let systemStart = ProcessInfo.processInfo.environment["JARD_TEST_SYSTEM_START_PACKET"].flatMap(Int.init) ?? 0
    let initialSystem = UUID(), restartedSystem = UUID()
    let interruption = ProcessInfo.processInfo.environment["JARD_TEST_INTERRUPTION"]
    let speechEnd = ProcessInfo.processInfo.environment["JARD_TEST_SPEECH_FRAMES"].flatMap(Int.init)
    let speechStart = ProcessInfo.processInfo.environment["JARD_TEST_FIRST_SPEECH_FRAME"].flatMap(Int.init) ?? 8
    let speech = (0..<960).map { Float(sin(Double($0) * 0.08) * 0.1) }
    let quiet = [Float](repeating: 0, count: 960)
    let constant = [Float](repeating: 0.25, count: 960)
    if let fallback {
        var firstTap = true
        var firstScreen = true
        recorder.startSupervisedSystemAudio(open: { backend, _, _, forward in
            if fallback == "denied" {
                if backend == .tap { throw CaptureError("Fixture audio tap is unavailable.") }
                throw NSError(domain: SCStreamErrorDomain, code: SCStreamError.Code.userDeclined.rawValue)
            }
            if backend == .tap {
                let recovering = fallback == "recover"
                if fallback == "open" || (recovering && firstTap) {
                    firstTap = false
                    let unexpected = [Float](repeating: 0.75, count: 960)
                    forward(unexpected, hostSeconds())
                    try? await Task.sleep(for: .milliseconds(recovering ? 1700 : 850))
                    forward(unexpected, hostSeconds())
                    return SyntheticSystemFallback(packets: nil, onStop: { emit(["event": "fixtureLateTapClosed"]) })
                }
                if !recovering { return SyntheticSystemFallback(packets: nil) }
            }
            let fails = fallback == "session-restart" && firstScreen
            firstScreen = false
            let level: Float = fallback == "session-restart" && !fails ? 0.375 : 0.5
            let packets = Task {
                let samples = [Float](repeating: level, count: 960)
                var timestamp = hostSeconds()
                while !Task.isCancelled {
                    forward(samples, timestamp)
                    timestamp += 0.02
                    try? await Task.sleep(for: .seconds(max(0, timestamp - hostSeconds())))
                }
            }
            return SyntheticSystemFallback(packets: packets, failsAfter: fails ? 0.55 : nil)
        }, openTimeout: .milliseconds(400))
    }
    Task.detached {
        var i = 0
        while !Task.isCancelled && recorder.isWriting {
            if interruption == "preRoll" || (i == 20 && interruption == "loss") {
                recorder.microphoneFailed("The fixture microphone disconnected.")
                return
            }
            if i == 20 && interruption == "stall" { return }
            let gap = i >= 20 && interruption == "gap" ? 0.28 : 0
            let timestamp = start + Double(i) * 0.02 + gap
            if latePackets && i == 75 {
                let source: Source = recorder.mode == .mic ? .mic : .system
                for late in 0..<4 {
                    recorder.enqueue(quiet, at: start + Double(late) * 0.02, from: source)
                }
            }
            if recorder.mode != .system && includeMicrophone && !microphoneDenied && (!micGap || i < 20 || i >= 300) {
                let samples = speechEnd.map { (speechStart..<max(speechStart, $0)).contains(i) ? speech : quiet } ?? constant
                if handoff {
                    if i == 0 { recorder.simulateMicrophoneHandoff(to: 1) }
                    if i == 20 {
                        recorder.simulateMicrophoneHandoff(to: 2)
                        recorder.enqueue(constant, at: timestamp, from: .mic, microphoneGeneration: 1)
                        // The new tap's first packet reaches behind the old tap's final sample.
                        recorder.enqueue([Float](repeating: 0.125, count: 1_440), at: timestamp - 0.01,
                                         from: .mic, microphoneGeneration: 2)
                    } else {
                        recorder.enqueue(i < 20 ? constant : [Float](repeating: 0.125, count: 960),
                                         at: timestamp, from: .mic, microphoneGeneration: i < 20 ? 1 : 2)
                    }
                } else if let receive { receive(samples, timestamp) }
                else { recorder.enqueue(samples, at: timestamp, from: .mic) }
            }
            if recorder.mode != .mic && !recorder.skipSystemAudio && fallback == nil && i >= systemStart {
                if systemRestart {
                    if i < 20 || i >= 25 {
                        let systemLevel: Float = i < 20 ? 0.5 : 0.375
                        recorder.enqueue([Float](repeating: systemLevel, count: 960), at: timestamp, from: .system,
                                         systemID: i < 20 ? initialSystem : restartedSystem)
                    }
                } else {
                    recorder.enqueue([Float](repeating: 0.5, count: 960), at: timestamp, from: .system)
                }
            }
            if fail && i == 88 {
                recorder.enqueue([0.2], at: .nan, from: .mic)
                return
            }
            i += 1
            let remaining = (start + Double(i) * 0.02) - CMClockGetTime(CMClockGetHostTimeClock()).seconds
            if remaining > 0 { try? await Task.sleep(nanoseconds: UInt64(remaining * 1e9)) }
        }
    }
}
