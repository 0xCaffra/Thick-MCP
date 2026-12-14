"""CLI entrypoint.

Usage:
    python -m artex_jadx_mcp                        # stdio (local ARTEX spawns us)
    python -m artex_jadx_mcp --http                 # Streamable HTTP, needs token
    python -m artex_jadx_mcp --http --sse           # legacy SSE transport
    python -m artex_jadx_mcp --self-check           # verify jadx + tree-sitter
    python -m artex_jadx_mcp --generate-token       # print a fresh bearer token

Environment:
    ARTEX_JADX_WORKSPACE    where decompiled trees and indexes live
    ARTEX_JADX_HTTP_TOKEN   bearer token for HTTP mode (or use --token)
    ARTEX_JADX_BIN          path to the jadx executable (default: jadx on PATH)
    ARTEX_JADX_LOG_LEVEL    DEBUG | INFO | WARNING (default: INFO)
"""
from __future__ import annotations

import argparse
import os
import secrets
import sys


def _self_check() -> int:
    from . import decompile as dc
    from .schema import ensure_schema
    import sqlite3

    print("artex-jadx-mcp self-check")
    ok, msg = dc.check_jadx_available()
    print(f"  jadx:         {'OK' if ok else 'FAIL'} — {msg}")
    jadx_ok = ok

    try:
        import tree_sitter_java  # noqa: F401
        from tree_sitter import Language, Parser  # noqa: F401
        Language(tree_sitter_java.language())
        print("  tree-sitter:  OK")
        ts_ok = True
    except Exception as exc:
        print(f"  tree-sitter:  FAIL — {exc}")
        ts_ok = False

    try:
        conn = sqlite3.connect(":memory:")
        ensure_schema(conn)
        conn.close()
        print("  schema:       OK")
        sc_ok = True
    except Exception as exc:
        print(f"  schema:       FAIL — {exc}")
        sc_ok = False

    return 0 if (jadx_ok and ts_ok and sc_ok) else 1


def _generate_token() -> int:
    token = secrets.token_urlsafe(32)
    print(token)
    print("Store this as ARTEX_JADX_HTTP_TOKEN on the server and in ARTEX's",
          file=sys.stderr)
    print("mcp_servers.env as {\"Authorization\": \"Bearer <token>\"}.",
          file=sys.stderr)
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(prog="artex-jadx-mcp")
    parser.add_argument("--self-check", action="store_true",
                        help="verify jadx + tree-sitter + schema and exit")
    parser.add_argument("--generate-token", action="store_true",
                        help="print a fresh URL-safe bearer token and exit")
    parser.add_argument("--http", action="store_true",
                        help="serve over HTTP instead of stdio")
    parser.add_argument("--sse", action="store_true",
                        help="with --http, use legacy SSE transport instead of streamable-http")
    parser.add_argument("--host", default=os.environ.get("ARTEX_JADX_HTTP_HOST", "0.0.0.0"),
                        help="bind host for HTTP mode (env: ARTEX_JADX_HTTP_HOST, default: 0.0.0.0)")
    parser.add_argument("--port", type=int,
                        default=int(os.environ.get("ARTEX_JADX_HTTP_PORT", "9876")),
                        help="bind port for HTTP mode (env: ARTEX_JADX_HTTP_PORT, default: 9876)")
    parser.add_argument("--token", default=None,
                        help="bearer token for HTTP mode (overrides ARTEX_JADX_HTTP_TOKEN)")
    args = parser.parse_args()

    if args.self_check:
        sys.exit(_self_check())
    if args.generate_token:
        sys.exit(_generate_token())

    from .server import run_http, run_stdio
    if args.http:
        transport = "sse" if args.sse else "streamable-http"
        run_http(args.host, args.port, token=args.token, transport=transport)
    else:
        run_stdio()


if __name__ == "__main__":
    main()
