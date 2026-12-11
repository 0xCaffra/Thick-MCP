"""FastMCP server: registers every tool in tools.py.

Launched by `python -m artex_jadx_mcp` or the `artex-jadx-mcp` console script.
Supports three transports:

  stdio            local, ARTEX spawns the process (default)
  streamable-http  remote, ARTEX connects over HTTP (preferred for remote hosts)
  sse              remote, legacy SSE transport for older MCP clients

For remote modes, an optional bearer token (env ARTEX_JADX_HTTP_TOKEN or CLI
--token) is enforced by a small Starlette middleware. Without a token the
server refuses to start in HTTP mode — remote MCP endpoints are unauthenticated
by default and that is a footgun.
"""
from __future__ import annotations

import logging
import os
import secrets

from mcp.server.fastmcp import FastMCP

from . import tools

log = logging.getLogger(__name__)

mcp = FastMCP("artex-jadx-mcp")


# Lifecycle
@mcp.tool()
def decompile(jar_path: str, force: bool = False) -> dict:
    """Decompile a local .jar/.war with jadx and build the per-jar index.

    Idempotent: a second call on the same archive returns the cached result.
    Pass force=True to rebuild. Does not execute the archive."""
    return tools.decompile(jar_path, force=force)


@mcp.tool()
def fingerprint(jar_sha256: str) -> dict:
    """Return the stored fingerprint (main_class, frameworks, obfuscation, …)."""
    return tools.fingerprint(jar_sha256)


@mcp.tool()
def manifest(jar_path: str) -> dict:
    """Return META-INF/MANIFEST.MF entries and signing status. Does not decompile."""
    return tools.manifest(jar_path)


# Discovery
@mcp.tool()
def summarize_app(jar_sha256: str) -> dict:
    """One-page briefing on an indexed archive: entry-point counts by category,
    detected frameworks, obfuscation score, top packages. First call on an
    unknown jar."""
    return tools.summarize_app(jar_sha256)


@mcp.tool()
def list_packages(jar_sha256: str, prefix: str = "", limit: int = 500) -> dict:
    """List packages (optionally filtered by prefix) with class counts."""
    return tools.list_packages(jar_sha256, prefix=prefix, limit=limit)


@mcp.tool()
def list_classes(jar_sha256: str, package: str, limit: int = 500) -> dict:
    """List classes in a package."""
    return tools.list_classes(jar_sha256, package=package, limit=limit)


@mcp.tool()
def list_entry_points(jar_sha256: str, category: str, limit: int = 200) -> dict:
    """List classified entry points by category (main, ui_handler,
    deserialization, network_outbound, local_persistence, ipc, jni,
    crypto_init, file_io_handler)."""
    return tools.list_entry_points(jar_sha256, category=category, limit=limit)


# Inspection
@mcp.tool()
def describe_class(jar_sha256: str, class_id: int | None = None, fqn: str | None = None) -> dict:
    """Structured card for a class: fields, methods, annotations, inheritance."""
    return tools.describe_class(jar_sha256, class_id=class_id, fqn=fqn)


@mcp.tool()
def describe_method(jar_sha256: str, method_id: int) -> dict:
    """Metadata card for a method: params, annotations, strings it uses,
    outgoing calls and field access (up to 50 each). No body — use method_body."""
    return tools.describe_method(jar_sha256, method_id=method_id)


@mcp.tool()
def method_body(jar_sha256: str, method_id: int, max_lines: int = 300) -> dict:
    """Return the decompiled source of a method (bounded by max_lines)."""
    return tools.method_body(jar_sha256, method_id=method_id, max_lines=max_lines)


# Data flow
@mcp.tool()
def callers_of(jar_sha256: str, method_id: int, limit: int = 200) -> dict:
    """Methods that invoke the given method (resolved intra-jar callers only)."""
    return tools.callers_of(jar_sha256, method_id=method_id, limit=limit)


@mcp.tool()
def callees_of(jar_sha256: str, method_id: int, limit: int = 200) -> dict:
    """Methods invoked from inside the given method (both resolved and unresolved)."""
    return tools.callees_of(jar_sha256, method_id=method_id, limit=limit)


@mcp.tool()
def readers_of(jar_sha256: str, field_id: int, limit: int = 200) -> dict:
    """Methods that read the given field."""
    return tools.readers_of(jar_sha256, field_id=field_id, limit=limit)


@mcp.tool()
def writers_of(jar_sha256: str, field_id: int, limit: int = 200) -> dict:
    """Methods that write the given field."""
    return tools.writers_of(jar_sha256, field_id=field_id, limit=limit)


