"""Indexer-only smoke test. Bypasses jadx: the sample is already Java source.

Run with: `pytest -q` from the project root. Requires `tree-sitter-java` + `mcp`
to import, but does NOT require `jadx` on PATH.
"""
from __future__ import annotations

import os
import shutil
import sqlite3
from pathlib import Path

import pytest

# Make the workspace a per-test temp dir so we don't collide with real ARTEX data.
SAMPLE_DIR = Path(__file__).parent / "sample"


@pytest.fixture()
def workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("ARTEX_JADX_WORKSPACE", str(tmp_path))
    return tmp_path


@pytest.fixture()
def decompile_dir(workspace):
    """Simulate jadx output by copying the sample Java tree into the workspace."""
    sha = "0" * 64  # synthetic sha; we skip the decompile step
    target = workspace / "decompiled" / sha
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(SAMPLE_DIR, target)
    return sha, target


def test_indexer_populates_schema(workspace, decompile_dir):
    from artex_jadx_mcp.indexer import Indexer
    from artex_jadx_mcp.store import open_index
    from artex_jadx_mcp import taxonomy

    sha, out = decompile_dir
    with open_index(sha, create=True) as conn:
        idx = Indexer(conn, out)
        summary = idx.index_tree()
        assert summary["file_count"] >= 1
        assert summary["parse_failures"] == 0

        classes = conn.execute("SELECT fqn FROM classes").fetchall()
        fqns = {r["fqn"] for r in classes}
        assert "com.acme.Demo" in fqns

        methods = conn.execute(
            "SELECT name FROM methods JOIN classes ON classes.id=methods.class_id WHERE classes.fqn='com.acme.Demo'"
        ).fetchall()
        names = {r["name"] for r in methods}
        assert {"main", "boot", "callBackend", "send", "actionPerformed"}.issubset(names)

        fields = conn.execute("SELECT name FROM fields").fetchall()
        fnames = {r["name"] for r in fields}
        assert {"apiUrl", "apiKey"}.issubset(fnames)

        # Phase 1 indexes string literals inside method bodies only.
        # Field initializers (e.g. apiUrl) are not yet walked — see open questions
        # in docs/jadx-mcp-spec.md §10.
        strings = conn.execute("SELECT value FROM strings").fetchall()
        svals = {r["value"] for r in strings}
        assert "AKIAEXAMPLEKEY1234567" in svals           # inside boot()
        assert "DES" in svals                             # inside send()

        calls = conn.execute(
            "SELECT callee_name FROM calls"
        ).fetchall()
        cnames = {r["callee_name"] for r in calls}
        # Intra-class resolved call: boot() called from main (via `new Demo().boot()`
        # — `new` is an object-creation + method call).
        assert "boot" in cnames
        assert "callBackend" in cnames
        assert "getInstance" in cnames

        # Classifier fills categories.
        counts = taxonomy.classify(conn, main_class="com.acme.Demo")
        assert counts.get("main", 0) >= 1
        assert counts.get("ui_handler", 0) >= 1          # actionPerformed via ActionListener
        assert counts.get("crypto_init", 0) >= 1         # Cipher.getInstance call


def test_schema_version_mismatch_refused(tmp_path, monkeypatch):
    from artex_jadx_mcp import schema

    monkeypatch.setenv("ARTEX_JADX_WORKSPACE", str(tmp_path))
    db = tmp_path / "test.sqlite"
    conn = sqlite3.connect(db)
    schema.ensure_schema(conn)
    conn.execute("UPDATE meta SET value='999' WHERE key='schema_version'")
    conn.commit()
    conn.close()

    conn2 = sqlite3.connect(db)
    with pytest.raises(RuntimeError, match="schema version mismatch"):
        schema.ensure_schema(conn2)
    conn2.close()


def test_require_local_jar_rejects_url(tmp_path, monkeypatch):
    from artex_jadx_mcp.store import require_local_jar

    monkeypatch.setenv("ARTEX_JADX_WORKSPACE", str(tmp_path))
    with pytest.raises(ValueError, match="URL-style"):
        require_local_jar("https://example.com/evil.jar")


def test_require_local_jar_rejects_bad_extension(tmp_path, monkeypatch):
    from artex_jadx_mcp.store import require_local_jar

    monkeypatch.setenv("ARTEX_JADX_WORKSPACE", str(tmp_path))
    f = tmp_path / "not_a_jar.txt"
    f.write_text("hi")
    with pytest.raises(ValueError, match="unsupported archive extension"):
        require_local_jar(str(f))
