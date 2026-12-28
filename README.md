# iPhone Optimizer

**Plan your iPhone Home Screen from the apps you actually use.** The native Mac app, CLI and MCP server use synced Screen Time history to recommend a Dock, first page and folders. Previewing a layout does not require connecting your phone.

![iPhone Optimizer's native Mac app displaying a fictional Home Screen](https://raw.githubusercontent.com/bhavey05/iphone-optimizer/main/site/desktop.webp)

## Your data stays on your Mac

Full Disk Access is a big thing to ask for. macOS has no narrower switch for Screen Time files, so here is exactly what the Mac app does with it:

| | |
|---|---|
| **Reads** | One Screen Time stream, `App.InFocus`: which iPhone apps you opened, when, and from where. No messages, photos or files. |
| **Changes** | Nothing in that history. It is opened read-only. Your iPhone changes only after you review a layout and click **Update my Home Screen**. |
| **Saves on your Mac** | Layout backups, the layout and app list of your iPhone when it was last read, icons, your choices, a log of time and clicks per step, and a pairing key if you connect without a cable. |
| **Sends** | App identifiers, such as `com.spotify.client`, to Apple's App Store to get icons and names. Never how often or when you use them. Turn it off with **Show real app icons**. |
| **Never has** | An account, analytics, ads, or a server of ours. |

The app also talks to your iPhone, over the cable or your own Wi-Fi. Check it yourself: all internet code is in [`macos/Catalog.swift`](macos/Catalog.swift), and [a test](tests/test_privacy.py) fails if any is added elsewhere. You can turn Full Disk Access off again once you have your plan. If you connect the MCP server to an AI client, that client sees the results and may send them to its provider.

## Mac app

For **Apple silicon and macOS 15 or newer**. Check [GitHub Releases](https://github.com/bhavey05/iphone-optimizer/releases) for the notarized `arm64.dmg`. If it is not listed, the public Mac installer is not available yet. Local development images are not for distribution.

1. Open the DMG and drag **iPhone Optimizer** to Applications. The app includes the Python engine and device driver. No Terminal, account with us or subscription is needed.
2. Explore the fictional sample if you like. On your Mac and iPhone, enable **Screen Time > Share Across Devices** with the same Apple Account.
3. Click **Plan my Home Screen**, then turn on **iPhone Optimizer** under **Full Disk Access**. The app notices and continues by itself; if macOS offers to reopen it, accept. This broad permission is needed to read synced app launch history. Revoke it at any time.
4. Check the layout. Click any app in the preview to move it to the Dock, Page 1 or App Library. Social apps are not put on Page 1 until you add them. Your choices are saved on this Mac.
5. To apply, click **Put this on my iPhone** and plug in one iPhone with a cable that can carry data. Unlock it and tap **Trust**. No cable? On iOS 27, open **Connect over Wi-Fi** on the same page and pair with a 6-digit code. This needs Developer Mode. Turning it on restarts the iPhone and lowers some of its security protections. You can turn it off when you are done. The review shows every page now and after, and lists every app that moves. Check the device name and identifier before confirming. **This replaces your pages with one or two.** Apps that do not earn a place there move to App Library, and none are deleted. Turn on **Keep all my other pages** to change only the Dock and Page 1. A switch for each widget you already have keeps it on Page 1 or moves it to Page 2. An iPhone does not report empty gaps or hidden pages, so gaps close and hidden pages show again. The app never adds new widgets. Use **Backups** to restore on the original iPhone. A restore saves the layout it replaces first.

Live changes are experimental. Keep an independent backup first. The native app uses the paired transport for recoverable edits, not Mirroring. The additional Mirroring modes below are for the CLI and MCP only. They take over your pointer while they run. In our last test on a real iPhone, they stopped at the App Library search before moving anything, so use the paired connection instead.

For local builds, see [Mac build and release](RELEASING.md#mac-build-and-release).

## Try the CLI

With [uv](https://docs.astral.sh/uv/), and nothing else to install:

```bash
uvx --from git+https://github.com/bhavey05/iphone-optimizer iphone-opt demo
```

From a checkout, use `uv run --isolated --locked iphone-opt demo`.

The demo uses fictional data. It needs no permissions, makes no device calls, and cannot be applied. To install both `iphone-opt` and `iphone-opt-mcp` from the checkout:

```bash
uv tool install .
iphone-opt setup
iphone-opt plan --out layout.json
```

For your own plan, use macOS 15+, Python 3.11+ (or `uv`), and the same Apple Account on your iPhone and Mac. Enable **Screen Time > Share Across Devices** on both. Grant **Full Disk Access** to the terminal or MCP host and restart it. `iphone-opt setup --open-settings` opens the relevant privacy pane. Sync may take time.

The saved plan includes the proposed grid, Dock rationale, and how many of your app opens are one tap away. Live editing is optional and experimental. See [transport limits](#live-editing-and-recovery) before confirming a write.

---

## Why This Exists

Most iPhone layout tools either require plugging in a USB cable, only count page-to-page swipes for apps already on your Home Screen, or cannot create widgets/Smart Stacks and hide pages.

`iphone-optimizer` combines two complementary channels and automatically picks the best one available:

```
  ~/Library/Biome/.../App.InFocus (SEGB v2, synced locally on Mac)
         │
         ▼
  [Biome Telemetry Engine] ──► Launch-surface friction (transitionReason),
         │                      <15s glance scores, 45s co-usage pairs, drift audit
         ▼
  [Optimizer Engine] ────────► Dock (4 core loop), Page 1 apps, semantic folders,
         │                      Smart Stacks, reserved grid gaps (fixedLocations),
         │                      App Library exclusions and widget suggestions
         ▼
  [Transport Negotiator]       (needs a paired iPhone: USB or Wi-Fi sync)
         ├── Wi-Fi/USB Lockdown + Mirroring ──► HYBRID
         │     1. Back up and write the layout, then compare the readback
         │     2. Use iPhone Mirroring to add widgets; stack manually
         ├── Lockdown only ───────────────────► LOCKDOWN + manual widget checklist
         └── No paired phone ─────────────────► stops: connect the iPhone (MIRROR only with --mode mirror)
         │
         ▼
  [Checkpointed Executor] ───► Persists every step to ~/.iphone-optimizer/runs/
         └─ If paused for Touch ID / focus -> `iphone-opt resume <id>`
```

---

## What Data Is Used (Apple Biome Explained)

### What is Apple Biome?

**Biome** is Apple's on-device behavioral event store introduced in iOS 15 / macOS 12 (`~/Library/Biome/streams/`). When you turn on **Screen Time -> Share Across Devices** on both your iPhone and Mac, iCloud syncs your iPhone's `App.InFocus` focus stream to your Mac at:

```
~/Library/Biome/streams/restricted/App.InFocus/remote/<device-uuid>/
```

These files use Apple's **SEGB v2** binary segment format containing compact protobuf records (typically ~28–30 days of rolling history). `iphone-optimizer` includes a native, zero-external-dependency Python SEGB v2 parser.

### Exact Fields Read (and What Is Never Read)

From each live `App.InFocus` record (`state == 1`), `iphone-optimizer` uses these fields, falling back to the segment timestamp when needed:

| Field | Example | Why It Matters |
| :--- | :--- | :--- |
| `bundleID` | `com.google.Gmail` | Identifies which app was opened. |
| `starting` | `true` / `false` | Pairs focus start and end timestamps to compute exact session duration. |
| `absoluteTimestamp` | `815591087.5` | Computes time-of-day patterns, weekday vs. weekend skew, and app-to-app switch intervals. |
| `launchReason` (`transitionReason`) | `com.apple.SpringBoard.transitionReason.appLibrarySearch` | Reveals **how** you launched the app — Home Screen, Widget, App Switcher, Notification, Spotlight, App Library Category, or App Library Search. |

**Privacy:** Standalone analysis runs locally. With **Show real app icons** on, the Mac app sends app identifiers, but no usage, to Apple's App Store lookup to get names and icons. Turn it off on the first screen. The Mac app also logs the time and click count for each step to `~/.iphone-optimizer/journey.jsonl`. That file has no app names and is never sent. It does not need the contents of your apps. Plans, backups, and checkpoints can contain device IDs, app usage, widget data, and on-screen labels from Mirroring. Treat them as private. MCP returns results to your chosen client, which may share them with its model provider. Only grant access to a trusted host.

### How Those Signals Optimize Your Home Screen

1. **Which opens count:** Only the times you went to find an app: its icon on the Home Screen or in App Library, or a search. Opens from notifications, widgets, the app switcher and other apps are left out, because a new layout does not change them.
2. **Ranking:** Each of those opens is one point. A search is two, because it also takes typing. The top four apps get the Dock, and the next ones fill Page 1.
3. **Folders:** A folder takes a second tap, so its apps count half. It gets a spot on Page 1 only if it is used more than the app that would be there.
4. **Widgets:** The history shows taps on a widget, but not when you look at one, so it cannot tell which widgets you need. Widgets on Page 1 stay as long as 8 of its 24 spots are left for apps, and the Mac app has a switch for each. New widgets are never planned unless you ask for them with `--smart-stacks`.
5. **Pages:** One page if it holds at least 95% of the opens of the apps that may be placed. Otherwise two, filled with the next most used apps. All other apps move to App Library. App Library cannot hold widgets or web shortcuts, so they keep a place even if that needs another page. With less than 14 days of history, or with **Keep all my other pages** or `--keep-pages`, the other pages stay and what no longer fits on Page 1 goes to Page 2.
6. **Intentional-Friction Exclusions:** High-dwell apps (e.g., Reddit, Hinge, Instagram, TikTok, X) are not put on a page by default. Those already on another page stay there only if you keep your pages. Use `--allow <bundle-id>` to include one, or `--keep-hidden <bundle-id>` to move an app to App Library.
7. **Focus Mode Skew Hints:** Compares normalized weekday vs. weekend launch rates to surface Work Focus vs. Weekend Focus page candidates.
8. **Before/After Drift Audit (`iphone-opt audit`):** Splits your Biome history into baseline vs. recent windows to verify your real-world drop in App Library/Search launches after changing your layout.

---

## Other install options

Install the current GitHub default branch with **`uv`**:
```bash
uv tool install git+https://github.com/bhavey05/iphone-optimizer
```

Or with **`pipx`**:
```bash
pipx install git+https://github.com/bhavey05/iphone-optimizer
```

Or with **optional Wi-Fi/USB Lockdown fast-path** (`pymobiledevice3`):
```bash
uv tool install "iphone-optimizer[lockdown] @ git+https://github.com/bhavey05/iphone-optimizer"
```

From a checkout, use `uv tool install ".[lockdown]"` for the same optional extra. If `iphone-opt` is not on your PATH, run `uv tool update-shell` and restart the terminal. Check the installed build with `iphone-opt --version`.

---

## Using Standalone (No AI Harness Needed)

```bash
# 1. Inspect your last 30 days of launch-surface friction & widget candidates
iphone-opt analyze --days 30

# 2. Save the exact layout to review.
iphone-opt plan --days 30 --exclude-dock com.apple.mobilephone --out layout.json

# 3. Check live editing prerequisites, then preview steps without changing the phone.
iphone-opt doctor
iphone-opt apply --plan layout.json

# 4. Only after reviewing the plan, target device and selected transport:
iphone-opt apply --plan layout.json --confirm

# 5. If paused or interrupted, inspect the screen before resuming.
iphone-opt resume <run-id>
iphone-opt resume <run-id> --skip   # finish the paused Mirroring step by hand

# 6. List backups, preview a restore, or measure drift after a week.
iphone-opt backups
iphone-opt restore <backup-id>
iphone-opt audit --recent-days 7
```

---

## Using With Any AI Harness (MCP)

`iphone-opt-mcp` speaks **Model Context Protocol (stdio)**. The setup command prints a shell command or unwrapped JSON on stdout and sends file-location hints to stderr. Merge JSON into an existing configuration instead of replacing it.

```bash
iphone-opt setup --client claude-code     # Claude Code CLI
iphone-opt setup --client claude-desktop  # Claude Desktop
iphone-opt setup --client codex           # OpenAI Codex CLI
iphone-opt setup --client devin           # Devin CLI
iphone-opt setup --client cursor          # Cursor
iphone-opt setup --client windsurf        # Windsurf
iphone-opt setup --client vscode          # VS Code Copilot
iphone-opt setup --client generic         # Zed, Cline, Goose, or any stdio MCP client
```

### Exposed MCP Tools

| Tool | Description |
| :--- | :--- |
| `doctor` | Checks Biome readability, Wi-Fi/USB Lockdown devices, `mirroir-mcp` health, and auto-selected mode. |
| `analyze_usage` | Returns launch surfaces, top friction apps, `<15s` glance widget candidates, co-usage transitions, and Focus skew. |
| `generate_plan` | Saves an `OptimizationPlan` and returns its `plan_id`, ASCII preview, and the opens and searches it is based on. |
| `apply_plan` | Previews a `plan_id` on the phone and returns a new one. `confirm=true` applies exactly that preview, on the same phone and transport. |
| `resume_run` | Resumes a paused or interrupted run without repeating completed steps. `skip_step=true` skips a Mirroring step you finish by hand. |
| `list_backups` | Lists saved pre-apply backups under `~/.iphone-optimizer/backups/`. |
| `restore_backup` | Previews by default; `confirm=true` saves the current layout, then restores a Lockdown archive on its original iPhone. |
| `audit_drift` | Compares recent `N` days against your earlier baseline window in Biome. |

---

## Live editing and recovery

Only `apply --confirm` starts a live run. `apply` alone previews the steps without creating a resumable checkpoint. With a paired phone it also reads the current layout, lists what would move, and skips apps that are no longer installed. If no paired phone is found, `auto` shows an offline preview and tells you to connect one. Preview again after connecting. A saved plan fixes the layout, not the transport: specify the same `--mode` for preview and execution. Keep only the intended phone connected. If it is attached by USB and Wi-Fi, USB is used. Check `doctor` and `analyze` if several devices sync Screen Time; the richest matching stream is selected heuristically.

| Mode | Setup | What to expect |
| --- | --- | --- |
| `lockdown` | Install the `lockdown` extra. Trust the Mac, then use USB or Finder's “Show this iPhone when on Wi-Fi”. | Replaces the Dock and pages. Widgets on your first page stay at the top of Page 1 if they fit, and the others go to Page 2. Apps that do not earn a place on one or two pages move to App Library. With `--keep-pages`, only apps you name with `--keep-hidden` do. Add new widgets manually. |
| `mirror` | Install `mirroir-mcp` (`brew install jfarcand/tap/mirroir-mcp`), grant Screen Recording and Accessibility, open iPhone Mirroring and run `mirroir doctor`. | Gesture automation expects English labels and a 326×720 view with one visible Home Screen page next to App Library. It cannot verify exact placement, clear existing icons, or restore the original layout. |
| `hybrid` | Both transports on the same phone. | Lockdown writes the layout, then Mirroring adds suggested widgets. Drag widgets together manually to finish stacks. |
| `auto` | Default; checks available transports. | Uses Lockdown alone if no Mirroring steps are needed. Otherwise prefers hybrid, then Lockdown. With no paired phone it stops and asks you to connect one; it never picks Mirroring alone. |

These interfaces depend on iOS and macOS versions. Keep an independent backup before live edits. Check the phone after any interrupted step. **Paused** and **interrupted** runs can resume: after a lost connection, `resume` reads the phone first and does not write again if the layout is already there. A Mirroring gesture that stopped partway is never repeated; you are asked to check it instead. Only one live change can run at a time. If a run fails, inspect the phone and backup before starting another run.

A folder may move into the rows reserved for widgets, and the readback cannot detect that. Check for it after applying.

Lockdown and hybrid runs save a typed icon archive in `~/.iphone-optimizer/backups/<run-id>/`. Preview it with `iphone-opt restore <backup-id>`. **`iphone-opt restore <backup-id> --confirm` replaces the current layout** on the original iPhone. The current layout is saved as a new backup first. Backups that do not record a device, including older JSON ones, also require `--udid` from `iphone-opt doctor --json`. JSON backups may lack exact widget data. Mirroring-only backups contain a plan and visible labels, not a full layout. Undo those moves manually.

---

## Development

```bash
git clone https://github.com/bhavey05/iphone-optimizer.git
cd iphone-optimizer
uv sync --locked --all-extras
uv run --no-sync pytest -v
```

See [RELEASING.md](RELEASING.md) for the package build, clean-install tests, and hardware checks.
