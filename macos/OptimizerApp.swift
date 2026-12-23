import AppKit
import SwiftUI

@main
struct OptimizerApp: App {
    var body: some Scene {
        Window("iPhone Optimizer", id: "layout") {
            Workspace().preferredColorScheme(.light)
        }
        .windowStyle(.hiddenTitleBar)
        .windowResizability(.contentMinSize)
        .defaultSize(width: 920, height: 690)
    }
}

private enum Screen { case welcome, setup, layout, preferences, review, backups, finished }
private enum Placement: String, CaseIterable {
    case automatic = "Automatic"
    case allow = "Allow on Home"
    case noDock = "Outside Dock"
    case library = "App Library"
}

private struct Workspace: View {
    @State private var screen: Screen = .welcome
    @State private var report: Reply?
    @State private var plan: LayoutPlan?
    @State private var review: Reply?
    @State private var backups: [Backup] = []
    @State private var notice: String?
    @State private var busy: String?
    @State private var confirmation: Request?
    @State private var showCurrent = false
    // Setup asks people to quit and reopen the app, so their choices and place must survive that.
    @AppStorage("days") private var days = 30
    @AppStorage("stacks") private var stacks = 2
    @AppStorage("placement") private var savedPlacement = ""
    @AppStorage("settingUp") private var settingUp = false
    @State private var query = ""
    @State private var result = ""

    private var isSample: Bool { plan?.sample ?? true }
    private var previous: Screen { isSample ? .welcome : .layout }
    private var rendering: Bool { CommandLine.arguments.contains("--render-demo") }

    private var placement: [String: Placement] {
        get {
            let saved = (try? JSONDecoder().decode([String: String].self, from: Data(savedPlacement.utf8))) ?? [:]
            return saved.compactMapValues(Placement.init(rawValue:))
        }
        nonmutating set {
            let kept = newValue.filter { $0.value != .automatic }.mapValues(\.rawValue)
            savedPlacement = (try? JSONEncoder().encode(kept)).flatMap { String(data: $0, encoding: .utf8) } ?? ""
        }
    }

    private func apps(_ choice: Placement) -> [String] {
        placement.filter { $0.value == choice }.map(\.key).sorted()
    }

    private func show(_ next: Screen) {
        notice = nil
        screen = next
        if next == .setup { settingUp = true }
    }

    private func run(_ request: Request, status: String) {
        guard busy == nil else { return }
        busy = status
        notice = nil
        Task { @MainActor in
            defer { busy = nil }
            do {
                let reply = try await Engine.send(request)
                switch request.action {
                case "demo", "analyze":
                    let layout = try reply.layout()
                    report = reply
                    plan = layout
                    review = nil
                    if !layout.sample { settingUp = false }
                    show(!layout.sample ? .layout : settingUp && !rendering ? .setup : .welcome)
                    if request.action == "demo" && rendering {
                        DispatchQueue.main.asyncAfter(deadline: .now() + 0.6) {
                            guard let view = NSApp.windows.first(where: { $0.isVisible && $0.canBecomeMain })?.contentView,
                                  let image = view.bitmapImageRepForCachingDisplay(in: view.bounds) else { exit(1) }
                            view.cacheDisplay(in: view.bounds, to: image)
                            guard let png = image.representation(using: .png, properties: [:]) else { exit(1) }
                            FileHandle.standardOutput.write(png)
                            exit(0)
                        }
                    }
                case "review":
                    review = reply
                    showCurrent = false
                    show(.review)
                case "backups":
                    backups = reply.backups ?? []
                    show(.backups)
                case "apply", "restore":
                    result = ([reply.message ?? ""] + (reply.followups ?? [])).joined(separator: "\n\n")
                    review = nil
                    show(.finished)
                default: break
                }
            } catch {
                if rendering { exit(1) }
                if request.action == "apply" { screen = .layout }
                notice = error.localizedDescription
            }
        }
    }

    private func analyze() {
        run(Request(action: "analyze", days: days, stacks: stacks,
                    exclude: apps(.noDock), hidden: apps(.library), allow: apps(.allow)),
            status: "Reading synced app launches on this Mac...")
    }

    private func loadBackups() {
        run(Request(action: "backups"), status: "Reading local backups...")
    }

