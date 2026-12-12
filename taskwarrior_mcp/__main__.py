"""CLI: `python -m taskwarrior_mcp serve` or `... hash-password`."""

from __future__ import annotations

import argparse
import getpass
import os


def main() -> None:
    ap = argparse.ArgumentParser(prog="taskwarrior-mcp")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve", help="run the HTTP server")
    s.add_argument("--host", default=os.environ.get("HOST", "127.0.0.1"))
    s.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8080")))
    sub.add_parser("hash-password", help="print a hash for MCP_LOGIN_PASSWORD_HASH")
    a = ap.parse_args()

    if a.cmd == "hash-password":
        from .auth import hash_password

        pw = getpass.getpass("Password: ")
        if pw != getpass.getpass("Again: "):
            raise SystemExit("passwords differ")
        print(hash_password(pw))
        return

    import uvicorn

    from .server import build_app

    uvicorn.run(build_app(), host=a.host, port=a.port, log_level="info")


if __name__ == "__main__":
    main()
