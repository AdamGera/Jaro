import AppKit
import AVFoundation
import CoreAudio
import CoreGraphics
import CoreMedia
import Darwin
import Foundation
import ScreenCaptureKit

enum MeetingSystemAudioMode: String {
    case screen, tap, tapAndScreen

    var backends: [MeetingSystemAudioMode] {
        self == .tapAndScreen ? [.tap, .screen] : [self]
    }
}

private func captureHostBundleID() -> String? {
    let bundleURL = URL(fileURLWithPath: CommandLine.arguments[0]).resolvingSymlinksInPath()
        .deletingLastPathComponent().deletingLastPathComponent().deletingLastPathComponent()
    return Bundle(url: bundleURL)?.bundleIdentifier
}

func openScreenSystemAudio(delegate: SCStreamDelegate, output: SCStreamOutput, queue: DispatchQueue) async throws -> SCStream {
    let content = try await SCShareableContent.excludingDesktopWindows(true, onScreenWindowsOnly: false)
    guard let display = content.displays.first else { throw CaptureError("No Mac display is available for system audio capture.") }
    let parentBundle = captureHostBundleID()
    let excluded = content.applications.filter { parentBundle != nil && $0.bundleIdentifier == parentBundle }
    let filter = SCContentFilter(display: display, excludingApplications: excluded, exceptingWindows: [])
    let config = SCStreamConfiguration()
    config.width = 2; config.height = 2
    config.minimumFrameInterval = CMTime(value: 1, timescale: 1)
    config.queueDepth = 3
    config.showsCursor = false
    config.capturesAudio = true
    config.excludesCurrentProcessAudio = true
    config.sampleRate = Timeline.rate
    config.channelCount = 2
    let stream = SCStream(filter: filter, configuration: config, delegate: delegate)
    // ScreenCaptureKit may require a screen output. Only audio callbacks are read.
    try stream.addStreamOutput(output, type: .screen, sampleHandlerQueue: queue)
    try stream.addStreamOutput(output, type: .audio, sampleHandlerQueue: queue)
    try await stream.startCapture()
    return stream
}

func withScreenAudio(_ sample: CMSampleBuffer, _ receive: (AVAudioPCMBuffer, Double) throws -> Void) throws {
    guard sample.isValid, sample.dataReadiness == .ready, sample.numSamples > 0 else { return }
    guard let description = sample.formatDescription,
          let asbd = CMAudioFormatDescriptionGetStreamBasicDescription(description),
          let format = AVAudioFormat(streamDescription: asbd) else {
        throw CaptureError("Mac audio returned an unknown audio format.")
    }
    try sample.withAudioBufferList { buffers, _ in
        guard let pcm = AVAudioPCMBuffer(pcmFormat: format, bufferListNoCopy: buffers.unsafePointer) else {
            throw CaptureError("Could not read Mac audio samples.")
        }
        pcm.frameLength = AVAudioFrameCount(sample.numSamples)
        try receive(pcm, sample.presentationTimeStamp.seconds)
    }
}

private struct AudioTapError: LocalizedError {
    let action: String
    let status: OSStatus
    var errorDescription: String? { "Could not \(action) for Mac audio (\(status))." }
}

private func checkAudioTap(_ status: OSStatus, _ action: String) throws {
    if status != noErr { throw AudioTapError(action: action, status: status) }
}

func defaultMeetingOutput() -> AudioDeviceID? {
    defaultAudioDevice(kAudioHardwarePropertyDefaultOutputDevice)
}

struct MeetingOutputDevice {
    let device: AudioDeviceID
    let uid: String
    let name: String
}

func meetingOutputDevices() -> [MeetingOutputDevice]? {
    guard let devices = audioSystemObjectIDs(kAudioHardwarePropertyDevices) else { return nil }
    let defaultID = defaultMeetingOutput()
    return devices.compactMap { id in
        var streams = AudioObjectPropertyAddress(mSelector: kAudioDevicePropertyStreams,
            mScope: kAudioDevicePropertyScopeOutput, mElement: kAudioObjectPropertyElementMain)
        var size: UInt32 = 0
        guard AudioObjectGetPropertyDataSize(id, &streams, 0, nil, &size) == noErr, size > 0,
              let uid = audioDeviceString(kAudioDevicePropertyDeviceUID, of: id), !uid.isEmpty,
              !uid.hasPrefix("local.jardaudio.meeting.") else { return nil }
        return MeetingOutputDevice(device: id, uid: uid, name: audioDeviceString(kAudioObjectPropertyName, of: id) ?? uid)
    }.sorted { left, right in
        if (left.device == defaultID) != (right.device == defaultID) { return left.device == defaultID }
        return left.name.localizedStandardCompare(right.name) == .orderedAscending
    }
}

private let faceTimePlaybackID = "com.apple.facetime"
private let faceTimePlaybackService = "com.apple.avconferenced"

