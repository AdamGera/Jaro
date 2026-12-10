import CoreML
import CryptoKit
import Foundation

// Standalone Core ML inference worker for CleanupTaggerV3.1 (Apache-2.0).
// Runs strictly on CPU (`.cpuOnly`) because weight-only INT8 ModernBERT/GeGLU
// requires CPU execution for exact parity and low (~15 ms) latency.
//
// Binary stdio protocol (little-endian):
//   Startup: writes UInt32(0) on ready (or exits non-zero with message on stderr).
//   Request: [count: UInt32][input_ids: count * Int32]
//   Reply:   [errLen: UInt32]
//            - errLen == 0: followed by 5 Float32 heads in order:
//              action_logits [count * 15], left_punct_proj [count * 64],
//              right_punct_proj [count * 64], case_logits [count * 4],
//              span_logits [count * 11].
//            - errLen > 0: followed by errLen UTF-8 error bytes.

private struct WorkerError: LocalizedError {
    let message: String
    init(_ message: String) { self.message = message }
    var errorDescription: String? { message }
}

private let packageName = "CleanupTaggerV3.mlpackage"
private let headSpecs: [(name: String, width: Int)] = [
    ("action_logits", 15),
    ("left_punct_proj", 64),
    ("right_punct_proj", 64),
    ("case_logits", 4),
    ("span_logits", 11),
]

private func hashPackage(at url: URL) throws -> String {
    var hasher = SHA256()
    func visit(_ dir: URL) throws {
        let items = try FileManager.default.contentsOfDirectory(
            at: dir,
            includingPropertiesForKeys: [.isDirectoryKey],
            options: []
        ).sorted { $0.lastPathComponent < $1.lastPathComponent }
        for item in items {
            hasher.update(data: Data(item.lastPathComponent.utf8))
            let values = try item.resourceValues(forKeys: [.isDirectoryKey])
            if values.isDirectory == true {
                try visit(item)
            } else {
                let handle = try FileHandle(forReadingFrom: item)
                defer { try? handle.close() }
                while true {
                    let chunk = try handle.read(upToCount: 65_536) ?? Data()
                    if chunk.isEmpty { break }
                    hasher.update(data: chunk)
                }
            }
        }
    }
    try visit(url)
    return hasher.finalize().map { String(format: "%02x", $0) }.joined()
}

private func writableCacheFolder(preferred folder: URL) -> URL {
    if FileManager.default.isWritableFile(atPath: folder.path) {
        return folder
    }
    if let caches = FileManager.default.urls(for: .cachesDirectory, in: .userDomainMask).first {
        let dir = caches.appendingPathComponent("Jaro/cleanup-v3", isDirectory: true)
        if (try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)) != nil {
            return dir
        }
    }
    let fallback = URL(fileURLWithPath: NSTemporaryDirectory(), isDirectory: true)
        .appendingPathComponent("jaro-cleanup-v3", isDirectory: true)
    try? FileManager.default.createDirectory(at: fallback, withIntermediateDirectories: true)
    return fallback
}

private func compiledModelURL(in folder: URL) throws -> URL {
    let packageURL = folder.appendingPathComponent(packageName, isDirectory: true)
    var isDir: ObjCBool = false
    guard FileManager.default.fileExists(atPath: packageURL.path, isDirectory: &isDir), isDir.boolValue else {
        throw WorkerError("Missing \(packageName) in \(folder.path)")
    }
    let digest = try hashPackage(at: packageURL)
    let compiledName = "JaroCleanupTaggerV3.\(digest.prefix(16)).mlmodelc"
    let cacheDir = writableCacheFolder(preferred: folder)
    let targetURL = cacheDir.appendingPathComponent(compiledName, isDirectory: true)
    if FileManager.default.fileExists(atPath: targetURL.path, isDirectory: &isDir), isDir.boolValue {
        return targetURL
    }

    let tempCompiled = try MLModel.compileModel(at: packageURL)
    let stagingURL = cacheDir.appendingPathComponent(".JaroCleanupTaggerV3.compiling.\(ProcessInfo.processInfo.processIdentifier)", isDirectory: true)
    try? FileManager.default.removeItem(at: stagingURL)
    do {
        try FileManager.default.moveItem(at: tempCompiled, to: stagingURL)
        do {
            try FileManager.default.moveItem(at: stagingURL, to: targetURL)
        } catch {
            try? FileManager.default.removeItem(at: stagingURL)
            if !(FileManager.default.fileExists(atPath: targetURL.path, isDirectory: &isDir) && isDir.boolValue) {
                throw error
            }
        }
    } catch {
        try? FileManager.default.removeItem(at: tempCompiled)
        try? FileManager.default.removeItem(at: stagingURL)
        throw error
    }

    if let siblings = try? FileManager.default.contentsOfDirectory(at: cacheDir, includingPropertiesForKeys: nil) {
        for entry in siblings {
            let name = entry.lastPathComponent
            if name != compiledName && name.hasPrefix("JaroCleanupTaggerV3.") && name.hasSuffix(".mlmodelc") {
                try? FileManager.default.removeItem(at: entry)
            }
        }
    }
    return targetURL
}

private func loadModel(in folder: URL) throws -> MLModel {
    let compiled = try compiledModelURL(in: folder)
    let config = MLModelConfiguration()
    // Weight-only INT8 ModernBERT/GeGLU gives 100% parity on CPU vs 44% on GPU/ANE.
    config.computeUnits = .cpuOnly
    do {
        return try MLModel(contentsOf: compiled, configuration: config)
    } catch {
        try? FileManager.default.removeItem(at: compiled)
        throw error
    }
}

