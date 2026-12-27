import SwiftUI

@main
struct OptimizerApp: App {
    @StateObject private var catalog = Catalog()

    var body: some Scene {
        Window("iPhone Optimizer", id: "layout") {
            Workspace().environmentObject(catalog).preferredColorScheme(.light)
        }
        .windowStyle(.hiddenTitleBar)
        .windowResizability(.contentMinSize)
        .defaultSize(width: 920, height: 690)
    }
}

private enum Screen: String { case start, access, plan, connect, review, backups, done }
private enum Place: String, Codable { case dock, page, library }
private struct Choice: Codable { let id: String, place: Place }

private struct Workspace: View {
    @EnvironmentObject private var catalog: Catalog
    @State private var screen: Screen = .start
    @State private var report: Reply?
    @State private var plan: LayoutPlan?
    @State private var review: Reply?
    @State private var backups: [Backup] = []
    @State private var notice: String?
    @State private var busy: String?
    @State private var updating = false
    @State private var restoring: Backup?
    @State private var showCurrent = false
    @State private var page = 0
    @FocusState private var switching: Bool
    @State private var access: String?
    @State private var waitingFor = ""
    @State private var result = ""
    @State private var undo: String?
    @State private var finished: LayoutPlan.Layout?
    @State private var widgetChoices: [String: Bool] = [:]  // Only for the next change. After it, the iPhone has them in place.
    @State private var wifi = false
    @State private var wireless = false
    @State private var triedWireless = false
    @State private var pairing: Task<Void, Never>?
    @State private var paired = false
    @State private var code = ""
    @State private var pairingNote = ""
    // macOS may reopen the app when access is granted, so choices and place must survive that.
    @AppStorage("started") private var started = false
    @AppStorage("storeIcons") private var storeIcons = true
    @AppStorage("choices") private var savedChoices = ""
    @AppStorage("keepPages") private var keepPages = false

    private var isSample: Bool { plan?.sample ?? true }

    private var choices: [Choice] {
        get { (try? JSONDecoder().decode([Choice].self, from: Data(savedChoices.utf8))) ?? [] }
        nonmutating set { savedChoices = (try? JSONEncoder().encode(newValue)).flatMap { String(data: $0, encoding: .utf8) } ?? "" }
    }

    private func show(_ next: Screen) {
        notice = nil
        if screen != next { Journey.reached(next.rawValue); page = 0 }
        if next != .connect { setWireless(false); paired = false }
        screen = next
    }

    private func click(_ action: @escaping () -> Void) -> () -> Void {
        { Journey.click(); action() }
    }

    // MARK: Engine

    private func analysis() -> Request {
        func apps(_ place: Place) -> [String] { choices.filter { $0.place == place }.map(\.id) }
        return Request(action: "analyze", hidden: apps(.library), dock: Array(apps(.dock).suffix(4)), page: apps(.page), widgets: widgetChoices, keepPages: keepPages)
    }

    /// Returns false while macOS or Screen Time still has to be set up.
    @MainActor private func analyze() async throws -> Bool {
        let reply = try await Engine.send(analysis())
        access = reply.access
        guard reply.access == "ready" else { return false }
        let layout = try reply.layout()
        report = reply
        plan = layout
        if screen == .review, let fitted = reply.fitted {
            // The iPhone was read for this review, and applying stops if it has changed since.
            review?.plan = fitted
            review?.changes = reply.changes
            review?.oneTap = reply.oneTap
            review?.leaving = reply.leaving
        } else {
            review = nil
        }
        catalog.trust(reply.apps ?? [])
        if reply.fitted != nil { catalog.usePhone([:], layout: layout.targetLayout) }
        catalog.restore(layout.targetLayout.iconIds)
        if storeIcons {
            let ids = layout.targetLayout.iconIds + suggestions.map(\.id)
            Task { await catalog.load(ids) }
        }
        return true
    }

    private func start() {
        started = true
        busy = "Reading your app history..."
        Task { @MainActor in
            defer { busy = nil }
            do {
                if try await analyze() { return show(.plan) }
                await loadSample()
                show(.access)
            } catch {
                await loadSample()
                show(.start)
                notice = error.localizedDescription
            }
        }
    }

