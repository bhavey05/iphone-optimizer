"""Stage a static site with a local test download or a notarized GitHub release."""

import argparse
import hashlib
import html
import json
import re
import shutil
import subprocess
import tempfile
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
VERSION = PROJECT["version"]


def public_asset() -> tuple[str, int]:
    release = json.loads(subprocess.check_output([
        "gh", "release", "view", f"v{VERSION}", "--json", "assets,isDraft,isPrerelease",
    ], cwd=ROOT))
    if release["isDraft"] or release["isPrerelease"]:
        raise ValueError("Only a published, non-preview Mac release can be linked.")
    name = f"iPhone-Optimizer-{VERSION}-arm64.dmg"
    asset = next((a for a in release["assets"] if a["name"] == name), None)
    if not asset:
        raise ValueError(f"Missing signed asset {name}")
    with tempfile.TemporaryDirectory() as folder:
        subprocess.run(["gh", "release", "download", f"v{VERSION}", "-p", name, "-D", folder], cwd=ROOT, check=True)
        path = Path(folder) / name
        subprocess.run(["xcrun", "stapler", "validate", path], check=True)
        subprocess.run(["spctl", "-a", "-t", "open", "--context", "context:primary-signature", path], check=True)
    return asset["url"], asset["size"]


def stage(local: bool) -> None:
    if local:
        dmg = ROOT / "dist" / "macos" / f"iPhone-Optimizer-{VERSION}-arm64-local.dmg"
        if hashlib.sha256(dmg.read_bytes()).hexdigest() != Path(f"{dmg}.sha256").read_text().split()[0]:
            raise ValueError("The local disk image does not match its checksum.")
        url, size = dmg.name, dmg.stat().st_size
    else:
        url, size = public_asset()
    destination = ROOT / "build" / ("site-local" if local else "site-public")
    shutil.copytree(ROOT / "site", destination, dirs_exist_ok=True)
    if local:
        shutil.copyfile(dmg, destination / dmg.name)
    elif any(destination.rglob("*.dmg")):
        raise ValueError("Public site must link to the verified release, never host a local build.")
    page = destination / "index.html"
    content = page.read_text()
    status = f"{size / 1024**2:.0f} MB" + (" &middot; Local test build, not notarized" if local else f" &middot; v{VERSION}")
    content = content.replace(
        f'data-download href="{PROJECT["urls"]["Repository"]}#try-the-cli"',
        f'data-download download href="{html.escape(url, quote=True)}"',
    ).replace('#github"/></svg><span>Try it in Terminal', '#apple"/></svg><span>Download for Mac').replace("Mac app coming soon", status)
    content = re.sub(r"<span data-prerelease>.*?</span>", "", content)
    if "data-download download" not in content or "Download for Mac" not in content or status not in content:
        raise ValueError("Missing download link")
    page.write_text(content)
    print(f"Website ready: {destination}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--local", action="store_true")
    mode.add_argument("--release", action="store_true")
    stage(parser.parse_args().local)
