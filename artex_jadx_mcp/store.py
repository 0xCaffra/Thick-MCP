"""Path safety, workspace layout, and SQLite connection helpers.

Every public tool goes through `resolve_in_workspace` before touching disk, and
every DB open goes through `open_index` which enforces schema version.
"""
from __future__ import annotations

import hashlib
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from .schema import ensure_schema

_SUPPORTED_EXTS = {".jar", ".war"}


def workspace_root() -> Path:
    """Return the resolved ARTEX_JADX_WORKSPACE path, creating it if missing."""
    root = Path(os.environ.get("ARTEX_JADX_WORKSPACE", "/tmp/artex-jadx")).resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root


def decompile_dir(jar_sha256: str) -> Path:
    return workspace_root() / "decompiled" / jar_sha256


def index_path(jar_sha256: str) -> Path:
    d = workspace_root() / "index"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{jar_sha256}.sqlite"


def require_local_jar(path_in: str) -> Path:
    """Validate a user-supplied archive path, return a resolved absolute path.

    Rejects any path that is not a real file on the local filesystem, and any
    extension outside the supported set. Does not require the archive to be
    *inside* the workspace — jars live wherever ARTEX stashes task inputs.
    """
    if not isinstance(path_in, str) or not path_in:
        raise ValueError("jar_path must be a non-empty string")
    if "://" in path_in:
        raise ValueError("URL-style paths are rejected; supply a local filesystem path")
    p = Path(path_in).expanduser().resolve()
    if not p.is_file():
        raise ValueError(f"not a file: {path_in}")
    if p.suffix.lower() not in _SUPPORTED_EXTS:
        raise ValueError(
            f"unsupported archive extension: {p.suffix!r} (allowed: {sorted(_SUPPORTED_EXTS)})"
        )
    return p


def resolve_in_workspace(sub: str | Path) -> Path:
    """Resolve a relative path under the workspace root, refusing escapes."""
    root = workspace_root()
    candidate = (root / sub).resolve() if not Path(sub).is_absolute() else Path(sub).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"path escapes workspace: {sub}") from exc
    return candidate


def safe_relative_to(root: Path, sub: str | Path) -> Path:
    """Resolve `sub` under `root` and refuse escapes. Used for class_path args."""
    root = root.resolve()
    full = (root / sub).resolve() if not Path(sub).is_absolute() else Path(sub).resolve()
    try:
        full.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"path escapes decompiled tree: {sub}") from exc
    return full


def sha256_file(path: Path, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for b in iter(lambda: f.read(chunk), b""):
            h.update(b)
    return h.hexdigest()


@contextmanager
def open_index(jar_sha256: str, create: bool = False) -> Iterator[sqlite3.Connection]:
    """Open the per-jar index DB. If create=True, applies schema to a fresh DB."""
    p = index_path(jar_sha256)
    if not p.exists() and not create:
        raise ValueError(f"not decompiled yet: {jar_sha256}")
    conn = sqlite3.connect(p)
    conn.row_factory = sqlite3.Row
    try:
        if create:
            ensure_schema(conn)
        else:
            # Light validation that the schema is present and matches.
            ensure_schema(conn)
        yield conn
    finally:
        conn.close()