    @MainActor private func loadSample() async {
        guard plan == nil else { return }
        do { plan = try await Engine.send(Request(action: "demo", stacks: 2)).layout() } catch { notice = error.localizedDescription }
    }

    /// Setup and connection pages watch for the change they asked for, then continue without another click.
    @MainActor private func watch() async {
        while (screen == .access || screen == .connect) && !Task.isCancelled {
            if screen == .access {
                let ready = (try? await analyze()) ?? false
                if Task.isCancelled { return }
                if ready {
                    NSApp.activate(ignoringOtherApps: true)
                    return show(.plan)
                }
            } else {
                do {
                    let reply = try await Engine.send(Request(action: "review", plan: report?.plan))
                    if Task.isCancelled { return }
                    let current = reply.currentLayout(), target = try reply.layout().targetLayout
                    catalog.usePhone(reply.icons ?? [:], layout: current)
                    catalog.usePhone([:], layout: target)
                    if storeIcons { Task { await catalog.load((current?.iconIds ?? []) + target.iconIds) } }
                    review = reply
                    showCurrent = false
                    return show(.review)
                } catch {
                    if Task.isCancelled { return }
                    waitingFor = error.localizedDescription
                    if wireless { pair() }
                }
            }
            try? await Task.sleep(nanoseconds: 1_500_000_000)
        }
    }

    /// Pairing runs only while the Wi-Fi section is open. It makes this Mac visible to iPhones on the network.
    private func setWireless(_ open: Bool) {
        wireless = open
        pairing?.cancel()
        pairing = nil
        code = ""
        pairingNote = ""
        guard open else { return }
        if !triedWireless { Journey.reached("wireless") }
        triedWireless = true
        pair()
    }

    /// A phone that is already paired never needs this.
    private func pair() {
        guard pairing == nil, !paired else { return }
        pairing = Task { @MainActor in
            do {
                _ = try await Engine.send(Request(action: "pair")) { update in
                    guard !Task.isCancelled else { return }
                    code = update.code ?? ""
                    pairingNote = update.message ?? ""
                    if update.device != nil {
                        paired = true
                        waitingFor = ""
                        Journey.reached("paired")
                    }
                }
            } catch {
                guard !Task.isCancelled else { return }
                pairingNote = error.localizedDescription
                pairing = nil  // watch() starts a new wait.
            }
        }
    }

    private func move(_ id: String, to place: Place?) {
        Journey.click()
        choices = choices.filter { $0.id != id } + (place.map { [Choice(id: id, place: $0)] } ?? [])
        refresh()
    }

    private func refresh() {
        updating = true
        notice = nil
        let asked = (savedChoices, widgetChoices, keepPages)
        Task { @MainActor in
            do { if try await !analyze() { show(.access) } } catch { notice = error.localizedDescription }
            // Another edit arrived while this one was being planned.
            if asked != (savedChoices, widgetChoices, keepPages) { refresh() } else { updating = false }
            if screen == .review && review == nil { show(.connect) }
        }
    }

    private func change(_ request: Request) {
        busy = "Keep your iPhone connected..."
        Task { @MainActor in
            defer { busy = nil }
            do {
                let reply = try await Engine.send(request)
                result = ([reply.message ?? ""] + (reply.followups ?? [])).joined(separator: "\n\n")
                undo = reply.backup
                review = nil
                finished = reply.currentLayout()
                widgetChoices = [:]
                show(.done)
                _ = try? await analyze()
            } catch {
                if request.action == "apply" { show(.plan) }
                notice = error.localizedDescription
                Journey.reached("error")
            }
        }
    }

    private func loadBackups() {
        Task { @MainActor in
            do {
                backups = try await Engine.send(Request(action: "backups")).backups ?? []
                show(.backups)
            } catch { notice = error.localizedDescription }
        }
    }

    private func reopen() {
        let settings = NSWorkspace.OpenConfiguration()
        settings.createsNewApplicationInstance = true
        NSWorkspace.shared.openApplication(at: Bundle.main.bundleURL, configuration: settings) { app, _ in
            if app != nil { DispatchQueue.main.async { NSApp.terminate(nil) } }
        }
    }

