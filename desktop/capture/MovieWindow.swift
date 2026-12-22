import AVKit
import SwiftUI

// A short-lived AppKit window owns playback. The Rust worker uses the same
// decoder, timebase, effects and track mapping for preview and final output.
@MainActor final class MovieWindow: NSObject, ObservableObject, NSWindowDelegate {
    struct Info: Decodable {
        let duration: Int
        let audio, split, camera: Bool
    }
    static let keys = ["volume", "mic", "system", "zoom", "x", "y", "saturation", "brightness",
                       "maskX", "maskY", "maskWidth", "maskHeight", "maskStart", "maskEnd", "corner", "size"]
    static let defaults = [100, 100, 100, 100, 50, 50, 100, 0, 10, 10, 25, 15, 0, 0, 4, 25]

    let source: URL
    let scratch: URL
    let info: Info
    let player: AVPlayer
    var selection: [String: Any] = [:]
    private var renderer: Process?
    private var previewFile: URL?
    @Published var start = 0
    @Published var end: Int
    @Published var settings = Dictionary(uniqueKeysWithValues: zip(keys, defaults))
    @Published var mask = false
    // Store original timestamps so shortening and extending a trim is reversible.
    @Published var layers = [[Int]]()
    var visibleLayers: [[Int]] {
        layers.compactMap { original in
            var layer = original
            layer[4] = max(start, layer[4])
            layer[5] = min(end, layer[5])
            return layer[4] < layer[5] ? layer : nil
        }
    }
    @Published var camera = false
    @Published var rendering = false
    @Published var previewing = false
    @Published var message = ""

    init(file: URL, info: Info, scratch: URL) {
        source = file
        self.info = info
        self.scratch = scratch
        end = info.duration
        player = AVPlayer(url: file)
        super.init()
        settings["maskEnd"] = end
    }

    var edits: [String: Int] {
        var values = settings
        if !mask {
            for key in Self.keys where key.hasPrefix("mask") { values[key] = 0 }
        }
        values["recordedCamera"] = camera ? 1 : 0
        if !camera { values["corner"] = 0 }
        return values
    }

    func showSource(at time: Int) {
        player.pause()
        if previewing {
            player.replaceCurrentItem(with: AVPlayerItem(url: source))
            previewing = false
        }
        player.seek(to: CMTime(value: Int64(time), timescale: 1000), toleranceBefore: .zero, toleranceAfter: .zero)
        message = ""
    }

    func adjust(starting: Bool, at time: Int) {
        let followEnd = settings["maskEnd"] == end
        let followStart = settings["maskStart"] == start
        if starting { start = min(max(0, time), end - 500) }
        else { end = max(start + 500, min(time, info.duration)) }
        if followStart { settings["maskStart"] = start }
        if followEnd { settings["maskEnd"] = end }
        settings["maskStart"] = min(end - 1, max(start, settings["maskStart"] ?? start))
        settings["maskEnd"] = max(settings["maskStart"]! + 1, min(end, settings["maskEnd"] ?? end))
        showSource(at: starting ? start : end)
    }

    func preview() {
        guard renderer == nil else { return }
        showSource(at: start)
        if let previewFile { try? FileManager.default.removeItem(at: previewFile) }
        let output = scratch.appendingPathComponent(UUID().uuidString + ".mp4")
        previewFile = output
        let process = Process()
        process.executableURL = Bundle.main.executableURL?.deletingLastPathComponent().appendingPathComponent("jaro-video")
        let values = edits
        var arguments = ["--preview", source.path, output.path, "h264_videotoolbox",
                         camera ? "@recorded" : "-", String(start), String(end)]
        arguments += Self.keys.map { String(values[$0]!) }
        for layer in visibleLayers {
            arguments.append(layer.map { String($0) }.joined(separator: ","))
        }
        process.arguments = arguments
        process.standardOutput = FileHandle.nullDevice
        process.standardError = FileHandle.nullDevice
        process.terminationHandler = { [weak self] child in
            DispatchQueue.main.async {
                guard let self, self.renderer === child else { return }
                self.rendering = false
                self.renderer = nil
                guard child.terminationStatus == 0 else {
                    self.message = "Could not render this selection."
                    return
                }
                self.previewing = true
                self.player.replaceCurrentItem(with: AVPlayerItem(url: output))
                self.player.play()
            }
        }
        do {
            rendering = true
            renderer = process
            try process.run()
        } catch {
            renderer = nil
            rendering = false
            message = "Could not start the video editor."
        }
    }