private func readExact(_ count: Int, from fd: Int32) -> Data? {
    var buffer = Data(count: count)
    var offset = 0
    while offset < count {
        let n = buffer.withUnsafeMutableBytes { raw -> Int in
            guard let base = raw.baseAddress else { return -1 }
            return read(fd, base.advanced(by: offset), count - offset)
        }
        if n == 0 { return nil }
        if n < 0 {
            if errno == EINTR { continue }
            return nil
        }
        offset += n
    }
    return buffer
}

private func writeAll(_ data: Data, to fd: Int32) -> Bool {
    var offset = 0
    let count = data.count
    return data.withUnsafeBytes { raw -> Bool in
        guard let base = raw.baseAddress else { return true }
        while offset < count {
            let n = write(fd, base.advanced(by: offset), count - offset)
            if n < 0 {
                if errno == EINTR { continue }
                return false
            }
            if n == 0 { return false }
            offset += n
        }
        return true
    }
}

private func writeUInt32(_ value: UInt32, to fd: Int32) -> Bool {
    var le = value.littleEndian
    return withUnsafeBytes(of: &le) { bytes in
        writeAll(Data(bytes), to: fd)
    }
}

private func copyHead(
    _ output: MLFeatureProvider,
    name: String,
    length: Int,
    width: Int,
    into out: inout [Float]
) throws {
    guard let array = output.featureValue(for: name)?.multiArrayValue,
          array.shape.count == 3,
          array.shape[0].intValue == 1,
          array.shape[1].intValue == length,
          array.shape[2].intValue == width else {
        throw WorkerError("Unexpected shape for head \(name)")
    }
    let rowStride = array.strides[1].intValue
    let colStride = array.strides[2].intValue
    if array.dataType == .float32 {
        try array.withUnsafeBufferPointer(ofType: Float.self) { buf in
            for r in 0..<length {
                let rowBase = r * rowStride
                for c in 0..<width {
                    let v = buf[rowBase + c * colStride]
                    guard v.isFinite else {
                        throw WorkerError("Non-finite logit in head \(name)")
                    }
                    out.append(v)
                }
            }
        }
    } else {
        for r in 0..<length {
            for c in 0..<width {
                let v = array[[0, NSNumber(value: r), NSNumber(value: c)]].floatValue
                guard v.isFinite else {
                    throw WorkerError("Non-finite logit in head \(name)")
                }
                out.append(v)
            }
        }
    }
}

private func predict(_ model: MLModel, ids: [Int32]) throws -> Data {
    let count = ids.count
    let idArray = try MLMultiArray(shape: [1, NSNumber(value: count)], dataType: .int32)
    let maskArray = try MLMultiArray(shape: [1, NSNumber(value: count)], dataType: .int32)
    idArray.withUnsafeMutableBufferPointer(ofType: Int32.self) { buf, strides in
        let s = strides[1]
        for i in 0..<count { buf[i * s] = ids[i] }
    }
    maskArray.withUnsafeMutableBufferPointer(ofType: Int32.self) { buf, strides in
        let s = strides[1]
        for i in 0..<count { buf[i * s] = 1 }
    }
    let input = try MLDictionaryFeatureProvider(dictionary: [
        "input_ids": MLFeatureValue(multiArray: idArray),
        "attention_mask": MLFeatureValue(multiArray: maskArray),
    ])
    let output = try model.prediction(from: input)
    let totalFloats = count * headSpecs.reduce(0) { $0 + $1.width }
    var floats: [Float] = []
    floats.reserveCapacity(totalFloats)
    for spec in headSpecs {
        try copyHead(output, name: spec.name, length: count, width: spec.width, into: &floats)
    }
    return floats.withUnsafeBytes { Data($0) }
}

private func failStderr(_ message: String) -> Never {
    if let data = "\(message)\n".data(using: .utf8) {
        _ = writeAll(data, to: STDERR_FILENO)
    }
    exit(1)
}

guard CommandLine.arguments.count == 2 else {
    failStderr("Usage: jard-cleanup-tagger <model_dir>")
}

let folder = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
let model: MLModel
do {
    model = try loadModel(in: folder)
} catch {
    failStderr("Failed to load cleanup model: \(error.localizedDescription)")
}

guard writeUInt32(0, to: STDOUT_FILENO) else { exit(1) }

while let header = readExact(4, from: STDIN_FILENO) {
    let count = Int(header.withUnsafeBytes { $0.load(as: UInt32.self).littleEndian })
    if count <= 0 || count > 512 {
        let msg = Data("Invalid token count \(count)".utf8)
        guard writeUInt32(UInt32(msg.count), to: STDOUT_FILENO), writeAll(msg, to: STDOUT_FILENO) else { break }
        continue
    }
    guard let idBytes = readExact(count * 4, from: STDIN_FILENO) else { break }
    let ids: [Int32] = idBytes.withUnsafeBytes { raw in
        let ptr = raw.bindMemory(to: Int32.self)
        return (0..<count).map { Int32(littleEndian: ptr[$0]) }
    }
    do {
        let payload = try predict(model, ids: ids)
        guard writeUInt32(0, to: STDOUT_FILENO), writeAll(payload, to: STDOUT_FILENO) else { break }
    } catch {
        let msg = Data(error.localizedDescription.utf8)
        guard writeUInt32(UInt32(msg.count), to: STDOUT_FILENO), writeAll(msg, to: STDOUT_FILENO) else { break }
    }
}