    var body: some View {
        VStack(spacing: 0) {
            HStack(spacing: 10) {
                Image.bundled("Brand").resizable().frame(width: 29, height: 29)
                Text("iPhone Optimizer").font(.system(size: 16, weight: .bold, design: .rounded))
                Spacer()
                if screen == .backups {
                    Button("Back to layout") { show(previous) }
                } else {
                    Button(action: loadBackups) { Label("Backups", systemImage: "clock.arrow.circlepath") }
                }
            }
            .padding(.leading, 80).padding(.trailing, 24).frame(height: 62)
            Divider()
            HStack(spacing: 0) {
                ZStack {
                    LinearGradient(colors: [Color(hex: 0xd4f3ec), Color(hex: 0xf5f4df)],
                                   startPoint: .topLeading, endPoint: .bottomTrailing)
                    ForEach([345, 430, 515], id: \.self) { size in
                        Circle().stroke(.white.opacity(0.68), lineWidth: 1.5)
                            .frame(width: CGFloat(size), height: CGFloat(size))
                    }
                    if let plan {
                        VStack(spacing: 21) {
                            let current = screen == .review ? review?.currentLayout() : nil
                            let proposed = screen == .review ? (try? review?.layout())?.targetLayout : nil
                            if showCurrent, let current {
                                PhonePreview(layout: current)
                            } else {
                                PhonePreview(layout: proposed ?? plan.targetLayout, sample: isSample)
                            }
                            if current != nil {
                                Picker("Preview", selection: $showCurrent) {
                                    Text("Page 1 now").tag(true)
                                    Text("After").tag(false)
                                }.pickerStyle(.segmented).labelsHidden().frame(width: 200)
                            } else {
                                Label(isSample ? "Sample layout" : "Proposed Home Screen",
                                      systemImage: isSample ? "sparkles" : "iphone")
                                    .font(.system(size: 12, weight: .semibold)).foregroundColor(.ocean)
                            }
                        }
                    } else { ProgressView() }
                }.frame(width: 380).clipped()
                GeometryReader { region in
                    ScrollView {
                        VStack(alignment: .leading, spacing: 19) {
                            if let notice {
                                Label(notice, systemImage: "exclamationmark.triangle.fill")
                                    .foregroundColor(Color(hex: 0x943e19)).fixedSize(horizontal: false, vertical: true)
                                    .textSelection(.enabled)
                            }
                            content
                        }
                        .frame(maxWidth: 530, alignment: .leading)
                        .padding(.horizontal, 40).padding(.vertical, 26)
                        .frame(maxWidth: .infinity, minHeight: region.size.height)
                    }.id("\(screen)-\(notice ?? "")")
                }
            }
        }
        .disabled(busy != nil)
        .allowsHitTesting(!rendering)
        .ignoresSafeArea(.container, edges: .top)
        .background(.white)
        .foregroundColor(.ink)
        .tint(.ocean)
        .frame(minWidth: 858, minHeight: 680)
        .overlay {
            if let busy {
                ZStack {
                    Color.white.opacity(0.76)
                    VStack(spacing: 12) { ProgressView(); Text(busy).font(.headline) }
                        .padding(24).background(.regularMaterial, in: RoundedRectangle(cornerRadius: 16))
                }
            }
        }
        .onAppear {
            if plan == nil { run(Request(action: "demo"), status: "Loading sample...") }
        }
        .alert(confirmation?.action == "apply" ? "Replace this Home Screen?" : "Restore this backup?",
               isPresented: Binding(get: { confirmation != nil }, set: { if !$0 { confirmation = nil } }),
               presenting: confirmation) { request in
            Button("Cancel", role: .cancel) {}
            Button(request.action == "apply" ? "Apply layout" : "Restore layout", role: .destructive) {
                run(request, status: "Keep your iPhone connected. Checking the layout...")
            }
        } message: { request in
            Text(request.action == "apply"
                 ? "This replaces the Dock and Home Screen pages on \(review?.name ?? "your iPhone"). A backup will be saved on this Mac first."
                 : "Backup \(request.backup ?? "") will replace the current layout on its original iPhone. The current layout is saved in Backups first.")
        }
    }

