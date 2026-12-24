"""PyInstaller entry point. Import optional device modules during the offline packaging check."""

import asyncio
import importlib
import json
import sys

from iphone_optimizer.desktop import respond


if __name__ == "__main__":
    if sys.argv[1:] == ["--check-driver"]:
        for module in ("lockdown", "remote.userspace_tunnel", "services.installation_proxy", "services.springboard"):
            importlib.import_module("pymobiledevice3." + module)
        print("Device driver loaded")
    else:
        print(json.dumps(asyncio.run(respond())))
