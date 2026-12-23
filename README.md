# iPhone Optimizer

**Plan your iPhone Home Screen from the apps you actually use.** The native Mac app, CLI and MCP server use synced Screen Time history to recommend a Dock, first page, folders and widgets. Previewing a layout does not require connecting your phone.

![iPhone Optimizer's native Mac app displaying a fictional Home Screen](https://raw.githubusercontent.com/bhavey05/iphone-optimizer/main/site/desktop.webp)

## Mac app

For **Apple silicon and macOS 15 or newer**. Check [GitHub Releases](https://github.com/bhavey05/iphone-optimizer/releases) for the notarized `arm64.dmg`. If it is not listed, the public Mac installer is not available yet. Local development images are not for distribution.

1. Open the DMG and drag **iPhone Optimizer** to Applications. The app includes the Python engine and device driver. No Terminal, account with us or subscription is needed.
2. Explore the fictional sample, or click **Plan my Home Screen**. On your Mac and iPhone, enable **Screen Time > Share Across Devices** with the same Apple Account.
3. Grant **Full Disk Access** to **iPhone Optimizer** in System Settings, then quit and reopen it. This broad permission is needed to read synced app launch history. Revoke it at any time.
4. Preview your layout and customize your Dock exclusions, App Library choices and widget space. Social apps stay in App Library unless you choose **Allow on Home**. Your choices are saved on this Mac. Stop here to follow the plan manually.
5. To apply, connect a single trusted iPhone by USB or Finder Wi-Fi sync. The review shows Page 1 now and after, and lists every app that moves. Check the device name and identifier before confirming. **This replaces the Dock and Home Screen pages.** Add suggested widgets by hand. Use **Backups** to restore on the original iPhone. A restore saves the layout it replaces first.

Live changes are experimental. Keep an independent backup first. The native app uses the paired transport for recoverable edits, not Mirroring. The additional Mirroring modes below are for the CLI and MCP only.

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

**Stop here to organize manually.** The saved plan includes the proposed grid, Dock rationale, and estimated savings. Live editing is optional and experimental. See [transport limits](#live-editing-and-recovery) before confirming a write.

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
  [Transport Negotiator]       (zero USB cable required)
         ├── Wi-Fi/USB Lockdown + Mirroring ──► HYBRID
         │     1. Back up and write the layout, then compare the readback
         │     2. Use iPhone Mirroring to add widgets; stack manually
         ├── iPhone Mirroring only (default) ─► MIRROR (100% wireless)
         └── Lockdown only ───────────────────► LOCKDOWN + manual widget checklist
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

**Privacy:** Standalone analysis runs locally. It does not need the contents of your apps. Plans, backups, and checkpoints can contain device IDs, app usage, widget data, and on-screen labels from Mirroring. Treat them as private. MCP returns results to your chosen client, which may share them with its model provider. Only grant access to a trusted host.

### How Those Signals Optimize Your Home Screen

1. **Launch-Surface Friction Score:** Instead of treating every app open equally, each launch is weighted by effort:
   - Widget (`0.5`) / Home Screen (`1.0`) < App Switcher (`1.5`) < App Library Suggested/Recents (`2.5`) < App Library Category (`3.5`) < Spotlight (`4.0`) < App Library Search (`5.0`).
   - Apps you repeatedly swipe to App Library or type into Search to open bubble straight to the Dock and Page 1.
2. **Core Loop Dock Selection (4 slots):** Combines manual opens, high-friction opens, and **co-usage transitions** (app pairs switched within 45 seconds, e.g., `Messages <-> Gmail <-> Slack <-> Chrome`).
3. **Glance / Smart Stack Widget Candidates:** Apps with high open frequency, median session duration `<= 15s`, and `>= 50%` of opens under 15 seconds (e.g., Weather, Clock/Timer, WHOOP, Calendar, Gmail) are prime widget candidates so you can glance without launching.
4. **Intentional-Friction Exclusions:** High-dwell apps (e.g., Reddit, Hinge, Instagram, TikTok, X) stay in the App Library by default so you don't accidentally put distractions on Page 1. Use `--allow <bundle-id>` to include one.
5. **Focus Mode Skew Hints:** Compares normalized weekday vs. weekend launch rates to surface Work Focus vs. Weekend Focus page candidates.
6. **Before/After Drift Audit (`iphone-opt audit`):** Splits your Biome history into baseline vs. recent windows to verify your real-world drop in App Library/Search launches after changing your layout.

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

# 2. Save the exact layout to review. Use --smart-stacks 0 to skip widgets.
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
| `generate_plan` | Saves an `OptimizationPlan` and returns its `plan_id`, ASCII preview and estimated savings. |
| `apply_plan` | Previews a `plan_id` on the phone and returns a new one. `confirm=true` applies exactly that preview, on the same phone and transport. |
| `resume_run` | Resumes a paused or interrupted run without repeating completed steps. `skip_step=true` skips a Mirroring step you finish by hand. |
| `list_backups` | Lists saved pre-apply backups under `~/.iphone-optimizer/backups/`. |
| `restore_backup` | Previews by default; `confirm=true` saves the current layout, then restores a Lockdown archive on its original iPhone. |
| `audit_drift` | Compares recent `N` days against your earlier baseline window in Biome. |

---

## Live editing and recovery

Only `apply --confirm` starts a live run. `apply` alone previews the steps without creating a resumable checkpoint. With a paired phone it also reads the current layout, lists what would move, and skips apps that are no longer installed. If no transport is available, `auto` shows an offline Mirroring preview. Preview again after connecting. A saved plan fixes the layout, not the transport: specify the same `--mode` for preview and execution. Keep only the intended phone connected. If it is attached by USB and Wi-Fi, USB is used. Check `doctor` and `analyze` if several devices sync Screen Time; the richest matching stream is selected heuristically.

| Mode | Setup | What to expect |
| --- | --- | --- |
| `lockdown` | Install the `lockdown` extra. Trust the Mac, then use USB or Finder's “Show this iPhone when on Wi-Fi”. | Replaces Dock and pages. Non-placed apps move to App Library; existing configured widgets are retained on trailing pages. Add new widgets manually. |
| `mirror` | Install `mirroir-mcp` (`brew install jfarcand/tap/mirroir-mcp`), grant Screen Recording and Accessibility, open iPhone Mirroring and run `mirroir doctor`. | Gesture automation expects English labels and a 326×720 view with one visible Home Screen page next to App Library. It cannot verify exact placement, clear existing icons, or restore the original layout. |
| `hybrid` | Both transports on the same phone. | Lockdown writes the layout, then Mirroring adds suggested widgets. Drag widgets together manually to finish stacks. |
| `auto` | Default; checks available transports. | Uses Lockdown alone if no Mirroring steps are needed. Otherwise prefers hybrid, then Mirroring, then Lockdown. |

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