    @ViewBuilder private var content: some View {
        switch screen {
        case .welcome:
            heading("HOME SCREEN PLANNER", "Your favorite apps,\ncloser at hand.")
            detail("See which apps you keep searching for. Give them a place on your first page or in the Dock.")
            row("chart.bar.fill", "Based on your routine", "Uses app launches synced through Screen Time.")
            row("iphone", "Preview before you apply", "Nothing moves until you review and confirm.")
            row("lock.fill", "Private by design", "Analysis runs on this Mac. No account or uploads.")
            primary("Plan my Home Screen", "arrow.right") { show(.setup) }
            Button("Explore the sample layout") { show(.layout) }.buttonStyle(.link).disabled(plan == nil)
        case .setup:
            heading("GET STARTED", "Connect Screen Time")
            detail("No cable is needed to plan. Use the same Apple Account on your Mac and iPhone.")
            row("1.circle.fill", "Share Across Devices", "Turn this on under Screen Time in Settings on your iPhone and System Settings on your Mac.")
            row("2.circle.fill", "Allow Full Disk Access", "macOS protects synced app history. Add iPhone Optimizer to Full Disk Access, then quit and reopen this app.")
            Button("Open Full Disk Access...") {
                if let pane = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles") {
                    NSWorkspace.shared.open(pane)
                }
            }
            row("3.circle.fill", "Analyze app launches", "Reads app identifiers, times and launch methods, not the content of your apps.")
            options
            primary("Analyze my apps", "chart.bar.fill", action: analyze)
            back
        case .layout:
            if let plan {
                heading(isSample ? "FICTIONAL DATA  /  7 DAYS" : "YOUR PROPOSED LAYOUT", "Your first page")
                HStack(spacing: 28) {
                    number(plan.estimatedMonthlyTripsSaved.formatted(), "Fewer searches / month")
                    number("\(Int(plan.estimatedFrictionReductionPct.rounded()))%", "Less launch effort")
                }
                detail("Estimates assume promoted apps open in one tap. Includes App Library trips and Spotlight searches.")
                if let opens = report?.opens, let days = report?.days, let last = report?.lastSync {
                    Text("\(opens.formatted()) launches over \(days, specifier: "%.1f") days  /  Latest: \(last)")
                        .font(.caption).foregroundColor(.secondary)
                }
                VStack(alignment: .leading, spacing: 8) {
                    Text("Why these Dock apps?").font(.headline)
                    ForEach(plan.dockRationale, id: \.self) { Text($0).font(.callout) }
                    ForEach(plan.targetLayout.pages.first?.filter { $0.pages != nil } ?? [], id: \.displayName) { folder in
                        Text("\(folder.displayName): \(folder.pages?.flatMap { $0 }.map(\.displayName).joined(separator: ", ") ?? "")")
                            .font(.callout)
                    }
                }
                if !plan.targetLayout.smartStacksToCreate.isEmpty {
                    detail("Widget suggestions reserve space. Add the widgets and stack them by hand after applying.")
                }
                if isSample {
                    primary("Make my own layout", "arrow.right") { show(.setup) }
                    back
                } else {
                    Button("Customize apps and widgets...") { query = ""; show(.preferences) }
                    detail("To apply, connect one trusted iPhone by USB or Finder Wi-Fi sync. You can also follow this preview manually.")
                    primary("Review on my iPhone", "iphone") {
                        run(Request(action: "review", plan: report?.plan), status: "Checking the connected iPhone...")
                    }
                    Button("Refresh Screen Time") { show(.setup) }.buttonStyle(.link)
                }
            }
        case .preferences:
            heading("PREFERENCES", "Tune your layout")
            options
            detail("Automatic follows usage, but keeps social apps such as Instagram in App Library. Choose Allow on Home to include one. Outside Dock keeps an app eligible for Page 1. Your choices are saved on this Mac.")
            TextField("Filter by app name", text: $query).textFieldStyle(.roundedBorder)
            List((report?.apps ?? []).filter { query.isEmpty || $0.name.localizedCaseInsensitiveContains(query) }) { app in
                HStack {
                    AppTile(name: app.name, size: 26)
                    VStack(alignment: .leading) {
                        Text(app.name).lineLimit(1)
                        Text("\(app.opens) opens").font(.caption).foregroundColor(.secondary)
                    }.help(app.id)
                    Spacer()
                    Picker("Placement", selection: Binding(get: { placement[app.id] ?? .automatic },
                                                          set: { placement[app.id] = $0 })) {
                        ForEach(Placement.allCases, id: \.self) { Text($0.rawValue).tag($0) }
                    }.labelsHidden().frame(width: 130)
                }
            }.frame(height: 230)
            primary("Update preview", "arrow.clockwise", action: analyze)
            back
        case .review:
            heading("REVIEW CHANGES", review?.name ?? "iPhone")
            detail("\(review?.connection ?? "")  /  Device ending in \(String(review?.device?.suffix(6) ?? ""))")
            VStack(alignment: .leading, spacing: 6) {
                Text("What changes").font(.headline)
                ForEach(review?.changes ?? [], id: \.self) { Text($0).font(.callout).fixedSize(horizontal: false, vertical: true) }
            }
            ForEach(review?.steps ?? [], id: \.self) { step in row("checkmark.circle", step, "") }
            detail("Experimental: all current pages and the Dock are replaced. Other apps stay installed in App Library. Keep an independent backup and check your iPhone afterwards.")
            ForEach(review?.followups ?? [], id: \.self) { detail($0) }
            primary("Back up and apply...", "iphone") {
                confirmation = Request(action: "apply", plan: review?.plan, device: review?.device, confirmed: true)
            }
            back
        case .backups:
            heading("RECOVERY", "Your backups")
            if backups.isEmpty {
                row("clock.arrow.circlepath", "No backups yet", "A backup is saved on this Mac before each layout change. Previews do not make backups.")
            } else {
                detail("Connect the original iPhone. Restoring replaces its current layout.")
                ForEach(backups) { backup in
                    HStack {
                        VStack(alignment: .leading, spacing: 4) {
                            Text(backup.title).font(.headline)
                            Text(backup.available ? "iPhone ending in \(backup.suffix)" + (backup.beforeRestore == true ? ", saved before a restore" : "") : "Manual recovery only (\(backup.mode))")
                                .font(.caption).foregroundColor(.secondary)
                        }
                        Spacer()
                        if backup.available {
                            Button("Restore...") {
                                confirmation = Request(action: "restore", backup: backup.id, confirmed: true)
                            }
                        }
                    }
                    Divider()
                }
            }
            back
        case .finished:
            heading("VERIFIED ON DEVICE", "All set")
            detail(result)
            primary("View backups", "clock.arrow.circlepath", action: loadBackups)
            back
        }
    }

    private var options: some View {
        VStack(spacing: 12) {
            Picker("Lookback", selection: $days) {
                ForEach([7, 14, 30], id: \.self) { Text("\($0) days").tag($0) }
            }.pickerStyle(.segmented)
            Picker("Widget stacks", selection: $stacks) {
                Text("None").tag(0)
                Text("Up to 1").tag(1)
                Text("Up to 2").tag(2)
            }.pickerStyle(.segmented)
        }
    }

    private var back: some View {
        Button("Back") { show(previous) }.buttonStyle(.link)
    }

    private func heading(_ label: String, _ title: String) -> some View {
        VStack(alignment: .leading, spacing: 10) {
            Text(label).font(.system(size: 11, weight: .bold)).tracking(1.5).foregroundColor(.ocean)
            Text(title).font(.system(size: 34, weight: .bold, design: .rounded))
                .fixedSize(horizontal: false, vertical: true)
        }
    }

    private func detail(_ text: String) -> some View {
        Text(text).font(.system(size: 14)).lineSpacing(3).foregroundColor(Color(hex: 0x475e64))
            .fixedSize(horizontal: false, vertical: true)
    }

    private func row(_ symbol: String, _ title: String, _ subtitle: String) -> some View {
        HStack(alignment: .top, spacing: 13) {
            Image(systemName: symbol).font(.system(size: 17, weight: .semibold)).foregroundColor(.ocean)
                .frame(width: 36, height: 36).background(Color(hex: 0xe1f4ee), in: RoundedRectangle(cornerRadius: 11))
            VStack(alignment: .leading, spacing: 3) {
                Text(title).font(.headline).fixedSize(horizontal: false, vertical: true)
                if !subtitle.isEmpty { detail(subtitle) }
            }
        }
    }

    private func number(_ text: String, _ label: String) -> some View {
        VStack(alignment: .leading) {
            Text(text).font(.system(size: 27, weight: .bold, design: .rounded)).foregroundColor(.ocean)
            Text(label).font(.caption)
        }
    }

    private func primary(_ title: String, _ symbol: String, action: @escaping () -> Void) -> some View {
        Button(action: action) {
            HStack {
                Text(title)
                Spacer()
                Image(systemName: symbol)
            }
            .font(.system(size: 15, weight: .semibold)).foregroundColor(.white)
            .padding(.horizontal, 17).frame(height: 46)
            .background(Color.ocean, in: RoundedRectangle(cornerRadius: 12))
        }.buttonStyle(.plain)
    }
}
