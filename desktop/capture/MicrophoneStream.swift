import AudioToolbox
import AVFoundation
import CoreAudio
import Synchronization

struct MicrophoneStartupTimeout: LocalizedError {
    let errorDescription: String?

    init(_ device: InputDevice) {
        errorDescription = microphoneOpenMessage("The microphone opened but did not deliver audio.", device: device)
    }
}

private func microphoneOpenMessage(_ message: String, device: InputDevice) -> String {
    guard let output = defaultAudioDevice(kAudioHardwarePropertyDefaultOutputDevice) else { return message }
    var address = AudioObjectPropertyAddress(mSelector: kAudioDevicePropertyTransportType,
                                             mScope: kAudioObjectPropertyScopeGlobal, mElement: kAudioObjectPropertyElementMain)
    var transport: UInt32 = 0
    var size = UInt32(MemoryLayout.size(ofValue: transport))
    guard AudioObjectGetPropertyData(output, &address, 0, nil, &size, &transport) == noErr,
          transport == kAudioDeviceTransportTypeBluetooth || transport == kAudioDeviceTransportTypeBluetoothLE else { return message }
    address.mSelector = kAudioDevicePropertyNominalSampleRate
    var rate: Double = 0
    size = UInt32(MemoryLayout.size(ofValue: rate))
    guard AudioObjectGetPropertyData(output, &address, 0, nil, &size, &rate) == noErr,
          rate > 0, rate <= 32_000 else { return message }
    let remedy = device.isBluetooth ? "Choose the built-in microphone in Jaro’s Voice Input settings."
        : "Select the Mac’s built-in microphone in System Settings → Sound → Input, then try again."
    return message + " Your Bluetooth headset may be in call mode. " + remedy
}

/// A single-device HAL input unit. The system output is never part of the stream.
final class MicrophoneStream {
    private static let inputBus: AudioUnitElement = 1
    private static let outputBus: AudioUnitElement = 0
    private var unit: AudioUnit?
    private let render: MicrophoneRender
    private let device: AudioDeviceID
    private var listeners: [AudioObjectPropertyAddress] = []
    private let listenerQueue = DispatchQueue.global(qos: .userInitiated)
    private let listener: AudioObjectPropertyListenerBlock

    var isRunning: Bool { unit != nil && !render.failed }

