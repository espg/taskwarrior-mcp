"""Thin wrapper around the `task` binary for one synced replica.

The replica lives in TW_DATA_DIR. On first use the directory is created, a
taskrc is written from environment variables plus shared.taskrc, and
`task sync` pulls the current state from the sync target. Every read syncs
first (throttled) and every write syncs afterwards, so the replica is only
ever a cache of the bucket.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

SHARED_RC = Path(__file__).with_name("shared.taskrc")


class TaskError(RuntimeError):
    pass


def _env(name: str, default: str | None = None) -> str | None:
    v = os.environ.get(name)
    return v if v not in (None, "") else default


class Taskwarrior:
    def __init__(self, data_dir: str | None = None) -> None:
        self.data_dir = Path(data_dir or _env("TW_DATA_DIR", "/tmp/taskwarrior-mcp")).expanduser()
        self.task_bin = _env("TW_TASK_BIN", "task")
        self.rc_path = self.data_dir / "taskrc"
        self.sync_min_interval = float(_env("TW_SYNC_MIN_INTERVAL", "10"))
        self._last_sync = 0.0
        self._lock = threading.RLock()
        self._ready = False

    # ----- setup -----------------------------------------------------------------
    def _sync_lines(self) -> list[str]:
        secret = _env("TW_SYNC_ENCRYPTION_SECRET")
        if not secret:
            raise TaskError("TW_SYNC_ENCRYPTION_SECRET is not set")
        lines = [f"sync.encryption_secret={secret}"]
        local_dir = _env("TW_SYNC_LOCAL_DIR")
        bucket = _env("TW_SYNC_BUCKET")
        if local_dir:  # tests and offline use
            lines.append(f"sync.local.server_dir={local_dir}")
        elif bucket:
            lines.append(f"sync.aws.bucket={bucket}")
            lines.append(f"sync.aws.region={_env('TW_SYNC_REGION', 'us-west-1')}")
            key, sec = _env("TW_SYNC_AWS_ACCESS_KEY_ID"), _env("TW_SYNC_AWS_SECRET_ACCESS_KEY")
            if key and sec:
                lines += [f"sync.aws.access_key_id={key}", f"sync.aws.secret_access_key={sec}"]
            else:
                # Lambda / EC2: the execution role supplies credentials.
                lines.append("sync.aws.default_credentials=true")
        else:
            raise TaskError("Set TW_SYNC_BUCKET (S3) or TW_SYNC_LOCAL_DIR (local)")
        return lines

    def ensure_ready(self) -> None:
        with self._lock:
            if self._ready:
                return
            self.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            (self.data_dir / "data").mkdir(exist_ok=True, mode=0o700)
            base = [
                f"data.location={self.data_dir / 'data'}",
                "hooks=0",
                "confirmation=0",
                "verbose=nothing",
                "json.array=1",
                "detection=0",
                f"defaultwidth={_env('TW_REPORT_WIDTH', '110')}",
                "news.version=99.0.0",
                # The Mac generates recurring instances; a second replica doing it
                # too would create duplicates.
                "recurrence=0",
                "color=0",
            ]
            text = "\n".join(base + self._sync_lines()) + "\n\n" + SHARED_RC.read_text()
            self.rc_path.write_text(text)
            # 3.6 includes default.theme from its rc dir; an empty one beside taskrc covers images without it
            (self.data_dir / 'default.theme').touch()
            self.rc_path.chmod(0o600)
            self._ready = True
            self.sync(force=True)

    # ----- running task ----------------------------------------------------------
    def run(self, *args: str, timeout: float = 60, check: bool = True) -> str:
        self.ensure_ready()
        env = {**os.environ, "TASKRC": str(self.rc_path), "TASKDATA": str(self.data_dir / "data"), "TERM": "dumb"}
        # Taskwarrior segfaults when HOME is unset (Lambda runs as a user with no home).
        env.setdefault("HOME", str(self.data_dir))
        cmd = [self.task_bin, *args]
        with self._lock:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
        if check and p.returncode != 0:
            msg = (p.stderr or p.stdout).strip() or f"exit {p.returncode}"
            raise TaskError(f"task {' '.join(shlex.quote(a) for a in args)}: {msg}")
        return p.stdout

    def sync(self, force: bool = False) -> str:
        with self._lock:
            now = time.monotonic()
            if not force and now - self._last_sync < self.sync_min_interval:
                return "sync skipped (recent)"
            out = self.run("sync", timeout=120)
            self._last_sync = time.monotonic()
            return out.strip() or "synced"

    # ----- reads -----------------------------------------------------------------
    def export(self, filter_: str = "status:pending", limit: int | None = None) -> list[dict[str, Any]]:
        self.sync()
        args = shlex.split(filter_) if filter_ else []
        out = self.run(*args, "export")
        tasks = json.loads(out or "[]")
        tasks.sort(key=lambda t: -float(t.get("urgency", 0)))
        return tasks[:limit] if limit else tasks

    def report(self, name: str, filter_: str = "") -> str:
        self.sync()
        args = shlex.split(filter_) if filter_ else []
        return self.run(*args, name, check=False).rstrip() or "(no matching tasks)"

    # ----- writes ----------------------------------------------------------------
    def _write(self, *args: str) -> str:
        self.sync()  # merge first so ids line up with what the caller saw
        out = self.run(*args)
        self.sync(force=True)
        return out.strip()

    def add(self, description: str, attrs: dict[str, str] | None = None, tags: list[str] | None = None) -> dict[str, Any]:
        words = [f"{k}:{v}" for k, v in (attrs or {}).items() if v not in (None, "")]
        words += [f"+{t.lstrip('+')}" for t in (tags or [])]
        self._write("add", description, *words)
        new = self.export("+LATEST", limit=1)
        return new[0] if new else {"description": description}

    def modify(self, ids: str, mods: list[str]) -> str:
        return self._write(*shlex.split(ids), "modify", *mods)

    def done(self, ids: str) -> str:
        return self._write(*shlex.split(ids), "done")

    def delete(self, ids: str) -> str:
        return self._write(*shlex.split(ids), "delete")

    def annotate(self, ids: str, text: str) -> str:
        return self._write(*shlex.split(ids), "annotate", text)

    def start(self, ids: str) -> str:
        return self._write(*shlex.split(ids), "start")

    def stop(self, ids: str) -> str:
        return self._write(*shlex.split(ids), "stop")