func applicationPlaybackID(_ bundle: String, processName: String?, faceTimeRunning: Bool = false) -> String? {
    let id = bundle.lowercased()
    guard !id.isEmpty else { return nil }
    if id == faceTimePlaybackService { return faceTimeRunning ? faceTimePlaybackID : nil }
    if id.hasPrefix("com.apple.webkit.") {
        // An unattributed WebKit service could belong to any app embedding WebKit.
        return ["com.apple.safari", "com.apple.safaritechnologypreview"].first {
            meetingInputMatches($0, bundle: bundle, processName: processName)
        }
    }
    return id
}

func applicationPlaybackLabel(_ id: String, fallback: String) -> String {
    switch id {
    case "com.apple.safari": return "Safari"
    case "com.apple.safaritechnologypreview": return "Safari Technology Preview"
    case faceTimePlaybackID: return "FaceTime"
    default: return fallback
    }
}

private struct MeetingPlaybackProcess {
    let object: AudioObjectID
    let bundle: String
    let label: String
    let playing: Bool
}

private func enclosingApplication(pid: pid_t, running: NSRunningApplication?) -> Bundle? {
    let path: String
    if let url = running?.bundleURL {
        path = url.path
    } else {
        var bytes = [CChar](repeating: 0, count: Int(MAXPATHLEN) * 4)
        guard proc_pidpath(pid, &bytes, UInt32(bytes.count)) > 0 else { return nil }
        path = String(cString: bytes)
    }
    // Nested browser and Electron helpers belong to the outer application bundle.
    let components = (path as NSString).pathComponents
    guard let index = components.firstIndex(where: { $0.lowercased().hasSuffix(".app") }) else { return nil }
    return Bundle(path: NSString.path(withComponents: Array(components[...index])))
}

private func meetingPlaybackProcesses(hostPID: pid_t?) -> [MeetingPlaybackProcess]? {
    guard let objects = audioSystemObjectIDs(kAudioHardwarePropertyProcessObjectList) else { return nil }
    let own = captureHostBundleID()?.lowercased()
    let excluded = Set([getpid(), getppid(), hostPID].compactMap { $0 })
    return autoreleasepool {
        let faceTimeRunning = !NSRunningApplication.runningApplications(withBundleIdentifier: "com.apple.FaceTime").isEmpty
        return objects.compactMap { object in
            var address = AudioObjectPropertyAddress(mSelector: kAudioProcessPropertyPID,
                mScope: kAudioObjectPropertyScopeGlobal, mElement: kAudioObjectPropertyElementMain)
            var pid: pid_t = 0
            var size = UInt32(MemoryLayout.size(ofValue: pid))
            guard AudioObjectGetPropertyData(object, &address, 0, nil, &size, &pid) == noErr,
                  pid > 1, !excluded.contains(pid) else { return nil }
            let running = NSRunningApplication(processIdentifier: pid)
            let reported = audioDeviceString(kAudioProcessPropertyBundleID, of: object)
            let enclosing = enclosingApplication(pid: pid, running: running)
            guard let raw = enclosing?.bundleIdentifier ?? running?.bundleIdentifier ?? reported,
                  let bundle = applicationPlaybackID(raw, processName: running?.localizedName, faceTimeRunning: faceTimeRunning),
                  bundle != own, reported?.lowercased() != own || own == nil else { return nil }
            let label = enclosing?.object(forInfoDictionaryKey: "CFBundleDisplayName") as? String
                ?? enclosing?.object(forInfoDictionaryKey: "CFBundleName") as? String ?? running?.localizedName ?? raw
            address.mSelector = kAudioProcessPropertyIsRunningOutput
            var playing: UInt32 = 0
            size = UInt32(MemoryLayout.size(ofValue: playing))
            let active = AudioObjectGetPropertyData(object, &address, 0, nil, &size, &playing) == noErr && playing != 0
            return MeetingPlaybackProcess(object: object, bundle: bundle,
                                          label: applicationPlaybackLabel(bundle, fallback: label), playing: active)
        }
    }
}

func playingMeetingApplications() -> [[String: String]] {
    var applications = [String: String]()
    for process in meetingPlaybackProcesses(hostPID: nil) ?? [] where process.playing {
        applications[process.bundle] = process.label
    }
    return applications.sorted { $0.value.localizedStandardCompare($1.value) == .orderedAscending }
        .map { ["id": "app:" + $0.key, "label": $0.value] }
}

private struct SelectedMeetingApplication {
    let bundle: String
    let processes: Set<AudioObjectID>
    private var pollAt: Double = 0
    private(set) var changed = false
    private(set) var activeSince: Double?

    init(bundle: String, processes: [MeetingPlaybackProcess], now: Double) {
        self.bundle = bundle
        self.processes = Set(processes.map(\.object))
        activeSince = processes.contains(where: \.playing) ? now : nil
        pollAt = now + 2
    }

