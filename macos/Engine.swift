import Foundation

struct Icon: Decodable, Identifiable {
    var id: String { bundleId ?? "\(kind ?? "")-\(displayName)" }
    let displayName: String
    let bundleId: String?
    let pages: [[Icon]]?
    let kind, size: String?
    var appId: String?  // The app that owns a widget. A stack from several apps has none.
    var uniqueIdentifier: String?  // Which widget it is.
    var cells: Int { size == "large" ? 16 : size == "medium" ? 8 : 4 }
}

extension [Icon] {
    /// iOS allows several copies of an app, so each one needs its own key in a ForEach.
    var keyed: [(key: String, icon: Icon)] {
        var copies: [String: Int] = [:]
        return map { icon in
            copies[icon.id, default: 0] += 1
            return ("\(icon.id)-\(copies[icon.id] ?? 0)", icon)
        }
    }
}

struct LayoutPlan: Decodable {
    struct Layout: Decodable {
        struct Widget: Decodable { let widgets: [String] }
        let pages: [[Icon]]
        let dock: [Icon]
        let smartStacksToCreate: [Widget]
        let appLibrary: [Icon]
        var placed: [Icon] { (dock + pages.flatMap { $0 }).flatMap { $0.pages?.flatMap { $0 } ?? [$0] } }
        var widgets: [Icon] { pages.flatMap { $0 }.filter { $0.kind == "widget" && $0.uniqueIdentifier != nil } }
        var firstPage: [Icon] { (dock + (pages.first ?? [])).flatMap { $0.pages?.flatMap { $0 } ?? [$0] } }
        var iconIds: [String] { placed.compactMap { $0.kind == "widget" ? $0.appId : $0.bundleId } }
    }
    let deviceId: String
    let targetLayout: Layout
    let dockRationale: [String]
    let keptHiddenApps: [String]
    let keepPages: Bool
    let pageRationale: String
    var sample: Bool { deviceId == "sample-data" }
}

struct AppUsage: Decodable, Identifiable {
    let id, name: String
    let opens, searches: Int
    let known: Bool
}

struct Backup: Decodable, Identifiable {
    let id, date, mode, suffix: String
    let available: Bool
    let beforeRestore: Bool?
    var title: String {
        let format = ISO8601DateFormatter()
        format.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return format.date(from: date)?.formatted(date: .abbreviated, time: .shortened) ?? date
    }
}

struct Request: Encodable {
    let action: String
    var days = 30
    var stacks = 0
    var hidden: [String] = []
    var dock: [String] = []
    var page: [String] = []
    var widgets: [String: Bool] = [:]
    var keepPages = false
    var plan: String?
    var device: String?
    var backup: String?
    var confirmed = false
    var wifi = false
}

struct Reply: Decodable {
    var plan: String?
    let fitted, phoneRead: String?  // The plan on the iPhone as it was last read.
    let name, connection, device, message, error, lastSync, current, access, backup, code: String?
    let followups, steps: [String]?
    var changes: [String]?
    var oneTap, leaving: Int?
    let oneTapNow: Int?
    let apps: [AppUsage]?
    let icons: [String: String]?
    let backups: [Backup]?
    let opens: Int?
    let days: Double?

    private func decode<T: Decodable>(_ json: String?) throws -> T {
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        return try decoder.decode(T.self, from: Data((json ?? "").utf8))
    }

    func layout() throws -> LayoutPlan { try decode(fitted ?? plan) }
    func currentLayout() -> LayoutPlan.Layout? { try? decode(current) }
}

struct EngineError: LocalizedError {
    let errorDescription: String?
    init(_ text: String) { errorDescription = text }
}

enum Engine {
    // Pipes keep app history and the exact reviewed plan out of argv, logs and temporary files.
    // The helper prints one reply per line. All but the last are progress updates.
    static func send(_ request: Request, progress: @escaping @MainActor (Reply) -> Void = { _ in }) async throws -> Reply {
        let process = Process()
        let work = Task.detached(priority: .userInitiated) { try await run(request, in: process, progress: progress) }
        return try await withTaskCancellationHandler {
            try await work.value
        } onCancel: {
            work.cancel()
            if process.isRunning { process.terminate() }
        }
    }

    private static func run(_ request: Request, in process: Process, progress: @escaping @MainActor (Reply) -> Void) async throws -> Reply {
        let payload = try JSONEncoder().encode(request)
        let input = Pipe(), output = Pipe()
        process.executableURL = Bundle.main.bundleURL.appendingPathComponent(
            "Contents/Helpers/OptimizerEngine.app/Contents/MacOS/OptimizerEngine"
        )
        process.standardInput = input
        process.standardOutput = output
        process.standardError = FileHandle.nullDevice
        // waitUntilExit can miss the exit after an await, because it watches the run loop of whichever thread it is on.
        let (exited, exit) = AsyncStream<Void>.makeStream()
        process.terminationHandler = { _ in exit.finish() }
        try process.run()
        defer { if process.isRunning { process.terminate() } }
        try Task.checkCancellation()
        try input.fileHandleForWriting.write(contentsOf: payload)
        try input.fileHandleForWriting.close()
        // FileHandle.bytes reads one file at a time in the whole app, so a quiet pairing helper would block every other reply.
        let chunks = AsyncStream<Data> { stream in
            output.fileHandleForReading.readabilityHandler = { handle in
                let data = handle.availableData
                if data.isEmpty { handle.readabilityHandler = nil; stream.finish() } else { stream.yield(data) }
            }
        }
        var last: Reply?
        var buffer = Data()
        let newline = UInt8(ascii: "\n")
        for await chunk in chunks {
            buffer.append(chunk)
            while chunk.contains(newline), let end = buffer.firstIndex(of: newline) {
                last = try? JSONDecoder().decode(Reply.self, from: buffer[..<end])
                buffer = Data(buffer[(end + 1)...])
                if let last { await progress(last) }
            }
        }
        for await _ in exited {}
        try Task.checkCancellation()
        guard process.terminationStatus == 0, let reply = last else {
            throw EngineError("The local optimizer did not finish. Reopen the app and check Backups before retrying a change.")
        }
        if let message = reply.error { throw EngineError(message) }
        return reply
    }
}
