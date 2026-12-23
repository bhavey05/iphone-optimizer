import Foundation

struct Icon: Decodable {
    let displayName: String
    let bundleId: String?
    let pages: [[Icon]]?
    let kind, size: String?
}

struct LayoutPlan: Decodable {
    struct Layout: Decodable {
        struct Widget: Decodable { let widgets: [String] }
        let pages: [[Icon]]
        let dock: [Icon]
        let smartStacksToCreate: [Widget]
        let appLibrary: [Icon]
    }
    let deviceId: String
    let targetLayout: Layout
    let estimatedMonthlyTripsSaved: Int
    let estimatedFrictionReductionPct: Double
    let dockRationale: [String]
    let keptHiddenApps: [String]
    var sample: Bool { deviceId == "sample-data" }
}

struct AppUsage: Decodable, Identifiable {
    let id, name: String
    let opens: Int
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
    var stacks = 2
    var exclude: [String] = []
    var hidden: [String] = []
    var allow: [String] = []
    var plan: String?
    var device: String?
    var backup: String?
    var confirmed = false
}

struct Reply: Decodable {
    let plan, name, connection, device, message, error, lastSync, current: String?
    let followups, steps, changes: [String]?
    let apps: [AppUsage]?
    let backups: [Backup]?
    let opens: Int?
    let days: Double?

    private func decode<T: Decodable>(_ json: String?) throws -> T {
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        return try decoder.decode(T.self, from: Data((json ?? "").utf8))
    }

    func layout() throws -> LayoutPlan { try decode(plan) }
    func currentLayout() -> LayoutPlan.Layout? { try? decode(current) }
}

struct EngineError: LocalizedError {
    let errorDescription: String?
    init(_ text: String) { errorDescription = text }
}

enum Engine {
    // Pipes keep app history and the exact reviewed plan out of argv, logs and temporary files.
    static func send(_ request: Request) async throws -> Reply {
        try await Task.detached(priority: .userInitiated) {
            let payload = try JSONEncoder().encode(request)
            let process = Process()
            let input = Pipe(), output = Pipe()
            process.executableURL = Bundle.main.bundleURL.appendingPathComponent(
                "Contents/Helpers/OptimizerEngine.app/Contents/MacOS/OptimizerEngine"
            )
            process.standardInput = input
            process.standardOutput = output
            process.standardError = FileHandle.nullDevice
            try process.run()
            defer { if process.isRunning { process.terminate() } }
            try input.fileHandleForWriting.write(contentsOf: payload)
            try input.fileHandleForWriting.close()
            let data = output.fileHandleForReading.readDataToEndOfFile()
            process.waitUntilExit()
            guard process.terminationStatus == 0,
                  let reply = try? JSONDecoder().decode(Reply.self, from: data) else {
                throw EngineError("The local optimizer did not finish. Reopen the app and check Backups before retrying a change.")
            }
            if let message = reply.error { throw EngineError(message) }
            return reply
        }.value
    }
}
