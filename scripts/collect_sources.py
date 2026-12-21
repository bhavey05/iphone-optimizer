"""Prepare the source companion for the third-party packages shipped in the Mac helper."""

import hashlib
import json
import subprocess
import tomllib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "dist/macos"
VERSION = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]


def fetch(source: dict) -> tuple[str, bytes]:
    data = subprocess.check_output([
        "curl", "--proto", "=https", "-fsSL", "--max-time", "90", "--retry", "2", source["url"],
    ])
    if "sha256:" + hashlib.sha256(data).hexdigest() != source["hash"]:
        raise ValueError(f"Source checksum failed: {source['url']}")
    return source["url"].rsplit("/", 1)[-1], data


def collect() -> None:
    manifest = OUT / f"upstream-{VERSION}.json"
    sources = json.loads(manifest.read_text())
    locked = tomllib.loads((ROOT / "uv.lock").read_text())["package"]
    if "pymobiledevice3" not in sources or any(
        not any(p["name"] == name and p.get("sdist") == source for p in locked)
        for name, source in sources.items()
    ):
        raise ValueError("Build the Mac app from this lockfile before preparing sources.")
    archive = OUT / f"iPhone-Optimizer-{VERSION}-upstream-sources.zip"
    partial = archive.with_suffix(".part")
    with ThreadPoolExecutor(max_workers=6) as pool, ZipFile(partial, "w") as bundle:
        bundle.write(manifest, manifest.name)
        for filename, data in pool.map(fetch, sources.values()):
            bundle.writestr(filename, data)
    partial.replace(archive)
    print(f"Verified {len(sources)} source distributions in {archive.name}")


if __name__ == "__main__":
    collect()
