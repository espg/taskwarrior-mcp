"""Timewarrior reports over a local mirror directory (TW_TIME_LOCAL_DIR)."""

import asyncio
import os
import tempfile

import pytest

pytestmark = pytest.mark.skipif(
    os.system("task --version >/dev/null 2>&1") != 0 or os.system("timew --version >/dev/null 2>&1") != 0,
    reason="task or timew binary missing",
)

DATA = """inc 20260708T174833Z - 20260708T223135Z # code mcp
inc 20260708T230229Z - 20260708T234712Z # code mcp
inc 20260713T160210Z - 20260713T181040Z # admin invoice
"""


@pytest.fixture()
def env(monkeypatch):
    tmp = tempfile.mkdtemp()
    os.makedirs(f"{tmp}/syncdir")
    os.makedirs(f"{tmp}/timedata")
    with open(f"{tmp}/timedata/2026-07.data", "w") as f:
        f.write(DATA)
    monkeypatch.setenv("TW_DATA_DIR", f"{tmp}/replica")
    monkeypatch.setenv("TW_SYNC_LOCAL_DIR", f"{tmp}/syncdir")
    monkeypatch.setenv("TW_SYNC_ENCRYPTION_SECRET", "test-secret")
    monkeypatch.setenv("TW_SYNC_MIN_INTERVAL", "0")
    monkeypatch.setenv("TW_TIME_LOCAL_DIR", f"{tmp}/timedata")
    monkeypatch.setenv("TZ", "UTC")
    monkeypatch.delenv("MCP_PUBLIC_URL", raising=False)
    monkeypatch.delenv("MCP_LOGIN_PASSWORD_HASH", raising=False)
    return tmp


def test_summary_and_tags(env):
    from taskwarrior_mcp.timew import Timewarrior

    t = Timewarrior(f"{env}/replica")
    out = t.summary("2026-07-01 - 2026-08-01")
    assert "@1" in out and "code, mcp" in out and "admin, invoice" in out
    assert "7:36:15" in out  # 4:43:02 + 0:44:43 + 2:08:30
    only = t.summary("2026-07-01 - 2026-08-01", ["admin"])
    assert "invoice" in only and "mcp" not in only
    assert "no tracked time" in t.summary("2020-01-01 - 2020-01-02").lower() or "No filtered data" in t.summary("2020-01-01 - 2020-01-02")
    tags = t.tags("2026-07-01 - 2026-08-01")
    assert "admin" in tags and "mcp" in tags

    # The mirror follows the source: a removed month disappears, a new one appears.
    os.remove(f"{env}/timedata/2026-07.data")
    with open(f"{env}/timedata/2026-08.data", "w") as f:
        f.write("inc 20260801T100000Z - 20260801T110000Z # read\n")
    assert "mcp" not in t.summary("2026-07-01 - 2026-09-01")
    assert "read" in t.summary("2026-07-01 - 2026-09-01")
    assert not os.path.exists(f"{env}/replica/timewarrior/data/2026-07.data")


def test_tools_in_process(env):
    from mcp import Client

    from taskwarrior_mcp.server import build_server

    async def go():
        async with Client(build_server()) as client:
            tools = {t.name for t in (await client.list_tools()).tools}
            assert {"tw_time_summary", "tw_time_tags"} <= tools
            assert not any(n.startswith("tw_time_") and n not in ("tw_time_summary", "tw_time_tags") for n in tools)
            r = await client.call_tool("tw_time_summary", {"range": "2026-07-01 - 2026-08-01", "tags": ["code"]})
            assert not r.is_error, r.content
            assert "mcp" in r.content[0].text and "invoice" not in r.content[0].text
            r = await client.call_tool("tw_time_tags", {})
            assert not r.is_error and "admin" in r.content[0].text
            # A command word smuggled into the range is just a tag filter, never an action.
            r = await client.call_tool("tw_time_summary", {"range": "start"})
            assert not r.is_error
            assert not os.path.exists(f"{env}/timedata/undo.data")

    asyncio.run(go())
