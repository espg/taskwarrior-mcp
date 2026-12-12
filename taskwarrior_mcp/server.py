"""MCP server definition: tools over the Taskwarrior replica, plus the ASGI app."""

from __future__ import annotations

import os
from typing import Annotated, Any
from urllib.parse import urlparse

from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import AnyHttpUrl, Field
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from .auth import SCOPE, SingleUserProvider, store_from_env
from .timew import Timewarrior
from .tw import Taskwarrior

REPORTS = {
    "next", "list", "all", "completed", "in", "waiting", "blocked", "ready", "overdue",
    "burndown.daily", "burndown.weekly", "burndown.monthly",
    "summary", "projects", "tags", "history.monthly", "history.weekly", "ghistory.monthly",
    "calendar", "timesheet", "stats", "contexts",
}

INSTRUCTIONS = """Taskwarrior task manager for one person, synced with their Mac.
Filters use Taskwarrior syntax: `status:pending project:Home +tag due.before:eow`.
Ids are the numeric ids shown by tw_list / tw_report and are only stable between
syncs; prefer UUIDs (or `uuid:` prefixes) when acting on a task seen earlier.
Dates accept Taskwarrior forms: 2026-12-15, tomorrow, eow, monday, 3d.
Custom attributes on this instance: priority (H/M/L), brainpower (H/M/L),
estimate (number), reviewed (date). Tags double as GTD contexts
(job, home, admin, write, code, read, social, train).
Time tracking (Timewarrior) is read-only here: tw_time_summary and tw_time_tags
report what the Mac tracked; starting and stopping tasks records time on the Mac only.
"""


def _tw() -> Taskwarrior:
    global _TW
    try:
        return _TW
    except NameError:
        _TW = Taskwarrior()
        return _TW


def _timew() -> Timewarrior:
    global _TIMEW
    try:
        return _TIMEW
    except NameError:
        _TIMEW = Timewarrior()
        return _TIMEW