    mutating func refresh(at now: Double, hostPID: pid_t?) {
        guard now >= pollAt else { return }
        pollAt = now + 2
        guard let current = meetingPlaybackProcesses(hostPID: hostPID)?.filter({ $0.bundle == bundle }) else { return }
        changed = Set(current.map(\.object)) != processes
        activeSince = current.contains(where: \.playing) ? activeSince ?? now : nil
    }
}

struct MeetingOutputPreference {
    let path: String?
    private var current: String?
    private var pollAt = -Double.infinity

    init(path: String?) { self.path = path }

    mutating func read(at now: Double = hostSeconds()) -> String? {
        guard let path, now >= pollAt else { return current }
        pollAt = now + 1
        // Keep the last complete choice until an explicit valid update, so a missing
        // file cannot expand a scoped take to all computer audio.
        guard let file = try? FileHandle(forReadingFrom: URL(fileURLWithPath: path)) else { return current }
        defer { try? file.close() }
        guard let bytes = try? file.read(upToCount: 8193), bytes.count <= 8192,
              let text = String(data: bytes, encoding: .utf8) else { return current }
        let lines = text.components(separatedBy: "\n")
        guard lines.count == 4, lines[0] == "0" || lines[0] == "1", lines[3].isEmpty,
              !lines[1].contains("\0"), !lines[1].contains("\r") else { return current }
        current = lines[0] == "1" && !lines[1].isEmpty ? lines[1] : nil
        if current == "app:" + faceTimePlaybackService { current = "app:" + faceTimePlaybackID }
        return current
    }
}

private struct SelectedMeetingOutput {
    let device: MeetingOutputDevice
    private var pollAt = -Double.infinity
    private(set) var missing = false
    private(set) var activeSince: Double?

    init(device: MeetingOutputDevice) { self.device = device }

    mutating func refresh(at now: Double) {
        guard now >= pollAt else { return }
        pollAt = now + 2
        if let devices = meetingOutputDevices(),
           !devices.contains(where: { $0.device == device.device && $0.uid == device.uid }) {
            missing = true
            return
        }
        var address = AudioObjectPropertyAddress(mSelector: kAudioDevicePropertyDeviceIsRunningSomewhere,
            mScope: kAudioObjectPropertyScopeGlobal, mElement: kAudioObjectPropertyElementMain)
        var running: UInt32 = 0
        var size = UInt32(MemoryLayout.size(ofValue: running))
        if AudioObjectGetPropertyData(device.device, &address, 0, nil, &size, &running) == noErr {
            activeSince = running == 0 ? nil : activeSince ?? now
        }
    }
}

// Startup hands ownership to the stop worker. The audio callback doesn't access these handles.
private enum MeetingTapRoute {
    case all, device(String), application([AudioObjectID])
}

func meetingTapFormat(_ stream: AudioStreamBasicDescription) -> AVAudioFormat? {
    var stream = stream
    let channels = stream.mChannelsPerFrame
    guard stream.mFormatID == kAudioFormatLinearPCM, (1...32).contains(channels),
          stream.mBytesPerFrame > 0, stream.mSampleRate.isFinite, stream.mSampleRate > 0 else { return nil }
    if channels > 2 {
        guard let layout = AVAudioChannelLayout(layoutTag: kAudioChannelLayoutTag_DiscreteInOrder | channels) else { return nil }
        return AVAudioFormat(streamDescription: &stream, channelLayout: layout)
    }
    return AVAudioFormat(streamDescription: &stream)
}

private final class MeetingAudioTap: @unchecked Sendable {
    private var tap: AudioObjectID = 0
    private var device: AudioObjectID = 0
    private var callback: AudioDeviceIOProcID?
    private var running = false

    private static func audioProcess(_ pid: pid_t) -> AudioObjectID? {
        var pid = pid
        var address = AudioObjectPropertyAddress(mSelector: kAudioHardwarePropertyTranslatePIDToProcessObject,
            mScope: kAudioObjectPropertyScopeGlobal, mElement: kAudioObjectPropertyElementMain)
        var id: AudioObjectID = 0
        var size = UInt32(MemoryLayout.size(ofValue: id))
        return AudioObjectGetPropertyData(AudioObjectID(kAudioObjectSystemObject), &address,
                                          UInt32(MemoryLayout.size(ofValue: pid)), &pid, &size, &id) == noErr && id != 0 ? id : nil
    }

