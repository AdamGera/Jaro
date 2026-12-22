import AVFAudio
import Foundation

/// Live words from the speech model in keyboard (Settings › Labs › Live words from the speech
/// model): the capture's chunks are resampled to 16 kHz and kept, and about once a second the
/// loaded Parakeet reads the whole recording so far again (`KeyboardParakeet.preview`). Each read
/// replaces the words on screen, its last words the tentative tail.
/// Only for the preview: the dictation's own text still comes from the recording once it stops
/// (`KeyboardTranscription`), which waits for a read still running.
@MainActor
final class ParakeetLiveTranscriber: LiveTranscriptSource {
    var onUpdate: ((LiveTranscript) -> Void)?
    var onFailure: ((String) -> Void)?

    private let inputFormat: AVAudioFormat
    private let modelFormat: AVAudioFormat
    private let converter: AVAudioConverter?
    private let log: (String) -> Void
    private var samples: [Float] = []
    private var lastReadAt = 0
    private var reading: Task<Void, Never>?
    private var missed = 0
    private var reads = 0
    private var stopped = false

    init?(sampleRate: Double, log: @escaping (String) -> Void) {
        guard let input = AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: sampleRate, channels: 1, interleaved: true),
              let model = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: ParakeetLiveWords.sampleRate, channels: 1, interleaved: false) else {
            return nil
        }
        inputFormat = input
        modelFormat = model
        converter = AVAudioConverter(from: input, to: model)
        self.log = log
        samples.reserveCapacity(Int(ParakeetLiveWords.sampleRate) * 20)
    }

    func append(_ pcm: Data) {
        guard !stopped, !pcm.isEmpty else { return }
        // Past the model's longest clip the dictation's text is Apple's: the words stay as they are.
        guard Double(samples.count) / ParakeetLiveWords.sampleRate <= KeyboardParakeetBudget.longestAudio else { return }
        guard !stopped, let converter else { return }
        let frames = pcm.count / 2
        guard frames > 0, let source = AVAudioPCMBuffer(pcmFormat: inputFormat, frameCapacity: AVAudioFrameCount(frames)) else { return }
        source.frameLength = AVAudioFrameCount(frames)
        pcm.withUnsafeBytes { raw in
            guard let base = raw.baseAddress, let target = source.int16ChannelData?[0] else { return }
            memcpy(target, base, frames * 2)
        }
        let capacity = AVAudioFrameCount((Double(frames) * ParakeetLiveWords.sampleRate / inputFormat.sampleRate).rounded(.up) + 32)
        guard let converted = AVAudioPCMBuffer(pcmFormat: modelFormat, frameCapacity: capacity) else { return }
        let once = OneShotInput(source)
        var error: NSError?
        converter.convert(to: converted, error: &error) { _, status in once.next(status) }
        guard error == nil, let channel = converted.floatChannelData?[0] else { return }
        samples.append(contentsOf: UnsafeBufferPointer(start: channel, count: Int(converted.frameLength)))
        readIfDue()
    }

    func stop() {
        guard !stopped else { return }
        stopped = true
        onUpdate = nil
        // A read in flight finishes on its own; `KeyboardParakeet.transcribe` waits for it.
        reading = nil
        samples = []
        log("live: parakeet stopped after \(reads) reads")
    }

    private func readIfDue() {
        guard !stopped, ParakeetLiveWords.shouldRead(
            samples: samples.count, lastReadAt: lastReadAt, reading: reading != nil
        ) else { return }
        lastReadAt = samples.count
        let audio = samples
        reading = Task { [weak self] in
            let text = await KeyboardParakeet.shared.preview(audio)
            guard let self, !self.stopped else { return }
            self.reading = nil
            self.received(text)
            self.readIfDue()
        }
    }

    private func received(_ text: String?) {
        guard let text else {
            missed += 1
            if missed >= ParakeetLiveWords.patience {
                fail("\(missed) reads in a row couldn't run")
            }
            return
        }
        missed = 0
        reads += 1
        onUpdate?(ParakeetLiveWords.transcript(text))
    }

    private func fail(_ reason: String) {
        guard !stopped else { return }
        log("live: parakeet gave up: \(reason)")
        let failure = onFailure
        stop()
        failure?(reason)
    }
}
