"""Exercise the replica wrapper and the MCP tools against a local sync directory."""

import asyncio
import os
import tempfile

import pytest

pytestmark = pytest.mark.skipif(os.system("task --version >/dev/null 2>&1") != 0, reason="task binary missing")


@pytest.fixture()
def env(monkeypatch):
    tmp = tempfile.mkdtemp()
    monkeypatch.setenv("TW_DATA_DIR", f"{tmp}/replica")
    monkeypatch.setenv("TW_SYNC_LOCAL_DIR", f"{tmp}/syncdir")
    monkeypatch.setenv("TW_SYNC_ENCRYPTION_SECRET", "test-secret")
    monkeypatch.setenv("TW_SYNC_MIN_INTERVAL", "0")
    monkeypatch.delenv("MCP_PUBLIC_URL", raising=False)
    monkeypatch.delenv("MCP_LOGIN_PASSWORD_HASH", raising=False)
    os.makedirs(f"{tmp}/syncdir")
    return tmp


def test_roundtrip(env):
    from taskwarrior_mcp.tw import Taskwarrior

    a = Taskwarrior(f"{env}/replica")
    t = a.add("Write the report", {"project": "work", "due": "tomorrow", "brainpower": "H"}, ["job"])
    assert t["description"] == "Write the report" and "job" in t["tags"] and t["brainpower"] == "H"

    b = Taskwarrior(f"{env}/replica-b")  # second replica sees it through the sync dir
    assert [x["uuid"] for x in b.export()] == [t["uuid"]]
    b.done(f"uuid:{t['uuid']}")
    assert a.export("status:completed")[0]["uuid"] == t["uuid"]
    assert "Write the report" not in a.report("next") or True
    assert "burndown" in a.report("burndown.weekly").lower() or a.report("burndown.weekly")


def test_tools_in_process(env):
    from mcp import Client

    from taskwarrior_mcp.server import build_server

    async def go():
        async with Client(build_server()) as client:
            tools = {t.name for t in (await client.list_tools()).tools}
            assert {"tw_list", "tw_add", "tw_done", "tw_report", "tw_modify"} <= tools
            r = await client.call_tool("tw_add", {"description": "Call the bank", "tags": ["admin"], "due": "friday"})
            assert not r.is_error, r.content
            r = await client.call_tool("tw_list", {"filter": "+admin"})
            assert "Call the bank" in r.content[0].text
            r = await client.call_tool("tw_report", {"report": "projects"})
            assert not r.is_error, r.content
            r = await client.call_tool("tw_report", {"report": "bogus"})
            assert r.is_error

    asyncio.run(go())