    init(hostPID: pid_t?, route: MeetingTapRoute,
         deliver: @escaping (UnsafePointer<AudioBufferList>, AudioTimeStamp, AVAudioFormat) -> Void) throws {
        let excluded = [getpid(), getppid(), hostPID].compactMap { $0 }.compactMap(Self.audioProcess)
        let description: CATapDescription
        switch route {
        case let .device(outputUID):
            description = CATapDescription(excludingProcesses: excluded, deviceUID: outputUID, stream: 0)
        case let .application(processes):
            description = CATapDescription(monoMixdownOfProcesses: processes)
        case .all:
            description = CATapDescription(monoGlobalTapButExcludeProcesses: excluded)
        }
        description.name = "Jaro Meeting Audio"
        description.isPrivate = true
        description.muteBehavior = .unmuted
        if #available(macOS 26.0, *), case .all = route, let bundle = captureHostBundleID() {
            description.bundleIDs = [bundle]
            description.isProcessRestoreEnabled = true
        }
        do {
            try checkAudioTap(AudioHardwareCreateProcessTap(description, &tap), "create a process tap")
            var address = AudioObjectPropertyAddress(mSelector: kAudioTapPropertyFormat,
                mScope: kAudioObjectPropertyScopeGlobal, mElement: kAudioObjectPropertyElementMain)
            var asbd = AudioStreamBasicDescription()
            var size = UInt32(MemoryLayout.size(ofValue: asbd))
            try checkAudioTap(AudioObjectGetPropertyData(tap, &address, 0, nil, &size, &asbd), "get the tap format")
            guard let format = meetingTapFormat(asbd) else {
                throw CaptureError("Mac audio returned an unsupported process tap format.")
            }
            let aggregate: [String: Any] = [
                kAudioAggregateDeviceNameKey: "Jaro Meeting Audio",
                kAudioAggregateDeviceIsPrivateKey: true,
                kAudioAggregateDeviceTapAutoStartKey: true,
                kAudioAggregateDeviceTapListKey: [[
                    kAudioSubTapUIDKey: description.uuid.uuidString,
                    kAudioSubTapDriftCompensationKey: true,
                ]],
            ]
            func createDevice(_ properties: [String: Any]) -> OSStatus {
                var properties = properties
                properties[kAudioAggregateDeviceUIDKey] = "local.jardaudio.meeting." + UUID().uuidString
                return AudioHardwareCreateAggregateDevice(properties as CFDictionary, &device)
            }
            var aggregateStatus: OSStatus?
            if case let .device(outputUID) = route {
                var clocked = aggregate
                clocked[kAudioAggregateDeviceMainSubDeviceKey] = outputUID
                clocked[kAudioAggregateDeviceClockDeviceKey] = outputUID
                aggregateStatus = createDevice(clocked)
            }
            if aggregateStatus != noErr {
                // The tap still names the selected device if Core Audio refuses the extra clock binding.
                if device != 0 { AudioHardwareDestroyAggregateDevice(device); device = 0 }
                try checkAudioTap(createDevice(aggregate), "create a tap device")
            }
            try checkAudioTap(AudioDeviceCreateIOProcIDWithBlock(&callback, device, nil) { _, input, time, _, _ in
                deliver(input, time.pointee, format)
            }, "attach the tap callback")
            try checkAudioTap(AudioDeviceStart(device, callback), "start the process tap")
            running = true
        } catch {
            stop()
            throw error
        }
    }

    func stop() {
        if let callback {
            if running { AudioDeviceStop(device, callback) }
            AudioDeviceDestroyIOProcID(device, callback)
            self.callback = nil
            running = false
        }
        if device != 0 { AudioHardwareDestroyAggregateDevice(device); device = 0 }
        if tap != 0 { AudioHardwareDestroyProcessTap(tap); tap = 0 }
    }

    deinit { stop() }
}

private func defaultOutputUID() -> String? {
    defaultMeetingOutput().flatMap { audioDeviceString(kAudioDevicePropertyDeviceUID, of: $0) }
}

private func meetingOutputIsPlaying(excluding excluded: Set<pid_t>) -> Bool {
    (audioSystemObjectIDs(kAudioHardwarePropertyProcessObjectList) ?? []).contains { object in
        var address = AudioObjectPropertyAddress(mSelector: kAudioProcessPropertyIsRunningOutput,
            mScope: kAudioObjectPropertyScopeGlobal, mElement: kAudioObjectPropertyElementMain)
        var running: UInt32 = 0
        var size = UInt32(MemoryLayout.size(ofValue: running))
        guard AudioObjectGetPropertyData(object, &address, 0, nil, &size, &running) == noErr,
              running != 0 else { return false }
        address.mSelector = kAudioProcessPropertyPID
        var pid: pid_t = 0
        size = UInt32(MemoryLayout.size(ofValue: pid))
        return AudioObjectGetPropertyData(object, &address, 0, nil, &size, &pid) == noErr && !excluded.contains(pid)
    }
}

// Only the process tap binds to the default output. Check it from the supervisor, outside audio callbacks.
struct MeetingOutputRoute {
    private var original: String?
    private var nextCheck: Double

    init(at now: Double, uid: String?) {
        original = uid?.isEmpty == false ? uid : nil
        nextCheck = now + 2
    }

