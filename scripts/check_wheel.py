"""Exercise both installed entry points in a disposable, empty home directory."""

import asyncio
import json
import os
import subprocess
import tempfile
from importlib.metadata import distribution
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def check(home: Path) -> None:
    env = {**os.environ, "HOME": str(home)}
    wheel = distribution("iphone-optimizer")
    # uv --with can put the wheel and the interpreter in different environments.
    cli = next(entry.locate().resolve() for entry in wheel.files or [] if entry.name == "iphone-opt")

    def invoke(*args: str) -> str:
        return subprocess.check_output([cli, *args], env=env, cwd=home, timeout=10, text=True)

    assert invoke("--version").strip() == f"iphone-opt {wheel.version}"
    plan = json.loads(invoke("demo", "--json"))
    assert plan["device_id"] == "sample-data" and len(plan["target_layout"]["dock"]) == 4
    config = json.loads(invoke("setup", "--client", "generic"))["mcpServers"]["iphone-optimizer"]
    assert Path(config["command"]) == cli.with_name("iphone-opt-mcp")
    params = StdioServerParameters(**config, env={"HOME": str(home)}, cwd=home)
    async with asyncio.timeout(20), stdio_client(params) as (reader, writer), ClientSession(reader, writer) as session:
        await session.initialize()
        tools = {tool.name: tool for tool in (await session.list_tools()).tools}
        assert {"doctor", "analyze_usage", "generate_plan", "apply_plan", "resume_run",
                "list_backups", "restore_backup", "audit_drift"} <= tools.keys()
        for name in ("apply_plan", "restore_backup"):
            assert tools[name].inputSchema["properties"]["confirm"]["default"] is False
        assert not (await session.call_tool("list_backups", {})).isError
    assert not (home / ".iphone-optimizer").exists()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        asyncio.run(check(Path(directory)))
    print("Installed CLI and MCP smoke checks passed.")
