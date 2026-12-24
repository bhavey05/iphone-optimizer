import SwiftUI

extension Image {
    static func bundled(_ name: String) -> Image {
        guard let url = Bundle.main.url(forResource: name, withExtension: "png"),
              let image = NSImage(contentsOf: url) else { return Image(systemName: "photo") }
        return Image(nsImage: image)
    }
}

extension Color {
    init(hex: Int) {
        self.init(red: Double(hex >> 16 & 255) / 255, green: Double(hex >> 8 & 255) / 255,
                  blue: Double(hex & 255) / 255)
    }
    static let ocean = Color(hex: 0x006c68)
    static let ink = Color(hex: 0x122f37)
}

struct AppTile: View {
    @EnvironmentObject private var catalog: Catalog
    let icon: Icon
    var size: CGFloat = 40
    var sample = false

    // Drawn stand-ins. Only Apple's apps get one on a real plan, so no other app is shown with a wrong logo.
    private var style: (String, Int, Int) {
        let plain = ("", 0x849eb6, 0x385b79)
        guard sample || icon.bundleId?.hasPrefix("com.apple.") == true else { return plain }
        switch icon.displayName {
        case "Messages": return ("message.fill", 0x71ef88, 0x1ab842)
        case "Phone": return ("phone.fill", 0x72ec7a, 0x0eb852)
        case "Maps": return ("location.fill", 0x83cfac, 0x1075cd)
        case "Music": return ("music.note", 0xff7686, 0xeb2145)
        case "Camera": return ("camera.fill", 0xa1adbc, 0x334054)
        case "Mail", "Gmail": return ("envelope.fill", 0x4aafff, 0x1466ec)
        case "Calendar": return ("calendar", 0xfb8668, 0xf34848)
        case "Weather": return ("cloud.sun.fill", 0x5db5ff, 0x3165e9)
        case "Notes": return ("note.text", 0xffcd31, 0xe49b0b)
        case "Reminders": return ("checklist", 0x62d8c5, 0x0c8987)
        case "Clock": return ("clock", 0x334457, 0x081023)
        case "Safari": return ("safari.fill", 0x35c2ff, 0x055bda)
        case "Slack": return ("number", 0x96579c, 0x581561)
        case "Photos": return ("camera.macro", 0xff9781, 0xce4885)
        default: return plain
        }
    }

    var body: some View {
        let shape = RoundedRectangle(cornerRadius: size * 0.24, style: .continuous)
        Group {
            if !sample, let image = catalog.image(icon.bundleId) {
                Image(nsImage: image).resizable().interpolation(.high).clipShape(shape)
            } else {
                let (symbol, top, bottom) = style
                shape.fill(LinearGradient(colors: [Color(hex: top), Color(hex: bottom)], startPoint: .top, endPoint: .bottom))
                    .overlay {
                        if symbol.isEmpty {
                            Text(String(catalog.name(icon).prefix(2)).uppercased())
                                .font(.system(size: size * 0.38, weight: .bold, design: .rounded))
                        } else {
                            Image(systemName: symbol).font(.system(size: size * 0.55, weight: .medium))
                        }
                    }.foregroundColor(.white)
            }
        }.frame(width: size, height: size).accessibilityLabel(catalog.name(icon))
    }
}

/// An app or folder in the preview. Clicking it opens the editor.
private struct Tile<Editor: View>: View {
    @EnvironmentObject private var catalog: Catalog
    let icon: Icon
    let sample, labeled: Bool
    let editor: ((Icon) -> Editor)?
    @State private var editing = false
    @State private var hovering = false

    private var title: String { icon.pages == nil ? catalog.name(icon) : icon.displayName }

    @ViewBuilder private var picture: some View {
        if let members = icon.pages?.flatMap({ $0 }) {
            LazyVGrid(columns: Array(repeating: GridItem(.fixed(14), spacing: 2), count: 2), spacing: 2) {
                ForEach(members.prefix(4).indices, id: \.self) { AppTile(icon: members[$0], size: 14, sample: sample) }
            }.frame(width: 40, height: 40).background(.white.opacity(0.65), in: RoundedRectangle(cornerRadius: 10))
        } else {
            AppTile(icon: icon, sample: sample)
        }
    }

    var body: some View {
        Button { editing = true } label: {
            VStack(spacing: 3) {
                picture.scaleEffect(hovering && editor != nil ? 1.09 : 1)
                if labeled {
                    Text(title).font(.system(size: 9, weight: .medium)).lineLimit(1)
                        .foregroundColor(.white).shadow(color: .black.opacity(0.8), radius: 2, y: 1)
                }
            }.frame(width: labeled ? 55 : 40).contentShape(Rectangle())
        }
        .buttonStyle(.plain).allowsHitTesting(editor != nil)
        .onHover { hovering = $0 }.animation(.easeOut(duration: 0.12), value: hovering)
        .help(title).accessibilityLabel(title)
        .popover(isPresented: $editing, arrowEdge: .trailing) { editor?(icon) }
    }
}

struct PhonePreview<Editor: View>: View {
    let layout: LayoutPlan.Layout
    let page: Int
    var sample = false
    var editor: ((Icon) -> Editor)?

    private struct Spot: Identifiable {
        let id: String, icon: Icon
        let column, row, width, height: Int
    }