    mutating func changed(at now: Double, read: () -> String?) -> Bool {
        guard now >= nextCheck else { return false }
        nextCheck = now + 2
        guard let current = read(), !current.isEmpty else { return false }
        guard let original else { self.original = current; return false }
        return current != original
    }
}

enum MeetingSystemAudioReadiness {
    case waiting, ready, routeChanged, failed, permissionDenied
}

struct MeetingSystemAudioSourceAbsent: Error {}

struct MeetingSystemAudioHealth {
    var openedAt: Double
    var failed = false
    var permissionDenied = false
    private var lastPacketAt: Double?
    var hasDeliveredAudio: Bool { lastPacketAt != nil }
    // MonoConverter delivers Timeline.rate frames per second. Silence before the first signal is normal.
    private var zeroFramesAfterSignal: Int?
    private static let silenceLimit = 15 * Timeline.rate

    init(openedAt: Double) { self.openedAt = openedAt }

    func readiness(for backend: MeetingSystemAudioMode, at now: Double,
                   scoped: Bool = false, expectedSince: Double? = nil) -> MeetingSystemAudioReadiness {
        if permissionDenied { return .permissionDenied }
        if failed { return .failed }
        // A quiet output can legitimately stop delivering callbacks on either backend.
        guard backend == .tap, let expectedSince else { return .ready }
        if !scoped && (zeroFramesAfterSignal ?? 0) >= Self.silenceLimit
            && now - expectedSince >= 15 && now - openedAt >= 30 { return .failed }
        if now - max(lastPacketAt ?? openedAt, expectedSince) >= 3 { return .failed }
        return lastPacketAt == nil ? .waiting : .ready
    }

    mutating func receive(_ samples: [Float], timestamp: Double, at now: Double) -> Bool {
        guard !samples.isEmpty else { return false }
        guard timestamp.isFinite, abs(timestamp - now) < 10 else { failed = true; return false }
        if let last = samples.lastIndex(where: { $0 != 0 }) {
            zeroFramesAfterSignal = samples.count - last - 1
        } else if let previous = zeroFramesAfterSignal {
            zeroFramesAfterSignal = min(Self.silenceLimit, previous + samples.count)
        }
        lastPacketAt = now
        return true
    }
}

protocol MeetingSystemAudioConnection {
    var readiness: MeetingSystemAudioReadiness { get }
    var hasDeliveredAudio: Bool { get }
    func stop() async
}

typealias MeetingSystemAudioOpener = (MeetingSystemAudioMode, pid_t?, String?, @escaping ([Float], Double) -> Void) async throws
    -> any MeetingSystemAudioConnection

private final class MeetingSystemAudioSlots: @unchecked Sendable {
    static let shared = MeetingSystemAudioSlots()
    private let lock = NSLock()
    private var occupied: Set<MeetingSystemAudioMode> = []

    func reserve(_ backend: MeetingSystemAudioMode) -> Bool { lock.withLock { occupied.insert(backend).inserted } }
    func isReserved(_ backend: MeetingSystemAudioMode) -> Bool { lock.withLock { occupied.contains(backend) } }
    func release(_ backend: MeetingSystemAudioMode) { lock.withLock { _ = occupied.remove(backend) } }
}

private enum MeetingSystemAudioOpenResult {
    case connected(any MeetingSystemAudioConnection), sourceAbsent, unavailable, permissionDenied
}

private final class MeetingSystemAudioOpen: @unchecked Sendable {
    private typealias Reply = CheckedContinuation<MeetingSystemAudioOpenResult, Never>
    private enum State {
        case starting, waiting(Reply), active, retired
    }
    private let lock = NSLock()
    private var state = State.starting

    private func wait(_ reply: Reply) -> Bool {
        lock.withLock {
            guard case .starting = state else { return false }
            state = .waiting(reply)
            return true
        }
    }

    @discardableResult
    private func resolve(_ result: MeetingSystemAudioOpenResult) -> Bool {
        let reply: Reply? = lock.withLock {
            if case .starting = state { state = .retired }
            guard case let .waiting(reply) = state else { return nil }
            if case .connected = result { state = .active }
            else { state = .retired }
            return reply
        }
        reply?.resume(returning: result)
        return reply != nil
    }

    func retire() { lock.withLock { state = .retired } }

    private func deliver(_ work: () -> Void) {
        lock.withLock { if case .active = state { work() } }
    }

