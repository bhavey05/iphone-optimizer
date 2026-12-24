import os
from pathlib import Path

from PyInstaller.utils.hooks import copy_metadata

version = os.environ["APP_VERSION"]
identity = os.environ.get("SIGN_IDENTITY") or None
metadata = Path(os.environ["ENGINE_METADATA"])
analysis = Analysis(
    [str(Path(SPECPATH) / "helper.py")],
    datas=[(str(metadata), f"iphone_optimizer-{version}.dist-info"), *copy_metadata("pymobiledevice3", recursive=True)],
    excludes=["IPython", "pytest", "PIL", "tkinter"],
)
archive = PYZ(analysis.pure)
exe = EXE(
    archive, analysis.scripts, [], exclude_binaries=True,
    name="OptimizerEngine", console=False, codesign_identity=identity,
)
files = COLLECT(exe, analysis.binaries, analysis.datas, name="OptimizerEngine")
app = BUNDLE(
    files, name="OptimizerEngine.app", bundle_identifier="com.bhaveyjain.iphoneoptimizer.engine",
    info_plist={"LSUIElement": True, "CFBundleShortVersionString": version, "CFBundleVersion": version},
)
