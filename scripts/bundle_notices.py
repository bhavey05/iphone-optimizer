"""Include notices and locked upstream source locations for the frozen helper."""

import ast
import json
import re
import sys
import sysconfig
import tomllib
from importlib.metadata import distributions
from pathlib import Path


def main(toc: Path, resources: Path) -> None:
    files = {
        Path(row[1]) for group in ast.literal_eval(toc.read_text()) if isinstance(group, list)
        for row in group if isinstance(row, tuple) and len(row) == 3 and isinstance(row[1], str)
    }
    lock = tomllib.loads(Path("uv.lock").read_text())
    upstream = {(p["name"], p["version"]): p["sdist"] for p in lock["package"] if "sdist" in p}
    notices = [
        Path("LICENSE").read_text(),
        "The bundled OptimizerEngine includes pymobiledevice3. The combined helper is distributed "
        "under GPL-3.0-or-later. See the accompanying source distribution, upstream sources "
        "and build instructions in RELEASING.md. The original project code remains MIT licensed.",
        f"CPython {sys.version.split()[0]}", (Path(sysconfig.get_path("stdlib")) / "LICENSE.txt").read_text(),
    ]
    sources = {}
    for package in sorted(distributions(), key=lambda d: d.name.lower()):
        name = re.sub(r"[-_.]+", "-", package.name).lower()
        paths = package.files or []
        if name == "iphone-optimizer" or not any(Path(p.locate()) in files for p in paths):
            continue
        sources[name] = upstream[name, package.version]
        notices.append(f"{package.name} {package.version}")
        for path in paths:
            if path.name.upper().startswith(("LICENSE", "COPYING", "NOTICE")):
                notices.append(path.read_text(encoding="utf-8"))
    if "pymobiledevice3" not in sources:
        raise RuntimeError("Unable to locate frozen driver license")
    (resources / "Third Party Notices.txt").write_text("\n\n".join(notices))
    (resources / "Sources.json").write_text(json.dumps(sources, indent=2))


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]))