    func run(backend: MeetingSystemAudioMode, hostPID: pid_t?, sourceID: String?, timeout: Duration,
             open: @escaping MeetingSystemAudioOpener,
             receive: @escaping ([Float], Double) -> Void) async -> MeetingSystemAudioOpenResult {
        let slots = MeetingSystemAudioSlots.shared
        guard slots.reserve(backend) else { return .unavailable }
        let deadline = ContinuousClock.now.advanced(by: timeout)
        let timer = Task {
            do {
                try await Task.sleep(until: deadline, clock: .continuous)
                self.resolve(.unavailable)
            } catch is CancellationError {}
        }
        defer { timer.cancel() }
        return await withTaskCancellationHandler {
            await withCheckedContinuation { reply in
                guard wait(reply) else {
                    slots.release(backend)
                    reply.resume(returning: .unavailable)
                    return
                }
                // macOS can block in an open that Swift cannot cancel. The worker keeps
                // the backend slot until a late connection has been stopped.
                Task.detached {
                    do {
                        let source = try await open(backend, hostPID, sourceID) { samples, time in
                            self.deliver { receive(samples, time) }
                        }
                        if ContinuousClock.now < deadline && self.resolve(.connected(source)) { return }
                        self.resolve(.unavailable)
                        await source.stop()
                    } catch {
                        slots.release(backend)
                        if error is MeetingSystemAudioSourceAbsent { self.resolve(.sourceAbsent) }
                        else { self.resolve(isSystemCaptureDenial(error) ? .permissionDenied : .unavailable) }
                        return
                    }
                    slots.release(backend)
                }
            }
        } onCancel: {
            self.resolve(.unavailable)
        }
    }
}

// The supervisor serializes start and stop. Audio callbacks use queue and healthLock.
private final class MeetingSystemAudioSource: NSObject, SCStreamDelegate, SCStreamOutput, MeetingSystemAudioConnection, @unchecked Sendable {
    private let queue = DispatchQueue(label: "jard.capture.meeting-system", autoreleaseFrequency: .workItem)
    private let pending = DispatchSemaphore(value: 48)
    private let healthLock = NSLock()
    private let backend: MeetingSystemAudioMode
    private var health = MeetingSystemAudioHealth(openedAt: hostSeconds())
    private let converter = MonoConverter()
    private let receive: ([Float], Double) -> Void
    private var screen: SCStream?
    private var tap: MeetingAudioTap?
    private var outputRoute: MeetingOutputRoute?
    private var selectedOutput: SelectedMeetingOutput?
    private var selectedApplication: SelectedMeetingApplication?
    private var hostPID: pid_t?
    private var nextOutputPoll = -Double.infinity
    private var outputActiveSince: Double?

    init(backend: MeetingSystemAudioMode, receive: @escaping ([Float], Double) -> Void) {
        self.backend = backend
        self.receive = receive
    }

    func start(hostPID: pid_t?, sourceID: String?) async throws {
        if backend == .tap {
            self.hostPID = hostPID
            let route: MeetingTapRoute
            if let sourceID, sourceID.hasPrefix("app:") {
                let bundle = String(sourceID.dropFirst(4))
                guard let processes = meetingPlaybackProcesses(hostPID: hostPID) else {
                    throw CaptureError("Could not read Mac audio applications.")
                }
                let matching = processes.filter { $0.bundle == bundle }
                guard !matching.isEmpty else { throw MeetingSystemAudioSourceAbsent() }
                let app = SelectedMeetingApplication(bundle: bundle, processes: matching, now: hostSeconds())
                route = .application(app.processes.sorted())
                selectedApplication = app
            } else if let sourceID {
                guard let devices = meetingOutputDevices() else {
                    throw CaptureError("Could not read Mac audio outputs.")
                }
                guard let output = devices.first(where: { $0.uid == sourceID }) else { throw MeetingSystemAudioSourceAbsent() }
                selectedOutput = SelectedMeetingOutput(device: output)
                route = .device(output.uid)
            } else {
                outputRoute = MeetingOutputRoute(at: hostSeconds(), uid: defaultOutputUID())
                route = .all
            }
            tap = try await withCheckedThrowingContinuation { continuation in
                DispatchQueue.global(qos: .userInitiated).async {
                    continuation.resume(with: Result {
                        try MeetingAudioTap(hostPID: hostPID, route: route) { [weak self] input, time, format in
                            self?.receiveTap(input, at: time, format: format)
                        }
                    })
                }
            }
        } else {
            screen = try await openScreenSystemAudio(delegate: self, output: self, queue: queue)
        }
        healthLock.withLock { health.openedAt = hostSeconds() }
    }

    func stop() async {
        if let screen {
            try? await screen.stopCapture()
            self.screen = nil
        }
        if let tap {
            await withCheckedContinuation { (continuation: CheckedContinuation<Void, Never>) in
                DispatchQueue.global(qos: .userInitiated).async {
                    tap.stop()
                    continuation.resume()
                }
            }
            self.tap = nil
        }
        queue.sync { try? converter.finish(emit: forward) }
    }