@mcp.tool()
def trace_calls(jar_sha256: str, from_method_id: int, to_method_id: int | None = None,
                direction: str = "down", max_depth: int = 6, max_paths: int = 20) -> dict:
    """Bounded BFS over the resolved call graph. Finds paths from `from` down
    to `to` (or returns the reachable frontier when `to` is omitted)."""
    return tools.trace_calls(
        jar_sha256, from_method_id=from_method_id, to_method_id=to_method_id,
        direction=direction, max_depth=max_depth, max_paths=max_paths,
    )


# Search
@mcp.tool()
def method_search(jar_sha256: str, name_regex: str = "", return_type: str = "",
                  param_type: str = "", annotation: str = "", modifier: str = "",
                  limit: int = 200) -> dict:
    """AND-filter over methods by name regex / return type / param type /
    annotation / modifier. Any field may be empty."""
    return tools.method_search(
        jar_sha256, name_regex=name_regex, return_type=return_type,
        param_type=param_type, annotation=annotation, modifier=modifier, limit=limit,
    )


@mcp.tool()
def string_search(jar_sha256: str, substring: str, case_insensitive: bool = True,
                  limit: int = 200) -> dict:
    """Substring search over all indexed string literals inside methods."""
    return tools.string_search(
        jar_sha256, substring=substring, case_insensitive=case_insensitive, limit=limit
    )


# Convenience bundles
@mcp.tool()
def find_sinks(jar_sha256: str, category: str, limit: int = 100) -> dict:
    """Methods that reach a sink of the given category (sql, command_exec,
    reflection, deserialization, file_write, http_outbound, crypto_weak, jni)."""
    return tools.find_sinks(jar_sha256, category=category, limit=limit)


@mcp.tool()
def find_sources(jar_sha256: str, category: str, limit: int = 100) -> dict:
    """Methods that touch a source of the given category (ui_input, file_read,
    socket_read, arg_main, prefs_read, clipboard_read)."""
    return tools.find_sources(jar_sha256, category=category, limit=limit)


def _configure_logging() -> None:
    logging.basicConfig(
        level=os.environ.get("ARTEX_JADX_LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


def run_stdio() -> None:
    _configure_logging()
    mcp.run()


def run_http(host: str, port: int, *, token: str | None, transport: str = "streamable-http",
             path: str = "/mcp") -> None:
    """Serve the MCP over HTTP. Requires `mcp[cli]` and `uvicorn` installed.

    `transport` picks between the modern "streamable-http" (preferred) and
    legacy "sse". `path` is the mount path; the full endpoint is
    `http://host:port/<path>`. A bearer token is required — call `--generate-token`
    in __main__ if you need one.
    """
    _configure_logging()

    try:
        import uvicorn
        from starlette.middleware.base import BaseHTTPMiddleware
        from starlette.responses import JSONResponse
        from starlette.routing import Route
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError(
            "HTTP mode needs the [http] extra: pip install 'artex-jadx-mcp[http]'"
        ) from exc

    if not token:
        token = os.environ.get("ARTEX_JADX_HTTP_TOKEN")
    if not token:
        raise RuntimeError(
            "refusing to start HTTP server without a bearer token. "
            "Set ARTEX_JADX_HTTP_TOKEN or pass --token. "
            "Generate one with: artex-jadx-mcp --generate-token"
        )

    # Build the underlying ASGI app from FastMCP. We must run its own Starlette
    # unchanged so its lifespan starts the session manager's task group;
    # rewrapping breaks that. We add auth middleware and /health to it in place.
    if transport == "streamable-http":
        inner_app = mcp.streamable_http_app()
    elif transport == "sse":
        inner_app = mcp.sse_app()
    else:
        raise ValueError(f"unknown http transport: {transport}")

    class BearerAuthMiddleware(BaseHTTPMiddleware):
        async def dispatch(self, request, call_next):
            if request.url.path == "/health":
                return JSONResponse({"ok": True})
            header = request.headers.get("authorization", "")
            expected = f"Bearer {token}"
            if not secrets.compare_digest(header, expected):
                log.warning("rejected request from %s to %s — bad token",
                            request.client.host if request.client else "?",
                            request.url.path)
                return JSONResponse({"error": "unauthorized"}, status_code=401)
            return await call_next(request)

    inner_app.add_middleware(BearerAuthMiddleware)
    inner_app.router.routes.append(
        Route("/health", lambda req: JSONResponse({"ok": True}))
    )

    log.info("artex-jadx-mcp HTTP server starting on %s:%d transport=%s path=%s",
             host, port, transport, path)
    log.info("remember: ARTEX connects with Authorization: Bearer <your token>")
    uvicorn.run(inner_app, host=host, port=port, log_level="info")


# Keep the pre-existing name for backwards compatibility.
def run() -> None:
    run_stdio()