    func close(save: Bool) {
        if save {
            var output: [String: Any] = edits
            output["layers"] = visibleLayers
            selection = ["startMs": start, "endMs": end, "edits": output]
        }
        player.pause()
        if let process = renderer, process.isRunning { process.terminate() }
        renderer = nil
        NSApp.stop(nil)
        // Wake the event loop even when closing from a SwiftUI command.
        if let event = NSEvent.otherEvent(with: .applicationDefined, location: .zero, modifierFlags: [],
            timestamp: 0, windowNumber: 0, context: nil, subtype: 0, data1: 0, data2: 0) {
            NSApp.postEvent(event, atStart: true)
        }
    }
    func windowWillClose(_ notification: Notification) { close(save: false) }

    static func edit(file: URL, metadata: String, scratch: URL) -> [String: Any] {
        guard let info = try? JSONDecoder().decode(Info.self, from: Data(metadata.utf8)),
              (500...10802000).contains(info.duration) else { return [:] }
        let model = MovieWindow(file: file, info: info, scratch: scratch)
        let window = NSWindow(contentViewController: NSHostingController(rootView: MovieControls(model: model)))
        window.styleMask = [.titled, .closable, .resizable, .miniaturizable]
        window.title = "Edit recording"
        window.isReleasedWhenClosed = false
        window.delegate = model
        window.setContentSize(NSSize(width: 1000, height: 620))
        window.center()
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        NSApp.run()
        return model.selection
    }
}

private struct MovieControls: View {
    @ObservedObject var model: MovieWindow

    private func slider(_ label: String, _ key: String, _ range: ClosedRange<Int>, time: Bool = false) -> some View {
        let value = model.settings[key]!
        return VStack(spacing: 4) {
            HStack {
                Text(label)
                Spacer()
                Text(time ? seconds(value) : "\(value)%").foregroundStyle(.secondary).monospacedDigit()
            }
            Slider(value: Binding(get: { Double(value) }, set: { edited in
                model.settings[key] = Int(edited.rounded())
                if time || model.previewing { model.showSource(at: time ? Int(edited) : model.start) }
            }), in: Double(range.lowerBound)...Double(max(range.lowerBound + 1, range.upperBound)), step: 1)
                .disabled(range.lowerBound == range.upperBound).accessibilityLabel(label)
        }
    }

    private func seconds(_ ms: Int) -> String {
        String(format: "%d:%06.3f", ms / 60000, Double(ms % 60000) / 1000)
    }

    private func effect(_ index: Int, _ layer: [Int]) -> some View {
        func control(_ label: String, _ key: Int, _ lower: Int, _ upper: Int) -> some View {
            let v = layer[key]
            return VStack(spacing: 4) {
                HStack {
                    Text(label)
                    Spacer()
                    Text(key >= 4 ? seconds(v) : "\(v)%").monospacedDigit()
                }
                Slider(value: Binding(get: { Double(v) }, set: { edited in
                    guard model.layers.indices.contains(index) else { return }
                    let value = min(upper, max(lower, Int(edited.rounded())))
                    model.layers[index][key] = value
                    if key >= 4 { model.showSource(at: value) }
                }), in: Double(lower)...Double(max(lower + 1, upper)), step: 1)
                    .disabled(lower == upper).accessibilityLabel(label)
            }
        }
        return DisclosureGroup("\(index + 1). " + (layer[6] == 0 ? "Black mask" : "Highlight")) {
            if layer[4] >= model.end || layer[5] <= model.start {
                Text("Outside the selected clip").foregroundStyle(.secondary)
            }
            control("Left", 0, 0, 100 - layer[2])
            control("Top", 1, 0, 100 - layer[3])
            control("Width", 2, 1, 100 - layer[0])
            control("Height", 3, 1, 100 - layer[1])
            control("From", 4, 0, layer[5] - 1)
            control("To", 5, layer[4] + 1, model.info.duration)
            HStack {
                Button("Move up") { model.layers.swapAt(index, index - 1) }.disabled(index == 0)
                Button("Remove", role: .destructive) { model.layers.remove(at: index) }
            }
        }
    }