    init(_ selected: InputDevice, receive: @escaping (AVAudioPCMBuffer, Double) -> Void,
         interrupted: @escaping (String) -> Void = { _ in }) throws {
        guard selected.id != 0 else { throw CaptureError("The selected microphone is unavailable.") }
        func check(_ status: OSStatus, _ operation: String) throws {
            guard status == noErr else {
                let message = "Could not open the microphone. Core Audio could not \(operation) (\(status))."
                throw CaptureError(microphoneOpenMessage(message, device: selected))
            }
        }

        var description = AudioComponentDescription(componentType: kAudioUnitType_Output,
            componentSubType: kAudioUnitSubType_HALOutput, componentManufacturer: kAudioUnitManufacturer_Apple,
            componentFlags: 0, componentFlagsMask: 0)
        guard let component = AudioComponentFindNext(nil, &description) else {
            throw CaptureError("The Core Audio microphone input unit is unavailable.")
        }
        var created: AudioUnit?
        try check(AudioComponentInstanceNew(component, &created), "create the input unit")
        guard let created else { throw CaptureError("The Core Audio microphone input unit is unavailable.") }
        var opened = false
        var context: MicrophoneRender?
        defer {
            if !opened {
                AudioOutputUnitStop(created)
                context?.close()
                AudioUnitUninitialize(created)
                AudioComponentInstanceDispose(created)
                withExtendedLifetime(context) {}
            }
        }

        var enabled: UInt32 = 1
        var disabled: UInt32 = 0
        let idSize = UInt32(MemoryLayout<UInt32>.size)
        try check(AudioUnitSetProperty(created, kAudioOutputUnitProperty_EnableIO, kAudioUnitScope_Input,
                                       Self.inputBus, &enabled, idSize), "enable input")
        try check(AudioUnitSetProperty(created, kAudioOutputUnitProperty_EnableIO, kAudioUnitScope_Output,
                                       Self.outputBus, &disabled, idSize), "disable output")
        var id = selected.id
        try check(AudioUnitSetProperty(created, kAudioOutputUnitProperty_CurrentDevice, kAudioUnitScope_Global,
                                       Self.outputBus, &id, idSize), "select the input device")

        var native = AudioStreamBasicDescription()
        let formatSize = UInt32(MemoryLayout.size(ofValue: native))
        var size = formatSize
        try check(AudioUnitGetProperty(created, kAudioUnitProperty_StreamFormat, kAudioUnitScope_Input,
                                       Self.inputBus, &native, &size), "read the microphone format")
        guard let format = microphoneBufferFormat(native) else {
            throw CaptureError(microphoneOpenMessage("The microphone reported an unavailable input format.", device: selected))
        }
        var client = format.streamDescription.pointee
        try check(AudioUnitSetProperty(created, kAudioUnitProperty_StreamFormat, kAudioUnitScope_Output,
                                       Self.inputBus, &client, formatSize), "set the microphone format")

        var frames: UInt32 = 0
        size = idSize
        try check(AudioUnitGetProperty(created, kAudioUnitProperty_MaximumFramesPerSlice, kAudioUnitScope_Global,
                                       Self.outputBus, &frames, &size), "read the input buffer size")
        var frameAddress = AudioObjectPropertyAddress(mSelector: kAudioDevicePropertyBufferFrameSize,
            mScope: kAudioObjectPropertyScopeGlobal, mElement: kAudioObjectPropertyElementMain)
        var deviceFrames: UInt32 = 0
        size = idSize
        if AudioObjectGetPropertyData(id, &frameAddress, 0, nil, &size, &deviceFrames) == noErr, deviceFrames > frames {
            frames = deviceFrames
            try check(AudioUnitSetProperty(created, kAudioUnitProperty_MaximumFramesPerSlice, kAudioUnitScope_Global,
                                           Self.outputBus, &frames, idSize), "set the input buffer size")
        }

        let render = try MicrophoneRender(unit: created, format: format, frames: frames,
                                          receive: receive, interrupted: interrupted)
        context = render
        var callback = AURenderCallbackStruct(inputProc: { context, flags, time, _, frames, _ in
            let render = Unmanaged<MicrophoneRender>.fromOpaque(context).takeUnretainedValue()
            return render.capture(flags: flags, time: time, bus: MicrophoneStream.inputBus, frames: frames)
        }, inputProcRefCon: Unmanaged.passUnretained(render).toOpaque())
        try check(AudioUnitSetProperty(created, kAudioOutputUnitProperty_SetInputCallback, kAudioUnitScope_Global,
                                       Self.outputBus, &callback, UInt32(MemoryLayout.size(ofValue: callback))),
                  "register the input callback")
        try check(AudioUnitInitialize(created), "initialize the input unit")
        try check(AudioOutputUnitStart(created), "start the input unit")
        guard let firstStatus = render.waitForAudio() else { throw MicrophoneStartupTimeout(selected) }
        try check(firstStatus, "receive audio from the input unit")

        self.unit = created
        self.render = render
        self.device = id
        self.listener = { [weak render] _, _ in
            render?.inputFormatChanged()
        }
        opened = true
        watch(kAudioDevicePropertyNominalSampleRate, scope: kAudioObjectPropertyScopeGlobal)
        watch(kAudioDevicePropertyDeviceIsAlive, scope: kAudioObjectPropertyScopeGlobal)
        watch(kAudioDevicePropertyStreamFormat, scope: kAudioObjectPropertyScopeInput)
    }

    private func watch(_ selector: AudioObjectPropertySelector, scope: AudioObjectPropertyScope) {
        var address = AudioObjectPropertyAddress(mSelector: selector, mScope: scope,
                                                 mElement: kAudioObjectPropertyElementMain)
        if AudioObjectHasProperty(device, &address),
           AudioObjectAddPropertyListenerBlock(device, &address, listenerQueue, listener) == noErr {
            listeners.append(address)
        }
    }

    func activate() { render.activate() }

    func close() {
        guard let unit else { return }
        self.unit = nil
        for var address in listeners {
            AudioObjectRemovePropertyListenerBlock(device, &address, listenerQueue, listener)
        }
        AudioOutputUnitStop(unit)
        render.close()
        AudioUnitUninitialize(unit)
        AudioComponentInstanceDispose(unit)
    }

    deinit { close() }
}

func microphoneBufferFormat(_ native: AudioStreamBasicDescription) -> AVAudioFormat? {
    let channels = native.mChannelsPerFrame
    guard native.mSampleRate.isFinite, native.mSampleRate > 0, channels > 0, channels <= 1024 else { return nil }
    if channels <= 2 {
        return AVAudioFormat(standardFormatWithSampleRate: native.mSampleRate, channels: channels)
    }
    let tag = kAudioChannelLayoutTag_DiscreteInOrder | channels
    guard let layout = AVAudioChannelLayout(layoutTag: tag) else { return nil }
    return AVAudioFormat(standardFormatWithSampleRate: native.mSampleRate, channelLayout: layout)
}

/// The HAL callback only renders into preallocated buffers. Conversion and WAV delivery
/// run on a serial queue. An overrun is an interruption rather than a silent audio gap.
private final class MicrophoneRender {
    private final class Packet {
        let buffer: AVAudioPCMBuffer
        var time = 0.0
        init(_ buffer: AVAudioPCMBuffer) { self.buffer = buffer }
    }

