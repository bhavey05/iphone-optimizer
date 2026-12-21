#!/bin/bash
# Run from the checkout. Only --notarize uploads the signed app and disk image to Apple.
set -euo pipefail
cd "$(dirname "$0")/.."
arch=$(uname -m)
[[ $(uname -s) == Darwin && $arch == arm64 ]] || { echo "Build on an Apple silicon Mac." >&2; exit 1; }
sign=(-s -)
variant="-local"
unset SIGN_IDENTITY
case "${1:---local}" in
    --local) ;;
    --notarize)
        : "${DEVELOPER_ID_APPLICATION:?Set the Developer ID Application identity}"
        : "${NOTARY_PROFILE:?Set the notarytool Keychain profile name}"
        [[ "$DEVELOPER_ID_APPLICATION" == "Developer ID Application: "* ]] || exit 1
        export SIGN_IDENTITY="$DEVELOPER_ID_APPLICATION"
        sign=(-s "$SIGN_IDENTITY" --timestamp --options runtime)
        variant=""
        ;;
    *) echo "Usage: bash scripts/build_macos.sh [--local|--notarize]" >&2; exit 2 ;;
esac

mkdir -p build dist/macos
stage=$(mktemp -d "$PWD/build/mac.XXXXXX")
export UV_PYTHON_INSTALL_DIR="$PWD/build/python"
export UV_PROJECT_ENVIRONMENT="$PWD/build/mac-env"
# Avoid bundling a Homebrew Python built for the host's newer macOS version.
uvx --from uv==0.14.0 uv python install --no-bin 3.13.18
uv sync --locked --extra lockdown --group desktop --python "$UV_PYTHON_INSTALL_DIR/cpython-3.13.18-macos-aarch64-none/bin/python3.13" --quiet
python="$UV_PROJECT_ENVIRONMENT/bin/python"
export APP_VERSION
APP_VERSION=$("$python" -c 'from iphone_optimizer import __version__; print(__version__)')
export ENGINE_METADATA="$stage/METADATA"
printf 'Metadata-Version: 2.1\nName: iphone-optimizer\nVersion: %s\n' "$APP_VERSION" > "$ENGINE_METADATA"

volume="$stage/volume"
app="$volume/iPhone Optimizer.app"
contents="$app/Contents"
mkdir -p "$contents"/{MacOS,Helpers,Resources}
sed "s/>VERSION</>$APP_VERSION</g" macos/Info.plist > "$contents/Info.plist"
plutil -lint "$contents/Info.plist"
"$python" macos/art.py "$contents/Resources"
swiftc -O -parse-as-library -target arm64-apple-macosx14.0 macos/*.swift -o "$contents/MacOS/iPhone Optimizer"
"$python" -m PyInstaller --log-level WARN --distpath "$stage/frozen" --workpath "$stage/work" macos/OptimizerEngine.spec
ditto "$stage/frozen/OptimizerEngine.app" "$contents/Helpers/OptimizerEngine.app"
"$python" scripts/bundle_notices.py "$stage/work/OptimizerEngine/Analysis-00.toc" "$contents/Resources"
cp "$contents/Resources/Sources.json" "dist/macos/upstream-$APP_VERSION.json"
codesign --force "${sign[@]}" "$app"
codesign --verify --strict --deep "$app"
"$python" scripts/check_mac.py "$app"

notarize() {
    xcrun notarytool submit "$1" --keychain-profile "$NOTARY_PROFILE" --wait
    xcrun stapler staple "$2"
    xcrun stapler validate "$2"
}

if [[ -z $variant ]]; then
    ditto -c -k --keepParent "$app" "$stage/app.zip"
    notarize "$stage/app.zip" "$app"
    spctl -a -t exec -vv "$app"
fi
ln -s /Applications "$volume/Applications"
name="iPhone-Optimizer-$APP_VERSION-$arch$variant.dmg"
hdiutil create -volname "iPhone Optimizer" -fs HFS+ -srcfolder "$volume" -format UDZO "$stage/$name"
if [[ -z $variant ]]; then
    codesign --sign "$SIGN_IDENTITY" --timestamp "$stage/$name"
    notarize "$stage/$name" "$stage/$name"
    spctl -a -t open --context context:primary-signature -vv "$stage/$name"
fi
hdiutil verify "$stage/$name"
cp "$stage/$name" "dist/macos/$name"
(cd dist/macos && shasum -a 256 "$name" > "$name.sha256")
printf 'App: %s\nDisk image: %s/dist/macos/%s\n' "$app" "$PWD" "$name"
