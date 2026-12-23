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
    let name: String
    var size: CGFloat = 40

    private var style: (String, Int, Int) {
        switch name {
        case "Messages", "WhatsApp": return ("message.fill", 0x71ef88, 0x1ab842)
        case "Phone": return ("phone.fill", 0x72ec7a, 0x0eb852)
        case "Maps", "Google Maps": return ("location.fill", 0x83cfac, 0x1075cd)
        case "Music": return ("music.note", 0xff7686, 0xeb2145)
        case "Camera": return ("camera.fill", 0xa1adbc, 0x334054)
        case "Gmail", "Mail": return ("envelope.fill", 0x4aafff, 0x1466ec)
        case "Calendar", "Google Calendar": return ("calendar", 0xfb8668, 0xf34848)
        case "Weather": return ("cloud.sun.fill", 0x5db5ff, 0x3165e9)
        case "Notes": return ("note.text", 0xffcd31, 0xe49b0b)
        case "Reminders": return ("checklist", 0x62d8c5, 0x0c8987)
        case "Clock": return ("clock", 0x334457, 0x081023)
        case "Safari", "Chrome": return ("safari.fill", 0x35c2ff, 0x055bda)
        case "Slack": return ("number", 0x96579c, 0x581561)
        case "Photos": return ("camera.macro", 0xff9781, 0xce4885)
        default: return ("", 0x849eb6, 0x385b79)
        }
    }

    var body: some View {
        let (symbol, top, bottom) = style
        RoundedRectangle(cornerRadius: size * 0.24, style: .continuous)
            .fill(LinearGradient(colors: [Color(hex: top), Color(hex: bottom)], startPoint: .top, endPoint: .bottom))
            .frame(width: size, height: size)
            .overlay {
                if symbol.isEmpty {
                    Text(String(name.prefix(2)).uppercased()).font(.system(size: size * 0.38, weight: .bold, design: .rounded))
                } else {
                    Image(systemName: symbol).font(.system(size: size * 0.55, weight: .medium))
                }
            }
            .foregroundColor(.white)
            .accessibilityLabel(name)
    }
}

struct PhonePreview: View {
    let layout: LayoutPlan.Layout
    var sample = false

    // Widgets already on the phone, packed into rows of two small ones or one wide one.
    private func widgetRows(_ widgets: [Icon]) -> [[Icon]] {
        widgets.reduce(into: []) { rows, widget in
            if widget.size == "small", let last = rows.last, last.count == 1, last[0].size == "small" {
                rows[rows.count - 1].append(widget)
            } else {
                rows.append([widget])
            }
        }
    }

    private func widget(_ names: [String], width: CGFloat = 105, height: CGFloat = 105) -> some View {
        let title = names.first ?? ""
        let weather = title == "Weather"
        return VStack(alignment: .leading, spacing: 5) {
            HStack(spacing: 4) {
                Image(systemName: weather ? "cloud.sun.fill" : "square.stack.3d.up.fill")
                Text(title).lineLimit(1).minimumScaleFactor(0.75)
            }.font(.system(size: 11, weight: .semibold))
            if sample && weather {
                Text("68\u{00B0}").font(.system(size: 32, weight: .medium, design: .rounded))
                Text("Partly cloudy").font(.caption)
            } else if sample && title == "Calendar" {
                Text("12").font(.system(size: 32, weight: .bold, design: .rounded))
                Text("Team sync  2 PM").font(.caption)
            } else {
                Spacer()
                Text(names.dropFirst().joined(separator: " + ")).font(.caption).lineLimit(2)
            }
        }
        .padding(10).frame(width: width, height: height, alignment: .topLeading)
        .background(weather ? Color(hex: 0x2078cb) : .white, in: RoundedRectangle(cornerRadius: 20))
        .foregroundColor(weather ? .white : .ink)
        .help(names.joined(separator: " + "))
    }

    private func tile(_ icon: Icon) -> some View {
        VStack(spacing: 3) {
            if let pages = icon.pages {
                let members = pages.flatMap { $0 }
                LazyVGrid(columns: Array(repeating: GridItem(.fixed(14), spacing: 2), count: 2), spacing: 2) {
                    ForEach(members.prefix(4).indices, id: \.self) { i in
                        AppTile(name: members[i].displayName, size: 14)
                    }
                }.frame(width: 40, height: 40)
                    .background(.white.opacity(0.65), in: RoundedRectangle(cornerRadius: 10))
                    .help(members.map(\.displayName).joined(separator: ", "))
            } else {
                AppTile(name: icon.displayName).help(icon.displayName)
            }
            Text(icon.displayName).font(.system(size: 9, weight: .medium)).lineLimit(1)
                .foregroundColor(.white).shadow(color: .black.opacity(0.8), radius: 2, y: 1)
        }.frame(width: 55)
    }

    var body: some View {
        let first = layout.pages.first ?? []
        let page = first.filter { $0.kind != "widget" }
        let existing = widgetRows(first.filter { $0.kind == "widget" })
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
            if !layout.smartStacksToCreate.isEmpty {
                HStack(spacing: 14) {
                    ForEach(layout.smartStacksToCreate.indices, id: \.self) { i in
                        widget(layout.smartStacksToCreate[i].widgets)
                    }
                }.frame(width: 224, alignment: .leading).padding(.vertical, 13)
            }
            if !existing.isEmpty {
                VStack(spacing: 10) {
                    ForEach(existing.indices, id: \.self) { row in
                        HStack(spacing: 14) {
                            ForEach(existing[row].indices, id: \.self) { i in
                                let item = existing[row][i]
                                widget([item.displayName], width: item.size == "small" ? 105 : 224,
                                       height: item.size == "large" ? 224 : 105)
                            }
                        }.frame(width: 224, alignment: .leading)
                    }
                }.padding(.vertical, 8)
            }
            LazyVGrid(columns: Array(repeating: GridItem(.fixed(55), spacing: 4), count: 4), spacing: 11) {
                ForEach(page.indices, id: \.self) { tile(page[$0]) }
            }.padding(.top, 6)
            Spacer(minLength: 4)
            HStack(spacing: 17) {
                ForEach(layout.dock.indices, id: \.self) { i in
                    AppTile(name: layout.dock[i].displayName)
                }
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
