#!/bin/bash
# Build and install a test app that keeps its macOS permissions between rebuilds.
# An ad hoc signature changes on every build, so macOS would ask for Full Disk Access again.
set -euo pipefail
cd "$(dirname "$0")/.."
bash scripts/build_macos.sh --local
name="iPhone Optimizer Development"
store="$PWD/build/dev-signing"
keychain="$store/dev.keychain-db"
if [[ ! -f $keychain ]]; then
    mkdir -p "$store" && chmod 700 "$store"
    /usr/bin/openssl rand -hex 16 > "$store/password"
    /usr/bin/openssl req -x509 -newkey rsa:2048 -nodes -days 3650 -subj "/CN=$name" \
        -addext keyUsage=critical,digitalSignature -addext extendedKeyUsage=critical,codeSigning \
        -keyout "$store/key.pem" -out "$store/cert.pem" 2>/dev/null
    /usr/bin/openssl pkcs12 -export -inkey "$store/key.pem" -in "$store/cert.pem" \
        -out "$store/dev.p12" -passout "file:$store/password"
    security create-keychain -p "$(cat "$store/password")" "$keychain"
    security import "$store/dev.p12" -k "$keychain" -P "$(cat "$store/password")" -T /usr/bin/codesign >/dev/null
    security set-key-partition-list -S apple-tool:,apple: -s -k "$(cat "$store/password")" "$keychain" >/dev/null
    rm "$store/key.pem" "$store/dev.p12"
fi
security unlock-keychain -p "$(cat "$store/password")" "$keychain"
# codesign only looks in listed keychains, so list this one until the script ends.
listed=()
while IFS= read -r line; do listed+=("$(sed 's/^ *"//; s/"$//' <<< "$line")"); done < <(security list-keychains -d user)
trap 'security list-keychains -d user -s "${listed[@]}"' EXIT
security list-keychains -d user -s "${listed[@]}" "$keychain"
app="$(ls -td build/mac.*/volume/*.app | head -1)"
hash=$(/usr/bin/openssl x509 -in "$store/cert.pem" -noout -fingerprint -sha1 | cut -d= -f2 | tr -d :)
for bundle in "$app/Contents/Helpers/OptimizerEngine.app" "$app"; do
    codesign --force --sign "$hash" --keychain "$keychain" "$bundle"
done
codesign --verify --strict --deep "$app"
target="${1:-/Applications}/iPhone Optimizer.app"
rm -rf "$target"
ditto "$app" "$target"
codesign -d -r- "$target" 2>&1 | tail -1