    private func boundary(_ starting: Bool) -> some View {
        let label = starting ? "Start" : "End"
        let time = starting ? model.start : model.end
        return HStack {
            Button("Set " + label.lowercased()) {
                let position = model.player.currentTime().seconds
                if position.isFinite { model.adjust(starting: starting, at: Int(position * 1000)) }
            }.disabled(model.previewing).frame(width: 78)
            Slider(value: Binding(get: { Double(time) }, set: { model.adjust(starting: starting, at: Int($0)) }),
                   in: 0...Double(model.info.duration), step: 1).accessibilityLabel(label)
            Text(seconds(time)).monospacedDigit().frame(width: 90, alignment: .trailing)
        }
    }

    var body: some View {
        VStack(spacing: 14) {
            HStack(spacing: 18) {
                VStack(spacing: 12) {
                    VideoPlayer(player: model.player).frame(minWidth: 420, minHeight: 260)
                    HStack {
                        Text(model.previewing ? "Edited preview · first 5 seconds" : "Original recording").foregroundStyle(.secondary)
                        Spacer()
                        if model.rendering { ProgressView().controlSize(.small) }
                        Button(model.previewing ? "Show original" : "Preview edits") {
                            if model.previewing { model.showSource(at: model.start) } else { model.preview() }
                        }
                    }
                    boundary(true)
                    boundary(false)
                }
                Divider()
                Form {
                    if model.info.audio {
                        Section("Audio") {
                            slider("Volume", "volume", 0...200)
                            if model.info.split {
                                slider("Microphone", "mic", 0...200)
                                slider("Computer audio", "system", 0...200)
                            }
                        }
                    }
                    Section("Picture") {
                        slider("Zoom", "zoom", 100...400)
                        if model.settings["zoom"]! > 100 {
                            slider("Horizontal position", "x", 0...100)
                            slider("Vertical position", "y", 0...100)
                        }
                        slider("Brightness", "brightness", -50...50)
                        slider("Saturation", "saturation", 0...200)
                    }
                    if model.info.camera {
                        Section("Camera") {
                            Toggle("Include recorded camera", isOn: $model.camera)
                            if model.camera {
                                Picker("Position", selection: Binding(get: { model.settings["corner"]! },
                                    set: { model.settings["corner"] = $0 })) {
                                    Text("Top left").tag(1)
                                    Text("Top right").tag(2)
                                    Text("Bottom left").tag(3)
                                    Text("Bottom right").tag(4)
                                }
                                slider("Size", "size", 10...50)
                            }
                        }
                    }
                    Section("Timed effects") {
                        ForEach(Array(model.layers.enumerated()), id: \.offset) { index, layer in
                            effect(index, layer)
                        }
                        HStack {
                            Button("Add mask") { model.layers.append([10,10,25,15,model.start,model.end,0]) }
                            Button("Add highlight") { model.layers.append([10,10,25,15,model.start,model.end,1]) }
                        }.disabled(model.layers.count >= 12)
                    }
                    Section("Privacy") {
                        Toggle("Cover a region", isOn: $model.mask)
                        if model.mask {
                            slider("Left", "maskX", 0...(100 - model.settings["maskWidth"]!))
                            slider("Top", "maskY", 0...(100 - model.settings["maskHeight"]!))
                            slider("Width", "maskWidth", 1...(100 - model.settings["maskX"]!))
                            slider("Height", "maskHeight", 1...(100 - model.settings["maskY"]!))
                            slider("From", "maskStart", model.start...(model.settings["maskEnd"]! - 1), time: true)
                            slider("To", "maskEnd", (model.settings["maskStart"]! + 1)...model.end, time: true)
                        }
                    }
                }.formStyle(.grouped).frame(width: 310)
            }.disabled(model.rendering)
            Divider()
            HStack {
                Text(model.message.isEmpty ? "Selected duration  " + seconds(model.end - model.start) : model.message)
                Spacer()
                Button("Cancel") { model.close(save: false) }.keyboardShortcut(.cancelAction)
                Button("Save edited copy…") { model.close(save: true) }
                    .keyboardShortcut(.defaultAction).disabled(model.rendering)
            }
        }.padding(18).frame(minWidth: 820, minHeight: 480)
        .onChange(of: model.layers) { _, _ in if model.previewing { model.showSource(at: model.start) } }
        .onChange(of: model.edits) { _, _ in if model.previewing { model.showSource(at: model.start) } }
    }
}
