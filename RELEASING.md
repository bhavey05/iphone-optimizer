# Releasing iphone-optimizer

The desktop deliverable is a standalone Apple silicon Mac app in a drag-to-Applications disk image. The separate Python wheel installs `iphone-opt` and `iphone-opt-mcp`. The iPhone needs no app.

## Mac build and release

Use an Apple silicon Mac with `uv`, Xcode command-line tools and the macOS SDK. No Xcode project or Python installation is required. Build from the project root:

```bash
bash scripts/build_macos.sh --local
build/mac-env/bin/python scripts/prepare_site.py --local
build/mac-env/bin/python -m http.server 8137 --bind 127.0.0.1 --directory build/site-local
```

The build pins a portable CPython under `build/python`, freezes the helper with PyInstaller, compiles SwiftUI, verifies signatures, tests the bundled driver and sample, and checks linked binaries for deployment compatibility. The local DMG in `dist/macos/` is ad hoc signed for testing only. Do not distribute it or ask users to disable Gatekeeper. The local website's download includes this image. Never publish `build/site-local`.

Before public release, install a valid **Developer ID Application** certificate and private key in Keychain. Use `xcrun notarytool store-credentials` interactively to set up a Keychain profile. Export `DEVELOPER_ID_APPLICATION` with the full identity name and `NOTARY_PROFILE` with the profile name in your local shell. Do not put passwords, keys or tokens in this repository.

```bash
# This command submits the signed app and disk image to Apple.
bash scripts/build_macos.sh --notarize
build/mac-env/bin/python scripts/collect_sources.py
```

The notarization build signs the nested helper and main app with hardened runtime, submits both the app and DMG, staples tickets, and checks Gatekeeper. It emits the non-local DMG only after these steps succeed. Test the finished download on a separate Mac without developer tools.

The standalone helper includes `pymobiledevice3` under GPL-3.0-or-later. The original project files retain their MIT license. Distribute the combined helper with its notices, the version-matched project source archive (including Swift, Python, lockfile, and build scripts), and the upstream source ZIP produced by `collect_sources.py` from the frozen package inventory. The script checks each download against `uv.lock`. Keep corresponding source available wherever the binary is distributed. The website ships local fonts with their OFL licenses.

## Build and check

Use a clean checkout with no existing files in `dist/`. Set the version in `pyproject.toml` and run `uv lock` when preparing a new version. Do not include real usage data, plans, or device backups.

```bash
uv sync --locked --all-extras
uv run --no-sync pytest -q
uv build --no-sources
uv run --isolated --no-project --with dist/*.whl python -I scripts/check_wheel.py
(cd dist && shasum -a 256 *.whl *.tar.gz > SHA256SUMS && shasum -a 256 -c SHA256SUMS)
```

The smoke check uses a temporary home directory and the installed wheel, not the checkout. It runs the CLI demo and starts the MCP server over stdio. No real phone or permissions are needed. GitHub Actions repeats the checks on Linux with Python 3.11 and on macOS with Python 3.14, and builds the Mac app separately. A `vX.Y.Z` tag must match the wheel version. CI uploads the Python distributions, not a public release or a local DMG.

## Device acceptance

Before public distribution, use an authorized test iPhone with a separate backup. Record macOS, iOS, screen size, and driver versions. Do not use a primary phone for the first live test.

For the Mac app, launch from Applications, check the sample before granting permissions, and test analysis after granting Full Disk Access. Review a custom plan, disconnect the phone before confirmation to check the error path, and test Apply and Restore separately with approval. Verify Dock, pages, folders, widgets, and App Library before and after. Check that no folder moved into the rows reserved for widgets: the readback cannot detect that. Unplug the phone during a test write and confirm the app reports whether the layout changed. Record any differences before shipping. For the CLI:

1. Install with `uv tool install dist/*.whl`. Try `iphone-opt demo`, then `iphone-opt setup` with and without Full Disk Access. Confirm setup offers a plan even without a transport.
2. Check the selected stream and known apps with `iphone-opt analyze`. Save and inspect `iphone-opt plan --out layout.json`. Check the Dock, folders, widget suggestions, and excluded apps.
3. For each supported transport, run `iphone-opt doctor` and `iphone-opt apply --plan layout.json --mode <mode>`. Confirm the preview leaves the phone unchanged. Install the `lockdown` extra for USB/Wi-Fi testing.
4. With explicit approval, repeat the reviewed command with `--confirm`. Compare the Dock, folders, remaining widgets, and App Library with expectations. On Mirroring, check a pause/resume and complete manual stacking. Record any unsupported configurations.
5. Preview a Lockdown backup with `iphone-opt restore <backup-id>`. With separate approval, run `iphone-opt restore <backup-id> --confirm` and compare the restored layout with the original. Verify configured widgets and folders by hand.

## Distribution

After CI, notarization and device acceptance pass, publish the exact reviewed commit with a matching `vX.Y.Z` tag. Attach the Python distributions, `SHA256SUMS`, the **non-local** DMG, its `.sha256` file, and the upstream source ZIP to the same GitHub release. Do not wildcard all of `dist/macos/`. Include the tested device matrix and known limitations. Keep previous releases available for rollback.

For GitHub Pages, enable **Settings > Pages > GitHub Actions** once. Dispatch **Publish landing page** on `main` with `download=false` for the demo and a link to the command-line version. With `download=true`, the workflow downloads the matching public Mac release and requires a stapled ticket and Gatekeeper acceptance before enabling the direct download. The site makes no runtime GitHub API requests.

Users can verify `shasum -a 256 -c SHA256SUMS` in the download directory, then run `uv tool install ./iphone_optimizer-X.Y.Z-py3-none-any.whl`. For the optional driver, use `uv tool install "iphone-optimizer[lockdown] @ file:///absolute/path/to/iphone_optimizer-X.Y.Z-py3-none-any.whl"`. Restart the MCP client after updating. For rollback, reinstall the previous wheel with `uv tool install --reinstall <previous-wheel>`; changing package versions does not restore phone layouts.
