"""Check the app using only bundled code, an empty home and fictional data."""

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path


def check(app: Path, home: Path) -> None:
    contents = app / "Contents"
    engine = contents / "Helpers/OptimizerEngine.app/Contents/MacOS/OptimizerEngine"
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin", "LANG": "en_US.UTF-8"}
    subprocess.run([engine, "--check-driver"], check=True, cwd=home, env=env, timeout=30)

    def call(**payload):
        output = subprocess.check_output([engine], input=json.dumps(payload), text=True, cwd=home, env=env, timeout=20)
        return json.loads(output)

    sample = call(action="demo")["plan"]
    assert json.loads(sample)["device_id"] == "sample-data"
    assert "preview only" in call(action="apply", plan=sample, device="sample", confirmed=True)["error"]
    assert call(action="backups") == {"backups": []}
    assert not (home / ".iphone-optimizer").exists()
    for path in contents.rglob("*"):
        if path.is_symlink() or not path.is_file():
            continue
        if path.suffix not in (".so", ".dylib") and not os.access(path, os.X_OK):
            continue
        commands = subprocess.check_output(["otool", "-l", path], text=True)
        for minimum in re.findall(r"(?:minos|LC_VERSION_MIN_MACOSX\s+cmdsize \d+\s+version) (\d+)\.(\d+)", commands):
            if tuple(map(int, minimum)) > (15, 0):
                raise RuntimeError(f"{path.name} requires macOS {minimum}")
        links = subprocess.check_output(["otool", "-L", path], text=True).splitlines()[1:]
        for link in links:
            if not link.strip().startswith(("/System/", "/usr/lib/", "@")):
                raise RuntimeError(f"Non-portable dependency: {path.name} -> {link}")
    print("Bundled driver, demo, write protection, recovery and library checks passed.")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temp:
        check(Path(sys.argv[1]).resolve(), Path(temp))