    private func settings(_ pane: String) {
        if let url = URL(string: "x-apple.systempreferences:" + pane) { NSWorkspace.shared.open(url) }
    }

    // MARK: Layout

    var body: some View {
        VStack(spacing: 0) {
            HStack(spacing: 10) {
                Image.bundled("Brand").resizable().frame(width: 29, height: 29)
                Text("iPhone Optimizer").font(.system(size: 16, weight: .bold, design: .rounded))
                Spacer()
                if screen != .backups {
                    Button(action: click(loadBackups)) { Label("Backups", systemImage: "clock.arrow.circlepath") }
                }
            }
            .padding(.leading, 80).padding(.trailing, 24).frame(height: 62)
            Divider()
            HStack(spacing: 0) {
                preview.frame(width: 380).clipped()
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
                    }.id(screen)
                }
            }
        }
        .disabled(busy != nil)
        .ignoresSafeArea(.container, edges: .top)
        .background(.white)
        .foregroundColor(.ink)
        .tint(.ocean)
        .frame(minWidth: 858, minHeight: 680)
        .overlay {
            if let busy {
                VStack(spacing: 12) { ProgressView(); Text(busy).font(.headline) }
                    .padding(24).background(.regularMaterial, in: RoundedRectangle(cornerRadius: 16))
            }
        }
        .task(id: screen) { await watch() }
        .onAppear {
            Journey.reached("opened")
            if started { start() } else { Task { await loadSample() } }
        }
        .alert("Restore this layout?", isPresented: Binding(get: { restoring != nil }, set: { if !$0 { restoring = nil } }),
               presenting: restoring) { backup in
            Button("Cancel", role: .cancel) {}
            Button("Restore layout", role: .destructive, action: click {
                change(Request(action: "restore", backup: backup.id, confirmed: true))
            })
        } message: { backup in
            Text("The layout from \(backup.title) replaces the current one on its original iPhone. The current layout is saved in Backups first.")
        }
    }

    private var preview: some View {
        ZStack {
            LinearGradient(colors: [Color(hex: 0xd4f3ec), Color(hex: 0xf5f4df)], startPoint: .topLeading, endPoint: .bottomTrailing)
            if let plan {
                VStack(spacing: 21) {
                    let current = screen == .review ? review?.currentLayout() : nil
                    let proposed = (screen == .review ? (try? review?.layout())?.targetLayout : screen == .done ? finished : nil) ?? plan.targetLayout
                    let layout = showCurrent ? current ?? proposed : proposed
                    let count = layout.pages.count
                    let shown = max(0, min(page, count - 1))
                    PhonePreview(layout: layout, page: shown, sample: isSample, editor: screen == .plan ? editor : nil)
                        .animation(.easeInOut(duration: 0.25), value: plan.targetLayout.placed.map(\.id))
                    HStack(spacing: 6) {
                        if current != nil {
                            Picker("Preview", selection: $showCurrent) {
                                Text("Now").tag(true)
                                Text("After").tag(false)
                            }.pickerStyle(.segmented).labelsHidden().frame(width: 120).focused($switching)
                        } else {
                            if updating { ProgressView().controlSize(.small) }
                            Text(isSample ? "Sample layout" : screen == .plan ? "Click an app to move it" : screen == .done && finished != nil ? "On your iPhone now" : "Planned layout")
                        }
                        // The switch must not move when only one of its two layouts has more pages.
                        if max(count, proposed.pages.count, current?.pages.count ?? 0) > 1 { Spacer(minLength: 0) }
                        if count > 1 {
                            turn("Previous page", "chevron.left", .leftArrow, by: -1).disabled(shown == 0)
                            Text("Page \(shown + 1) of \(count)").monospacedDigit().frame(width: 84)
                            turn("Next page", "chevron.right", .rightArrow, by: 1).disabled(shown == count - 1)
                        }
                    }.font(.system(size: 12, weight: .semibold)).foregroundColor(.ocean).frame(width: 316, height: 22)
                    .onChange(of: count) { page = shown }
                }
            }
        }
    }

    private func turn(_ title: String, _ symbol: String, _ key: KeyEquivalent, by step: Int) -> some View {
        Button(action: click { page += step }) {
            Image(systemName: symbol).frame(width: 22, height: 22).background(.white.opacity(0.7), in: Circle()).contentShape(Circle())
        }.buttonStyle(.plain).help(title).accessibilityLabel(title)
        .keyboardShortcut(switching ? nil : KeyboardShortcut(key, modifiers: []))  // The switch uses the arrow keys too.
    }

    /// What clicking an app or folder in the preview opens.
    private func editor(_ icon: Icon) -> AnyView {
        AnyView(VStack(alignment: .leading, spacing: 14) {
            if let members = icon.pages?.flatMap({ $0 }) {
                Text(icon.displayName).font(.headline)
                ForEach(members.keyed, id: \.key) { placement($0.icon) }
            } else {
                placement(icon)
            }
        }.padding(16).frame(width: 290).foregroundColor(.ink))
    }

    private func placement(_ icon: Icon) -> some View {
        let id = icon.bundleId ?? ""
        let usage = report?.apps?.first { $0.id == id }
        let chosen = choices.first { $0.id == id }?.place
        return VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 10) {
                AppTile(icon: icon, size: 30)
                VStack(alignment: .leading, spacing: 1) {
                    Text(catalog.name(icon)).font(.callout.weight(.semibold))
                    if let usage { Text("\(usage.opens) opens, \(usage.searches) of them searches").font(.caption).foregroundColor(.secondary) }
                }
            }
            HStack(spacing: 6) {
                ForEach([(Place.dock, "Dock"), (.page, "Page 1"), (.library, "App Library")], id: \.0) { place, title in
                    Button(title) { move(id, to: chosen == place ? nil : place) }
                        .buttonStyle(.bordered).tint(chosen == place ? .ocean : nil)
                        .accessibilityLabel("\(title), \(catalog.name(icon))")
                }
            }.controlSize(.small)
            if chosen != nil { Text("You placed this. Click again to undo.").font(.caption).foregroundColor(.secondary) }
        }
    }

    /// Often opened, but not on Page 1 or in the Dock.
    private var suggestions: [AppUsage] {
        let placed = Set(plan?.targetLayout.firstPage.compactMap(\.bundleId) ?? [])
        return Array((report?.apps ?? []).filter { !placed.contains($0.id) }.sorted { $0.opens > $1.opens }.prefix(8))
    }

    @ViewBuilder private var content: some View {
        switch screen {
        case .start:
            heading("Stop searching for\nyour own apps.")
            detail("See a Home Screen built from the apps you really open. Nothing on your iPhone changes until you approve it.")
            primary("Plan my Home Screen", "arrow.right", action: start)
            Toggle("Show real app icons", isOn: $storeIcons).toggleStyle(.checkbox)
            detail("Your app history is only read, never changed, and never leaves this Mac. For icons and names, the app asks Apple's App Store about the apps you use, but not how often. Turn that off above.")
        case .access:
            if access == "empty" {
                heading("Share your iPhone's Screen Time")
                detail("Access works, but this Mac has no iPhone app history yet.")
                row("iphone", "On your iPhone", "Settings > Screen Time > Share Across Devices.")
                row("laptopcomputer", "On this Mac", "Turn on the same switch. Use the same Apple Account.")
                primary("Open Screen Time settings", "arrow.up.forward") { settings("com.apple.Screen-Time-Settings.extension") }
                waiting("Waiting for the first sync, which can take a while. This page continues by itself.")
            } else {
                heading("Turn on one switch")
                detail("macOS keeps your synced app history behind Full Disk Access. The name sounds broad, and there is no narrower switch.")
                row("eye", "What it reads", "Which iPhone apps you opened, when, and from where. Not messages, photos or files.")
                row("lock", "What it does with it", "Works out your layout on this Mac. Your history is never changed or sent anywhere. Turn access off whenever you like.")
                primary("Open Full Disk Access", "arrow.up.forward") { settings("com.apple.preference.security?Privacy_AllFiles") }
                HStack(spacing: 13) {
                    Image(nsImage: NSApp.applicationIconImage).resizable().frame(width: 52, height: 52)
                        .onDrag { NSItemProvider(contentsOf: Bundle.main.bundleURL) ?? NSItemProvider() }
                        .accessibilityLabel("iPhone Optimizer app icon")
                    detail("Turn on iPhone Optimizer in the list. Not there? Drag this icon into it.")
                }
                waiting("Waiting for access. This page continues by itself.")
                Button("Already on? Reopen the app", action: click(reopen)).buttonStyle(.link)
            }
        case .plan:
            heading("Your new Home Screen")
            impact(report)
            Text("Based on the \(report?.opens?.formatted() ?? "") times you opened an app from its icon or a search in the last \(Int((report?.days ?? 0).rounded())) days.")
                .font(.caption).foregroundColor(.secondary).fixedSize(horizontal: false, vertical: true)
            primary("Put this on my iPhone", "iphone") { waitingFor = ""; show(.connect) }.disabled(updating)
            pagesSwitch
            widgetSwitches
            if !suggestions.isEmpty {
                VStack(alignment: .leading, spacing: 10) {
                    Text("Not on Page 1").font(.headline)
                    detail("Your most opened apps that are not on it. Click one to add it.")
                    LazyVGrid(columns: Array(repeating: GridItem(.flexible(), spacing: 8), count: 4), spacing: 12) {
                        ForEach(suggestions) { app in
                            let icon = Icon(displayName: app.name, bundleId: app.id, pages: nil, kind: "app", size: nil)
                            Button { page = 0; move(app.id, to: .page) } label: {
                                VStack(spacing: 4) {
                                    AppTile(icon: icon, size: 38)
                                    Text(catalog.name(icon)).font(.caption).lineLimit(1)
                                    Text("\(app.opens) opens").font(.caption2).foregroundColor(.secondary)
                                }.frame(maxWidth: .infinity).contentShape(Rectangle())
                            }.buttonStyle(.plain).accessibilityLabel("Add \(catalog.name(icon)) to Page 1")
                        }
                    }
                }
            }
            if !choices.isEmpty || !widgetChoices.isEmpty {
                Button("Undo my changes", action: click { page = 0; savedChoices = ""; widgetChoices = [:]; refresh() }).buttonStyle(.link)
            }
        case .connect:
            heading("Connect your iPhone")
            detail("You will see every change before anything moves.")
            row("cable.connector", "Plug in your iPhone", "Use a cable that can carry data. Some only charge.")
            row("lock.open", "Unlock it and tap Trust", "Your iPhone may ask for its passcode.")
            if !(paired && wireless) { status("Waiting for your iPhone. This page continues by itself.") }
            Divider()
            DisclosureGroup(isExpanded: Binding(get: { wireless }, set: { Journey.click(); setWireless($0) })) {
                VStack(alignment: .leading, spacing: 19) { wirelessSteps }
                    .frame(maxWidth: .infinity, alignment: .leading).padding(.top, 14)
            } label: {
                Text("No cable? Connect over Wi-Fi").font(.headline).contentShape(Rectangle())
                    .onTapGesture { Journey.click(); setWireless(!wireless) }
            }
            back(.plan)
        case .review:
            heading("Ready for \(review?.name ?? "your iPhone")")
            detail("\(review?.connection ?? ""), iPhone ending in \(String(review?.device?.suffix(6) ?? "")). No apps are deleted, and the current layout is backed up first.")
            impact(review)
            primary("Update my Home Screen", "checkmark") {
                change(Request(action: "apply", plan: review?.plan, device: review?.device, confirmed: true, wifi: wifi && review?.connection == "USB"))
            }.disabled(updating)
            pagesSwitch
            widgetSwitches
            if review?.connection == "USB" {
                Toggle("Also let this Mac reach this iPhone over Wi-Fi next time", isOn: $wifi).toggleStyle(.checkbox)
            }
            VStack(alignment: .leading, spacing: 6) {
                Text("What changes").font(.headline)
                ForEach(review?.changes ?? [], id: \.self) { Text($0).font(.callout).fixedSize(horizontal: false, vertical: true).textSelection(.enabled) }
            }
            ForEach(review?.followups ?? [], id: \.self) { detail($0) }
            detail("This is experimental. Keep a separate iPhone backup.")
            back(.plan)
        case .backups:
            heading("Backups")
            if backups.isEmpty {
                detail("None yet. One is saved on this Mac before each change to your iPhone.")
            } else {
                detail("Connect the original iPhone to restore a layout.")
                ForEach(backups) { backup in
                    HStack {
                        VStack(alignment: .leading, spacing: 4) {
                            Text(backup.title).font(.headline)
                            Text(backup.available ? "iPhone ending in \(backup.suffix)" + (backup.beforeRestore == true ? ", saved before a restore" : "") : "Manual recovery only (\(backup.mode))")
                                .font(.caption).foregroundColor(.secondary)
                        }
                        Spacer()
                        if backup.available { Button("Restore...", action: click { restoring = backup }) }
                    }
                    Divider()
                }
            }
            back(isSample ? (started ? .access : .start) : .plan)
        case .done:
            heading("All set")
            detail(result)
            if let undo {
                Button("Undo this change...", action: click {
                    restoring = Backup(id: undo, date: "before this change", mode: "", suffix: "", available: true, beforeRestore: nil)
                })
            }
            back(isSample ? .start : .plan)
        }
    }

    @ViewBuilder private var wirelessSteps: some View {
        if paired {
            status("Paired. Keep your iPhone unlocked.")
        } else if !code.isEmpty {
            row("lock.iphone", "Enter this code on your iPhone", "If it asks for its own passcode first, enter that, then this code.")
            Text(code).font(.system(size: 44, weight: .bold, design: .monospaced)).kerning(6).foregroundColor(.ocean)
                .textSelection(.enabled).accessibilityLabel("Pairing code \(code.map(String.init).joined(separator: " "))")
        } else {
            if !pairingNote.isEmpty { row("exclamationmark.triangle", pairingNote, "") }
            detail("Needs iOS 27 and an Apple setting called Developer Mode. Turning it on restarts your iPhone and lowers some of its security protections. You can turn it off when you are done.")
            row("1.circle", "Turn on Developer Mode", "On your iPhone, open Settings > Privacy & Security > Developer Mode, near the bottom. Turn on the switch and tap Restart. Already on? Skip to step 3.")
            row("2.circle", "Confirm after the restart", "Unlock your iPhone, tap Enable, and enter your passcode.")
            row("3.circle", "Pair with this Mac", "Use the same Wi-Fi on both. Open the Developer Mode page again. Under the switch, tap Pair with iPhone Optimizer, then Pair.")
            row("4.circle", "Enter two codes", "First your iPhone's own passcode. Then the 6-digit code that appears here.")
        }
    }

    private func back(_ target: Screen) -> some View {
        Button("Back", action: click { show(target) }).buttonStyle(.link)
    }

    private func waiting(_ text: String) -> some View {
        HStack(spacing: 9) { ProgressView().controlSize(.small); detail(text) }
    }

    /// One status line, and at most one problem. Having no iPhone yet is not a problem.
    @ViewBuilder private func status(_ text: String) -> some View {
        waiting(text)
        if pairingNote.isEmpty && !waitingFor.isEmpty && !waitingFor.hasPrefix("No trusted iPhone") { detail(waitingFor) }
    }

    private func heading(_ title: String) -> some View {
        Text(title).font(.system(size: 34, weight: .bold, design: .rounded)).fixedSize(horizontal: false, vertical: true)
            .textSelection(.enabled)
    }

    private func detail(_ text: String) -> some View {
        Text(text).font(.system(size: 14)).lineSpacing(3).foregroundColor(Color(hex: 0x475e64))
            .fixedSize(horizontal: false, vertical: true).textSelection(.enabled)
    }

    private func row(_ symbol: String, _ title: String, _ subtitle: String) -> some View {
        HStack(alignment: .top, spacing: 13) {
            Image(systemName: symbol).font(.system(size: 17, weight: .semibold)).foregroundColor(.ocean)
                .frame(width: 36, height: 36).background(Color(hex: 0xe1f4ee), in: RoundedRectangle(cornerRadius: 11))
            VStack(alignment: .leading, spacing: 3) {
                Text(title).font(.headline).fixedSize(horizontal: false, vertical: true).textSelection(.enabled)
                if !subtitle.isEmpty { detail(subtitle) }
            }
        }
    }

    /// What the layout changes, counted from real opens and searches.
    @ViewBuilder private func impact(_ reply: Reply?) -> some View {
        if let after = reply?.oneTap {
            let gain = after - (reply?.oneTapNow ?? after)
            VStack(alignment: .leading, spacing: 4) {
                HStack(spacing: 12) {
                    if gain != 0 {
                        percent(after - gain).foregroundColor(.secondary)
                        Image(systemName: "arrow.right").font(.system(size: 22, weight: .bold)).foregroundColor(.secondary).accessibilityLabel("to")
                    }
                    percent(after).foregroundColor(.ocean)
                    if gain != 0 {
                        Text("\(gain > 0 ? "+" : "")\(gain) \(abs(gain) == 1 ? "point" : "points")").font(.system(size: 15, weight: .bold, design: .rounded))
                            .foregroundColor(gain > 0 ? .white : Color(hex: 0x943e19)).padding(.horizontal, 11).padding(.vertical, 5)
                            .background(gain > 0 ? Color.ocean : Color(hex: 0xfbe5da), in: Capsule())
                    }
                }
                Text("of your app opens are one tap away" + (gain == 0 && reply?.oneTapNow != nil ? ", the same as now" : "")).font(.system(size: 15, weight: .medium))
            }.accessibilityElement(children: .combine)
        }
    }

    /// The plan uses as few pages as it can, unless the user wants the ones on the iPhone.
    @ViewBuilder private var pagesSwitch: some View {
        let reply = screen == .review ? review : report
        let current = try? reply?.layout()
        let forced = current?.keepPages == true && !keepPages  // There is too little history to choose.
        VStack(alignment: .leading, spacing: 9) {
            Text("Your pages").font(.headline)
            if current?.keepPages == true {
                detail(forced ? current?.pageRationale ?? "" : "Your other pages stay. What no longer fits on Page 1 goes to Page 2.")
            } else {
                if let why = current?.pageRationale, !why.isEmpty { detail(why) }
                detail((reply?.leaving.map { $0 == 1 ? "1 app moves" : "\($0) apps move" } ?? "Apps you rarely open move") + " to App Library. You can still find and open them there.")
            }
            Toggle(isOn: Binding(get: { current?.keepPages ?? keepPages }, set: { Journey.click(); page = 0; keepPages = $0; refresh() })) {
                HStack { Text("Keep all my other pages"); Spacer() }
            }.toggleStyle(.switch).controlSize(.small).disabled(updating || forced)
        }
    }

    /// Widgets that are on the iPhone already. The app cannot add new ones.
    @ViewBuilder private var widgetSwitches: some View {
        let reply = screen == .review ? review : report
        let widgets = reply?.currentLayout()?.widgets ?? []
        if !widgets.isEmpty {
            let on = Set(((try? reply?.layout())?.targetLayout.pages.first ?? []).compactMap(\.uniqueIdentifier))
            let free = 16 - widgets.filter { on.contains($0.uniqueIdentifier ?? "") }.reduce(0) { $0 + $1.cells }
            VStack(alignment: .leading, spacing: 9) {
                Text("Your widgets on Page 1").font(.headline)
                detail("A small widget takes the space of 4 apps. One you switch off moves to Page 2. It is not deleted.")
                ForEach(widgets, id: \.uniqueIdentifier) { widget in
                    let id = widget.uniqueIdentifier ?? "", shown = on.contains(id)
                    Toggle(isOn: Binding(get: { shown }, set: {
                        Journey.click(); page = 0; showCurrent = false; widgetChoices[id] = $0; refresh()
                    })) {
                        HStack {
                            Text(widget.displayName)
                            Spacer()
                            if !shown && widget.cells > free { Text("No room").font(.caption).foregroundColor(.secondary) }
                        }
                    }
                    .toggleStyle(.switch).controlSize(.small).disabled(updating || !shown && widget.cells > free)
                    .accessibilityLabel("\(widget.displayName) widget on Page 1")
                }
            }
        }
    }

    private func percent(_ value: Int) -> Text {
        Text("\(value)%").font(.system(size: 46, weight: .bold, design: .rounded))
    }

    private func primary(_ title: String, _ symbol: String, action: @escaping () -> Void) -> some View {
        Button(action: click(action)) {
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
