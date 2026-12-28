import AppKit

/// Real app names and icons. The iPhone's own come first, then Apple's App Store.
@MainActor final class Catalog: ObservableObject {
    private struct Listing: Codable { let name: String, artwork: URL }
    private struct Lookup: Decodable {
        struct App: Decodable { let bundleId, trackName: String, artworkUrl100: String }
        let results: [App]
    }

    @Published private var images: [String: NSImage] = [:]
    @Published private var storeNames: [String: String] = [:]
    @Published private var phoneNames: [String: String] = [:]
    private var known: Set<String> = []
    private var guesses: [String: String] = [:]
    private var asked: Set<String> = []
    private var fromPhone: Set<String> = []
    private let folder = URL(fileURLWithPath: NSHomeDirectory())
        .appendingPathComponent("Library/Caches/com.bhaveyjain.iphoneoptimizer/icons")

    // These two are not in the App Store, but the Mac has the same icons.
    private let builtIn = ["com.apple.AppStore": "App Store", "com.apple.Preferences": "System Settings"]
        .mapValues { NSWorkspace.shared.icon(forFile: "/System/Applications/\($0).app") }

    func image(_ id: String?) -> NSImage? { id.flatMap { images[$0] ?? builtIn[$0] } }

    func name(_ icon: Icon) -> String {
        guard let id = icon.bundleId else { return icon.displayName }
        return phoneNames[id] ?? (known.contains(id) ? nil : storeNames[id]) ?? icon.displayName
    }

    /// Names the engine only derived from an identifier, such as "Gobike", give way to any real name.
    func trust(_ apps: [AppUsage]) {
        known = Set(apps.filter(\.known).map(\.id))
        guesses = Dictionary(apps.filter { !$0.known }.map { ($0.id, $0.name) }, uniquingKeysWith: { first, _ in first })
    }

    func usePhone(_ icons: [String: String], layout: LayoutPlan.Layout?) {
        for (id, encoded) in icons {
            guard let data = Data(base64Encoded: encoded), let image = NSImage(data: data) else { continue }
            images[id] = image
            fromPhone.insert(id)
            try? FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
            try? data.write(to: phoneIcon(id), options: .atomic)
        }
        for icon in layout?.placed ?? [] where icon.kind != "widget" {
            if let id = icon.bundleId, !icon.displayName.isEmpty, icon.displayName != id, icon.displayName != guesses[id] { phoneNames[id] = icon.displayName }
        }
    }

    private func phoneIcon(_ id: String) -> URL { folder.appendingPathComponent(id.replacingOccurrences(of: "/", with: "_") + ".png") }

    /// The iPhone's own icons from an earlier connection. Work apps, for example, are not in the App Store.
    func restore(_ ids: [String]) {
        for id in Set(ids).subtracting(fromPhone) {
            guard let image = NSImage(contentsOf: phoneIcon(id)) else { continue }
            images[id] = image
            fromPhone.insert(id)
        }
    }

    /// Sends app identifiers, never usage, to Apple's public lookup. Each app is asked about once, then cached.
    func load(_ ids: [String]) async {
        let wanted = Set(ids).subtracting(asked).filter { !$0.isEmpty }.sorted()
        asked.formUnion(wanted)
        let index = folder.appendingPathComponent("index.json")
        var listings = (try? JSONDecoder().decode([String: Listing].self, from: Data(contentsOf: index))) ?? [:]
        let missing = wanted.filter { listings[$0] == nil }
        for start in stride(from: 0, to: missing.count, by: 50) {
            let batch = missing[start..<min(start + 50, missing.count)]
            var url = URLComponents(string: "https://itunes.apple.com/lookup")!
            url.queryItems = [URLQueryItem(name: "bundleId", value: batch.joined(separator: ",")),
                              URLQueryItem(name: "entity", value: "software"),
                              URLQueryItem(name: "country", value: Self.country(Locale.current.region?.identifier))]
            guard let (data, _) = try? await URLSession.shared.data(from: url.url!),
                  let found = try? JSONDecoder().decode(Lookup.self, from: data) else {
                asked.subtract(batch)
                continue
            }
            for app in found.results {
                guard let art = URL(string: app.artworkUrl100.replacingOccurrences(of: "100x100bb", with: "200x200bb")) else { continue }
                listings[app.bundleId] = Listing(name: Self.label(app.trackName, id: app.bundleId), artwork: art)
            }
        }
        try? FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
        if !missing.isEmpty { try? JSONEncoder().encode(listings).write(to: index, options: .atomic) }
        for id in wanted { if let listing = listings[id] { storeNames[id] = listing.name } }
        await withTaskGroup(of: (String, Data?).self) { group in
            for id in wanted {
                guard let art = listings[id]?.artwork else { continue }
                let file = folder.appendingPathComponent(id.replacingOccurrences(of: "/", with: "_") + ".jpg")
                group.addTask {
                    if let saved = try? Data(contentsOf: file) { return (id, saved) }
                    guard let (data, _) = try? await URLSession.shared.data(from: art), NSImage(data: data) != nil else { return (id, nil) }
                    try? data.write(to: file, options: .atomic)
                    return (id, data)
                }
            }
            for await (id, data) in group {
                guard !fromPhone.contains(id), let image = data.flatMap(NSImage.init(data:)) else { continue }
                store(image, id)
            }
        }
    }

    private func store(_ image: NSImage, _ id: String) { images[id] = image }

    /// A Mac with no region set reports "001" (world), which Apple's lookup rejects.
    static func country(_ region: String?) -> String {
        guard let region, region.count == 2, region.allSatisfy({ $0.isASCII && $0.isLetter }) else { return "US" }
        return region
    }

    /// "Lyft Bike - Bay Area" is listed with a tagline that the Home Screen does not show.
    static func label(_ title: String, id: String) -> String {
        let end = [" - ", " \u{2013} ", " \u{2014} ", ": ", " | ", " ("].compactMap { title.range(of: $0)?.lowerBound }.min()
        let name = String(title[..<(end ?? title.endIndex)])
        // Apple lists "Apple Fitness" for an app labeled "Fitness".
        let builtIn = id.hasPrefix("com.apple.") && name.hasPrefix("Apple ") && name != "Apple Store"
        return builtIn ? String(name.dropFirst(6)) : name
    }
}

/// Time and clicks to each milestone, kept in a local file. No app names and nothing is sent.
@MainActor enum Journey {
    private static let opened = Date()
    private static let session = UUID().uuidString.prefix(8)
    private static var clicks = 0

    static func click() { clicks += 1 }

    static func reached(_ milestone: String) {
        let seconds = max(0, (-opened.timeIntervalSinceNow * 10).rounded() / 10)
        let line = "{\"date\":\"\(Date().ISO8601Format())\",\"session\":\"\(session)\",\"milestone\":\"\(milestone)\",\"seconds\":\(seconds),\"clicks\":\(clicks)}\n"
        let folder = URL(fileURLWithPath: NSHomeDirectory()).appendingPathComponent(".iphone-optimizer")
        let file = folder.appendingPathComponent("journey.jsonl")
        try? FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        if let handle = try? FileHandle(forWritingTo: file) {
            defer { try? handle.close() }
            _ = try? handle.seekToEnd()
            try? handle.write(contentsOf: Data(line.utf8))
        } else {
            try? Data(line.utf8).write(to: file)
        }
    }
}