def build_server() -> MCPServer:
    public_url = os.environ.get("MCP_PUBLIC_URL")
    pw_hash = os.environ.get("MCP_LOGIN_PASSWORD_HASH")
    auth_settings = None
    provider = None
    if public_url and pw_hash:
        provider = SingleUserProvider(public_url, pw_hash, store_from_env())
        auth_settings = AuthSettings(
            issuer_url=AnyHttpUrl(public_url),
            resource_server_url=AnyHttpUrl(public_url.rstrip("/") + "/mcp"),
            client_registration_options=ClientRegistrationOptions(
                enabled=True, valid_scopes=[SCOPE], default_scopes=[SCOPE]
            ),
            revocation_options=RevocationOptions(enabled=True),
            required_scopes=[SCOPE],
        )
    elif public_url or pw_hash:
        raise SystemExit("Set both MCP_PUBLIC_URL and MCP_LOGIN_PASSWORD_HASH, or neither (no auth, local only)")
    if provider is None and os.environ.get("MCP_REQUIRE_AUTH"):
        # Deployed but not yet told its public URL: never serve unauthenticated.
        raise SystemExit("MCP_REQUIRE_AUTH is set but MCP_PUBLIC_URL is empty; refusing to start without OAuth")

    server = MCPServer(
        name="taskwarrior",
        title="Taskwarrior",
        instructions=INSTRUCTIONS,
        auth_server_provider=provider,
        auth=auth_settings,
    )

    if provider is not None:
        server.custom_route("/login", methods=["GET"])(provider.login_page)
        server.custom_route("/login", methods=["POST"])(provider.login_submit)

    @server.custom_route("/health", methods=["GET"])
    async def health(_: Request) -> Response:
        return JSONResponse({"ok": True})

    # ----- tools ------------------------------------------------------------------
    @server.tool()
    def tw_list(
        filter: Annotated[str, Field(description="Taskwarrior filter, e.g. 'status:pending +job' or 'due.before:eow'")] = "status:pending",
        limit: Annotated[int, Field(ge=1, le=500, description="Max tasks to return, most urgent first")] = 50,
    ) -> list[dict[str, Any]]:
        """List tasks as JSON objects (uuid, id, description, project, tags, due, urgency, ...)."""
        return _tw().export(filter, limit)

    @server.tool()
    def tw_report(
        report: Annotated[str, Field(description=f"Report name, one of: {', '.join(sorted(REPORTS))}")] = "next",
        filter: Annotated[str, Field(description="Optional Taskwarrior filter applied before the report")] = "",
    ) -> str:
        """Run a Taskwarrior text report, e.g. burndown.weekly, summary, projects, next."""
        if report not in REPORTS:
            raise ValueError(f"unknown report {report!r}; choose from {sorted(REPORTS)}")
        return _tw().report(report, filter)

    @server.tool()
    def tw_add(
        description: Annotated[str, Field(description="Task text")],
        project: Annotated[str | None, Field(description="Project, dotted for hierarchy, e.g. asp.tracker")] = None,
        tags: Annotated[list[str] | None, Field(description="Tags without '+', e.g. ['job','admin']")] = None,
        due: Annotated[str | None, Field(description="Due date, Taskwarrior date syntax")] = None,
        scheduled: Annotated[str | None, Field(description="Date the task becomes actionable")] = None,
        wait: Annotated[str | None, Field(description="Hide the task until this date")] = None,
        priority: Annotated[str | None, Field(description="H, M or L")] = None,
        brainpower: Annotated[str | None, Field(description="H, M or L: focus the task needs")] = None,
        estimate: Annotated[float | None, Field(description="Estimated hours")] = None,
        depends: Annotated[str | None, Field(description="Comma-separated ids or uuids this task depends on")] = None,
    ) -> dict[str, Any]:
        """Add a task and return it as JSON."""
        attrs = {
            "project": project, "due": due, "scheduled": scheduled, "wait": wait, "priority": priority,
            "brainpower": brainpower, "estimate": str(estimate) if estimate is not None else None, "depends": depends,
        }
        return _tw().add(description, {k: v for k, v in attrs.items() if v}, tags)

    @server.tool()
    def tw_modify(
        tasks: Annotated[str, Field(description="Id(s) or uuid(s), space or comma separated, e.g. '12 15' or a uuid")],
        modifications: Annotated[list[str], Field(description="Taskwarrior modification words, e.g. ['due:friday', 'project:Home', '+urgent', '-waiting', 'priority:']")],
    ) -> str:
        """Change attributes of one or more tasks. Use 'attr:' with no value to clear it."""
        return _tw().modify(tasks, modifications) or "modified"

    @server.tool()
    def tw_done(tasks: Annotated[str, Field(description="Id(s) or uuid(s) to complete")]) -> str:
        """Mark tasks completed."""
        return _tw().done(tasks) or "completed"

    @server.tool()
    def tw_delete(tasks: Annotated[str, Field(description="Id(s) or uuid(s) to delete")]) -> str:
        """Delete tasks (recoverable with undo on the Mac; prefer tw_done for finished work)."""
        return _tw().delete(tasks) or "deleted"

    @server.tool()
    def tw_annotate(
        tasks: Annotated[str, Field(description="Id(s) or uuid(s)")],
        text: Annotated[str, Field(description="Annotation text")],
    ) -> str:
        """Attach a timestamped note to tasks."""
        return _tw().annotate(tasks, text) or "annotated"

    @server.tool()
    def tw_start(tasks: Annotated[str, Field(description="Id or uuid")]) -> str:
        """Mark a task active (started). Timewarrior tracking only happens on the Mac."""
        return _tw().start(tasks) or "started"

    @server.tool()
    def tw_stop(tasks: Annotated[str, Field(description="Id or uuid")]) -> str:
        """Stop an active task."""
        return _tw().stop(tasks) or "stopped"

    @server.tool()
    def tw_sync() -> str:
        """Force a sync with the shared store now (reads and writes already sync automatically)."""
        return _tw().sync(force=True)

    @server.tool()
    def tw_time_summary(
        range: Annotated[str, Field(description="Timewarrior range: a hint like :day, :week, :lastweek, :month, :quarter, :year, or 'YYYY-MM-DD - YYYY-MM-DD'")] = ":week",
        tags: Annotated[list[str] | None, Field(description="Only intervals carrying all of these tags")] = None,
    ) -> str:
        """Timewarrior summary of tracked time (intervals with ids, tags, start, end, totals). Read-only."""
        return _timew().summary(range, tags)

    @server.tool()
    def tw_time_tags(
        range: Annotated[str, Field(description="Optional Timewarrior range to limit the tags to, e.g. :month")] = "",
    ) -> str:
        """Tags used in tracked time, optionally within a range. Read-only."""
        return _timew().tags(range)

    @server.resource("taskwarrior://burndown/weekly", mime_type="text/plain")
    def burndown_weekly() -> str:
        """Weekly burndown chart."""
        return _tw().report("burndown.weekly")

    return server


def build_app():
    server = build_server()
    public_url = os.environ.get("MCP_PUBLIC_URL")
    allowed = [h for h in os.environ.get("MCP_ALLOWED_HOSTS", "").split(",") if h]
    allowed += ["localhost:*", "127.0.0.1:*"]
    if public_url:
        allowed.append(urlparse(public_url).netloc)
    security = TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=allowed)
    return server.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,   # Lambda: any instance can serve any request
        json_response=True,    # plain JSON replies, no SSE stream to keep open
        transport_security=security,
        host="0.0.0.0",
    )


app = None


def lambda_app():
    """Module-level ASGI app for servers that import `taskwarrior_mcp.server:app`."""
    global app
    if app is None:
        app = build_app()
    return app
