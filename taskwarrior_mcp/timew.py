"""Read-only Timewarrior reports over a mirror of the Mac's data files.

The Mac mirrors ~/.timewarrior/data/*.data to a prefix of the sync bucket
(see deploy/mac/timew-s3-sync.sh). Before each report this module pulls that
prefix into TW_DATA_DIR/timewarrior/data (throttled like Taskwarrior.sync) and
runs `timew` with TIMEWARRIORDB pointed there. Nothing here starts, stops or
tracks time: that stays on the Mac, where Taskwarrior's hook drives it.

Environment:
  TW_TIME_LOCAL_DIR   a directory of *.data files to mirror instead of S3 (tests)
  TW_TIME_BUCKET      bucket holding the mirror (default: TW_SYNC_BUCKET)
  TW_TIME_PREFIX      key prefix inside it (default: timewarrior/)
  TW_SYNC_REGION      bucket region (default us-west-1)
  TW_TIMEW_BIN        timew binary (default: timew)
  TW_SYNC_MIN_INTERVAL seconds between pulls (shared with Taskwarrior.sync)
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import threading
import time
from pathlib import Path

from .tw import _env


class TimewError(RuntimeError):
    pass


class Timewarrior:
    def __init__(self, data_dir: str | None = None) -> None:
        base = Path(data_dir or _env("TW_DATA_DIR", "/tmp/taskwarrior-mcp")).expanduser()
        self.db_dir = base / "timewarrior"
        self.data_dir = self.db_dir / "data"
        self.manifest = self.db_dir / "manifest.json"  # key -> etag of what was pulled
        self.timew_bin = _env("TW_TIMEW_BIN", "timew")
        self.sync_min_interval = float(_env("TW_SYNC_MIN_INTERVAL", "10"))
        self._last_pull = 0.0
        self._lock = threading.RLock()
        self._ready = False

    # ----- setup -----------------------------------------------------------------
    def ensure_ready(self) -> None:
        with self._lock:
            if self._ready:
                return
            self.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            (self.db_dir / "extensions").mkdir(exist_ok=True, mode=0o700)
            cfg = self.db_dir / "timewarrior.cfg"
            cfg.write_text("confirmation = no\ncolor = off\nverbose = yes\n")
            cfg.chmod(0o600)
            self._ready = True
            self.pull(force=True)

    # ----- mirror ----------------------------------------------------------------
    def pull(self, force: bool = False) -> str:
        """Bring data/ in line with the mirror; returns a one-line status."""
        with self._lock:
            self.ensure_ready()
            now = time.monotonic()
            if not force and now - self._last_pull < self.sync_min_interval:
                return "pull skipped (recent)"
            local = _env("TW_TIME_LOCAL_DIR")
            if local:
                status = self._pull_local(Path(local).expanduser())
            else:
                bucket = _env("TW_TIME_BUCKET") or _env("TW_SYNC_BUCKET")
                if not bucket:
                    raise TimewError("Set TW_TIME_BUCKET/TW_SYNC_BUCKET (S3) or TW_TIME_LOCAL_DIR (local)")
                status = self._pull_s3(bucket, _env("TW_TIME_PREFIX", "timewarrior/"))
            self._last_pull = time.monotonic()
            return status

    def _pull_local(self, src: Path) -> str:
        if not src.is_dir():
            raise TimewError(f"TW_TIME_LOCAL_DIR {src} is not a directory")
        wanted = {p.name for p in src.glob("*.data")}
        for p in self.data_dir.glob("*.data"):
            if p.name not in wanted:
                p.unlink()
        for name in wanted:
            shutil.copyfile(src / name, self.data_dir / name)
        return f"mirrored {len(wanted)} files from {src}"

    def _pull_s3(self, bucket: str, prefix: str) -> str:
        import boto3  # imported lazily so tests without AWS never touch it

        s3 = boto3.client("s3", region_name=_env("TW_SYNC_REGION", "us-west-1"))
        remote: dict[str, str] = {}
        for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
            for obj in page.get("Contents", []):
                name = obj["Key"][len(prefix):]
                if "/" not in name and name.endswith(".data"):
                    remote[name] = obj["ETag"]
        have: dict[str, str] = {}
        if self.manifest.exists():
            try:
                have = json.loads(self.manifest.read_text())
            except ValueError:
                have = {}
        changed = 0
        for p in self.data_dir.glob("*.data"):
            if p.name not in remote:
                p.unlink()
                changed += 1
        for name, etag in remote.items():
            if have.get(name) == etag and (self.data_dir / name).exists():
                continue
            s3.download_file(bucket, prefix + name, str(self.data_dir / name))
            changed += 1
        self.manifest.write_text(json.dumps(remote))
        return f"mirrored {len(remote)} files from s3://{bucket}/{prefix} ({changed} changed)"

    # ----- running timew ---------------------------------------------------------
    def run(self, *args: str, timeout: float = 60) -> str:
        self.ensure_ready()
        env = {**os.environ, "TIMEWARRIORDB": str(self.db_dir), "TERM": "dumb"}
        env.setdefault("HOME", str(self.db_dir))
        with self._lock:
            p = subprocess.run([self.timew_bin, *args], capture_output=True, text=True, timeout=timeout, env=env)
        if p.returncode != 0:
            msg = (p.stderr or p.stdout).strip() or f"exit {p.returncode}"
            raise TimewError(f"timew {' '.join(shlex.quote(a) for a in args)}: {msg}")
        return p.stdout

    @staticmethod
    def _words(range_: str, tags: list[str] | None) -> list[str]:
        words = shlex.split(range_) if range_ else []
        for t in tags or []:
            t = t.strip()
            if t:
                words.append(t)
        # The command word is fixed by the caller, so anything here is parsed by
        # timew as a range, a hint or a tag; it cannot become a different command.
        return words

    # ----- reads -----------------------------------------------------------------
    def summary(self, range_: str = ":week", tags: list[str] | None = None) -> str:
        self.pull()
        out = self.run("summary", ":ids", *self._words(range_, tags))
        return out.strip() or "(no tracked time in that range)"

    def tags(self, range_: str = "") -> str:
        self.pull()
        return self.run("tags", *self._words(range_, None)).strip() or "(no tags)"

