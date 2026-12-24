"""Backs the README's promise about what leaves the Mac."""

import re
from pathlib import Path

ROOT = Path(__file__).parent.parent
NETWORK = re.compile(r"URLSession|NWConnection|CFNetwork|\b(?:import|from)\s+(?:socket|ssl|http|urllib|requests|httpx|aiohttp|websockets)\b")


def test_only_the_icon_lookup_uses_the_network() -> None:
    files = [*(ROOT / "src").rglob("*.py"), *(ROOT / "macos").glob("*.swift")]
    assert [f.name for f in files if NETWORK.search(f.read_text())] == ["Catalog.swift"]
    catalog = (ROOT / "macos/Catalog.swift").read_text()
    assert re.findall(r"https?://[^/\"]+", catalog) == ["https://itunes.apple.com"]