    /// Widgets start on the first, third or fifth row and apps fill the free cells around them, as on the iPhone.
    private var spots: [Spot] {
        var taken = Set<Int>(), spots: [Spot] = []
        func place(_ key: String, _ icon: Icon, width: Int = 1, height: Int = 1, from start: Int = 0) {
            for cell in start..<24 where cell % 4 % width == 0 && cell / 4 % min(height, 2) == 0 && cell / 4 + height <= 6 {
                let block = (0..<width * height).map { cell + $0 % width + $0 / width * 4 }
                guard taken.isDisjoint(with: block) else { continue }
                taken.formUnion(block)
                spots.append(Spot(id: key, icon: icon, column: cell % 4, row: cell / 4, width: width, height: height))
                return
            }
        }
        let stacks = page == 0 ? layout.smartStacksToCreate.map {
            Icon(displayName: $0.widgets.joined(separator: " + "), bundleId: nil, pages: nil, kind: "widget", size: "small")
        } : []
        let items = layout.pages.indices.contains(page) ? layout.pages[page] : []
        let kept = items.prefix { $0.kind == "widget" }
        for (key, item) in (kept + stacks + items.dropFirst(kept.count)).keyed {
            if item.kind == "widget" {
                place(key, item, width: item.size == "small" ? 2 : 4, height: item.size == "large" ? 4 : 2)
            } else {
                place(key, item, from: stacks.isEmpty ? 0 : 8)
            }
        }
        return spots
    }

    /// Shows which app a widget is from. Only the sample has content to show.
    private func widget(_ icon: Icon, width: CGFloat, height: CGFloat) -> some View {
        let names = icon.displayName.components(separatedBy: " + ")
        let weather = sample && names[0] == "Weather"
        let symbol = width > 105 ? 52.0 : 40
        return Group {
            if weather || sample && names[0] == "Calendar" {
                VStack(alignment: .leading, spacing: 5) {
                    HStack(spacing: 4) {
                        Image(systemName: weather ? "cloud.sun.fill" : "square.stack.3d.up.fill")
                        Text(names[0])
                    }.font(.system(size: 11, weight: .semibold))
                    Text(weather ? "68\u{00B0}" : "12").font(.system(size: 32, weight: weather ? .medium : .bold, design: .rounded))
                    Text(weather ? "Partly cloudy" : "Team sync  2 PM").font(.caption)
                }.padding(10).frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
            } else {
                VStack(spacing: 2) {
                    if let id = icon.appId {
                        AppTile(icon: Icon(displayName: icon.displayName, bundleId: id, pages: nil, kind: "app", size: nil), size: symbol, sample: sample)
                    } else {
                        Image(systemName: "square.stack.3d.up.fill").font(.system(size: symbol * 0.7)).foregroundColor(.ocean).frame(height: symbol)
                    }
                    Text(names.joined(separator: ", ")).font(.system(size: 11, weight: .semibold)).lineLimit(2)
                        .multilineTextAlignment(.center).padding(.top, 3)
                    Text(names.count > 1 ? "Widget stack" : "Widget").font(.system(size: 9)).foregroundColor(.ink.opacity(0.65))
                }.padding(8)
            }
        }
        .frame(width: width, height: height)
        .background(weather ? Color(hex: 0x2078cb) : .white, in: RoundedRectangle(cornerRadius: 20))
        .foregroundColor(weather ? .white : .ink)
        .help(icon.displayName)
        .accessibilityElement(children: .ignore).accessibilityLabel("\(icon.displayName) widget").accessibilityAddTraits(.isStaticText)
    }

    var body: some View {
        VStack(spacing: 0) {
            HStack {
                Text("9:41").fontWeight(.bold)
                Spacer()
                Image(systemName: "wifi")
                Image(systemName: "battery.100")
            }
            .font(.system(size: 11)).foregroundColor(.white).padding(.horizontal, 25)
            .frame(height: 42)
            .overlay(Capsule().fill(.black).frame(width: 76, height: 21))
            ZStack(alignment: .topLeading) {
                ForEach(spots) { spot in
                    Group {
                        if spot.icon.kind == "widget" {
                            widget(spot.icon, width: spot.width == 2 ? 105 : 224, height: spot.height == 2 ? 105 : 235)
                        } else {
                            Tile(icon: spot.icon, sample: sample, labeled: true, editor: editor)
                        }
                    }
                    .frame(width: CGFloat(spot.width * 59 - 4), height: CGFloat(spot.height * 65 - 11))
                    .offset(x: CGFloat(spot.column * 59), y: CGFloat(spot.row * 65))
                }
            }.frame(width: 232, height: 379, alignment: .topLeading).padding(.top, 6)
            HStack(spacing: 7) {
                if layout.pages.count > 1 {
                    ForEach(layout.pages.indices, id: \.self) { Circle().fill(.white.opacity($0 == page ? 1 : 0.45)).frame(width: 5, height: 5) }
                }
            }.frame(maxHeight: .infinity).accessibilityHidden(true)
            HStack(spacing: 17) {
                ForEach(layout.dock.keyed, id: \.key) { Tile(icon: $0.icon, sample: sample, labeled: false, editor: editor) }
            }.frame(width: 234, height: 62)
                .background(.white.opacity(0.26), in: RoundedRectangle(cornerRadius: 23))
            Capsule().fill(.white).frame(width: 79, height: 3).padding(.vertical, 8)
        }
        .frame(width: 254, height: 524)
        .background { Image.bundled("Wallpaper").resizable().scaledToFill() }
        .clipShape(RoundedRectangle(cornerRadius: 39, style: .continuous))
        .padding(7).background(Color(hex: 0x10191d), in: RoundedRectangle(cornerRadius: 46, style: .continuous))
        .overlay(RoundedRectangle(cornerRadius: 46, style: .continuous).strokeBorder(.white.opacity(0.4), lineWidth: 2))
        .shadow(color: .ink.opacity(0.28), radius: 22, y: 16)
    }
}