    var readiness: MeetingSystemAudioReadiness {
        let now = hostSeconds()
        if outputRoute?.changed(at: now, read: defaultOutputUID) == true { return .routeChanged }
        if outputRoute != nil && now >= nextOutputPoll {
            nextOutputPoll = now + 1
            let excluded = Set([getpid(), getppid(), hostPID].compactMap { $0 })
            outputActiveSince = meetingOutputIsPlaying(excluding: excluded) ? outputActiveSince ?? now : nil
        }
        selectedOutput?.refresh(at: now)
        selectedApplication?.refresh(at: now, hostPID: hostPID)
        if selectedOutput?.missing == true || selectedApplication?.changed == true { return .routeChanged }
        return healthLock.withLock {
            health.readiness(for: backend, at: now, scoped: selectedOutput != nil || selectedApplication != nil,
                             expectedSince: selectedOutput?.activeSince ?? selectedApplication?.activeSince ?? outputActiveSince)
        }
    }

    var hasDeliveredAudio: Bool { healthLock.withLock { health.hasDeliveredAudio } }

    private func fail() { healthLock.withLock { health.failed = true } }

    private func forward(_ samples: [Float], at timestamp: Double) {
        guard healthLock.withLock({ health.receive(samples, timestamp: timestamp, at: hostSeconds()) }) else { return }
        receive(samples, timestamp)
    }

    private func receiveTap(_ input: UnsafePointer<AudioBufferList>, at time: AudioTimeStamp, format: AVAudioFormat) {
        let source = UnsafeMutableAudioBufferListPointer(UnsafeMutablePointer(mutating: input))
        let bytesPerFrame = Int(format.streamDescription.pointee.mBytesPerFrame)
        let count = Int(source.first?.mDataByteSize ?? 0) / bytesPerFrame
        guard count > 0, count <= 65_536 else { return }
        guard pending.wait(timeout: .now()) == .success else { return }
        guard let pcm = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: AVAudioFrameCount(count)) else {
            pending.signal()
            fail()
            return
        }
        pcm.frameLength = AVAudioFrameCount(count)
        let destination = UnsafeMutableAudioBufferListPointer(pcm.mutableAudioBufferList)
        let byteCount = count * bytesPerFrame
        guard source.count == destination.count,
              source.allSatisfy({ $0.mData != nil && $0.mDataByteSize >= byteCount }),
              destination.allSatisfy({ $0.mData != nil && $0.mDataByteSize >= byteCount }) else {
            pending.signal()
            fail()
            return
        }
        for index in source.indices {
            destination[index].mData!.copyMemory(from: source[index].mData!, byteCount: byteCount)
        }
        let capturedAt = time.mFlags.contains(.hostTimeValid)
            ? AVAudioTime.seconds(forHostTime: time.mHostTime) : hostSeconds() - Double(count) / format.sampleRate
        queue.async {
            defer { self.pending.signal() }
            do { try self.converter.append(pcm, at: capturedAt, emit: self.forward) }
            catch { self.fail() }
        }
    }

    func stream(_ stream: SCStream, didStopWithError error: Error) {
        healthLock.withLock {
            health.failed = true
            if isSystemCaptureDenial(error) { health.permissionDenied = true }
        }
    }

    func stream(_ stream: SCStream, didOutputSampleBuffer sample: CMSampleBuffer, of type: SCStreamOutputType) {
        guard type == .audio else { return }
        do {
            try withScreenAudio(sample) { pcm, time in try converter.append(pcm, at: time, emit: forward) }
        } catch { fail() }
    }
}

func openMeetingSystemAudio(_ backend: MeetingSystemAudioMode, hostPID: pid_t?, sourceID: String?,
                            receive: @escaping ([Float], Double) -> Void) async throws -> any MeetingSystemAudioConnection {
    let source = MeetingSystemAudioSource(backend: backend, receive: receive)
    do {
        try await source.start(hostPID: hostPID, sourceID: sourceID)
        return source
    } catch {
        await source.stop()
        throw error
    }
}

enum MeetingSystemAudioRetry {
    case elapsed, available, cancelled
}

private func meetingConsoleAvailable() -> Bool {
    guard let session = CGSessionCopyCurrentDictionary() as? [String: Any],
          session[kCGSessionOnConsoleKey as String] as? Bool == true else { return false }
    return session["CGSSessionScreenIsLocked"] as? Bool != true && CGDisplayIsAsleep(CGMainDisplayID()) == 0
}

func waitForMeetingSystemAudioRetry(_ delay: Duration, becameAvailable: () -> Bool) async -> MeetingSystemAudioRetry {
    let deadline = ContinuousClock.now.advanced(by: delay)
    while !Task.isCancelled {
        if becameAvailable() { return .available }
        let remaining = ContinuousClock.now.duration(to: deadline)
        if remaining <= .zero { return .elapsed }
        do { try await Task.sleep(for: min(remaining, .milliseconds(250))) }
        catch { return .cancelled }
    }
    return .cancelled
}