    private let unit: AudioUnit
    private let packets: [Packet]
    private let sampleRate: Double
    private let first = DispatchSemaphore(value: 0)
    private let queue = DispatchQueue(label: "jaro.capture.input-render", qos: .userInitiated, autoreleaseFrequency: .workItem)
    private let queueKey = DispatchSpecificKey<Void>()
    private let signal: DispatchSourceUserDataAdd
    private let receive: (AVAudioPCMBuffer, Double) -> Void
    private let interrupted: (String) -> Void
    private let written = Atomic<Int>(0)
    private let consumed = Atomic<Int>(0)
    private let status = Atomic<OSStatus>(noErr)
    private let delivering = Atomic<Bool>(false)
    private var reported = false
    private static let routeChanged: OSStatus = 1

    var failed: Bool { status.load(ordering: .acquiring) != noErr }

    init(unit: AudioUnit, format: AVAudioFormat, frames: UInt32,
         receive: @escaping (AVAudioPCMBuffer, Double) -> Void, interrupted: @escaping (String) -> Void) throws {
        let count = 32
        guard frames > 0,
              Int(frames) * Int(format.channelCount) * MemoryLayout<Float>.size * count <= 32 * 1024 * 1024 else {
            throw CaptureError("The microphone reported an unsupported buffer size.")
        }
        self.unit = unit
        self.sampleRate = format.sampleRate
        self.receive = receive
        self.interrupted = interrupted
        packets = try (0..<count).map { _ in
            guard let buffer = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: frames) else {
                throw CaptureError("Could not allocate the microphone buffers.")
            }
            return Packet(buffer)
        }
        signal = DispatchSource.makeUserDataAddSource(queue: queue)
        queue.setSpecific(key: queueKey, value: ())
        signal.setEventHandler { [weak self] in self?.drain() }
        signal.activate()
    }

    func waitForAudio() -> OSStatus? {
        guard first.wait(timeout: .now() + .milliseconds(1500)) == .success else { return nil }
        return status.load(ordering: .acquiring)
    }

    func activate() {
        delivering.store(true, ordering: .releasing)
        signal.add(data: 1)
    }

    func capture(flags: UnsafeMutablePointer<AudioUnitRenderActionFlags>, time: UnsafePointer<AudioTimeStamp>,
                 bus: AudioUnitElement, frames: UInt32) -> OSStatus {
        guard !failed, frames > 0 else { return noErr }
        let next = written.load(ordering: .relaxed)
        let packet = packets[next % packets.count]
        guard frames <= packet.buffer.frameCapacity, next - consumed.load(ordering: .acquiring) < packets.count else {
            fail(kAudioUnitErr_TooManyFramesToProcess)
            return kAudioUnitErr_TooManyFramesToProcess
        }
        packet.buffer.frameLength = frames
        let result = AudioUnitRender(unit, flags, time, bus, frames, packet.buffer.mutableAudioBufferList)
        guard result == noErr else { fail(result); return result }
        guard !failed else { return noErr }
        packet.time = time.pointee.mFlags.contains(.hostTimeValid)
            ? AVAudioTime.seconds(forHostTime: time.pointee.mHostTime)
            : hostSeconds() - Double(frames) / sampleRate
        written.store(next + 1, ordering: .releasing)
        if next == 0 { first.signal() }
        signal.add(data: 1)
        return noErr
    }

    func inputFormatChanged() { fail(Self.routeChanged) }

    private func fail(_ error: OSStatus) {
        guard status.compareExchange(expected: noErr, desired: error,
                                     ordering: .acquiringAndReleasing).exchanged else { return }
        first.signal()
        signal.add(data: 1)
    }

    private func drain() {
        guard delivering.load(ordering: .acquiring) else { return }
        var next = consumed.load(ordering: .relaxed)
        // Drain a snapshot to keep shutdown bounded even if packets are still arriving.
        let end = written.load(ordering: .acquiring)
        while next < end && delivering.load(ordering: .relaxed) {
            let packet = packets[next % packets.count]
            receive(packet.buffer, packet.time)
            next += 1
            consumed.store(next, ordering: .releasing)
        }
        let failure = status.load(ordering: .acquiring)
        if failure != noErr && !reported {
            reported = true
            interrupted(failure == Self.routeChanged ? "The microphone’s input format changed."
                : "The microphone stopped delivering audio (Core Audio \(failure)).")
        }
    }

    func close() {
        if DispatchQueue.getSpecific(key: queueKey) != nil {
            // A consumer can release its owner during delivery.
            delivering.store(false, ordering: .releasing)
            reported = true
        } else {
            queue.sync {
                reported = true
                drain()
                delivering.store(false, ordering: .releasing)
            }
        }
        signal.cancel()
    }
}