func superviseMeetingSystemAudio(mode: MeetingSystemAudioMode, hostPID: pid_t?,
                                 receive: @escaping (UUID, [Float], Double) -> Void,
                                 change: (Bool, MeetingSystemAudioMode?) -> Void,
                                 permissionDenied: () -> Void = {},
                                 selectedSourceID: @escaping () -> String? = { nil },
                                 open: @escaping MeetingSystemAudioOpener = openMeetingSystemAudio,
                                 openTimeout: Duration = .seconds(3),
                                 pause: (Duration) async -> Bool = { duration in
                                     do { try await Task.sleep(for: duration); return true }
                                     catch { return false }
                                 },
                                 consoleAvailable: @escaping () -> Bool = meetingConsoleAvailable,
                                 waitForRetry: (Duration, () -> Bool) async -> MeetingSystemAudioRetry
                                     = waitForMeetingSystemAudioRetry) async {
    var delay = 1
    var unavailable = false
    var deniedOutput: String?
    var waitingForSource: String?
    let slots = MeetingSystemAudioSlots.shared
    func reportUnavailable() {
        if !unavailable { change(false, nil); unavailable = true }
    }
    captureLoop: while !Task.isCancelled {
        let selected = selectedSourceID()
        if deniedOutput != selected { deniedOutput = nil }
        if waitingForSource != selected { waitingForSource = nil }
        let consoleWasAvailable = consoleAvailable()
        var blocked = [MeetingSystemAudioMode]()
        // A ScreenCaptureKit fallback would record other devices too.
        for backend in selected == nil ? mode.backends : [.tap] {
            if slots.isReserved(backend) {
                blocked.append(backend)
                continue
            }
            let id = UUID()
            let attempt = MeetingSystemAudioOpen()
            let result = await attempt.run(backend: backend, hostPID: hostPID, sourceID: selected,
                                           timeout: openTimeout, open: open,
                                           receive: { samples, time in receive(id, samples, time) })
            waitingForSource = nil
            guard case let .connected(source) = result else {
                if Task.isCancelled { return }
                let nextSelection = selectedSourceID()
                if nextSelection != selected {
                    waitingForSource = nextSelection
                    delay = 1
                    continue captureLoop
                }
                if case .sourceAbsent = result {
                    waitingForSource = selected
                    // A nil backend clears an earlier warning without claiming to have reopened a tap.
                    if unavailable { change(true, nil); unavailable = false }
                    deniedOutput = nil
                    break
                }
                if case .permissionDenied = result {
                    if selected == nil { permissionDenied(); return }
                    if deniedOutput != selected { permissionDenied(); deniedOutput = selected }
                    unavailable = true
                    break
                }
                reportUnavailable()
                continue
            }
            var reportedAvailable = false
            var firstPacketAt: Double?
            var failure: MeetingSystemAudioReadiness?
            while !Task.isCancelled && selectedSourceID() == selected {
                let readiness = source.readiness
                if readiness == .failed || readiness == .permissionDenied || readiness == .routeChanged {
                    failure = readiness
                    break
                }
                if readiness == .ready && !reportedAvailable {
                    reportedAvailable = true
                    change(true, backend)
                    unavailable = false
                    deniedOutput = nil
                }
                if firstPacketAt == nil && source.hasDeliveredAudio { firstPacketAt = hostSeconds() }
                if !(await pause(.milliseconds(250))) { break }
            }
            let nextSelection = selectedSourceID()
            let selectionChanged = nextSelection != selected
            if (failure == nil && !selectionChanged) || Task.isCancelled {
                await source.stop()
                attempt.retire()
                slots.release(backend)
                return
            }
            let stable = firstPacketAt.map { hostSeconds() - $0 >= 6 } ?? false
            attempt.retire()
            Task.detached {
                await source.stop()
                slots.release(backend)
            }
            if selectionChanged {
                waitingForSource = nextSelection
                if nextSelection == nil { reportUnavailable() }
                delay = 1
                continue captureLoop
            }
            if failure == .routeChanged {
                // Keep the transition quiet even if the retired tap takes time to close.
                waitingForSource = selected
                delay = 1
                break
            }
            if failure == .permissionDenied {
                if selected == nil { permissionDenied(); return }
                if deniedOutput != selected { permissionDenied(); deniedOutput = selected }
                unavailable = true
                break
            }
            reportUnavailable()
            if stable { delay = 1 }
        }
        if waitingForSource == nil { reportUnavailable() }
        let retry = await waitForRetry(.seconds(selected == nil ? delay : min(delay, 2))) {
            selectedSourceID() != selected || (!consoleWasAvailable && consoleAvailable()) || blocked.contains { !slots.isReserved($0) }
        }
        switch retry {
        case .cancelled: return
        case .available:
            if selectedSourceID() != selected || (!consoleWasAvailable && consoleAvailable()) { delay = 1 }
        case .elapsed:
            delay = min(30, delay * 2)
        }
    }
}
