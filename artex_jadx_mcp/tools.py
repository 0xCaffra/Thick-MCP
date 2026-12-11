"""MCP tool implementations.

Each public function returns a plain dict that FastMCP serializes as JSON.
Responses carry the common envelope described in docs/jadx-mcp-spec.md §4:

    {
      "jar_sha256": "...",
      "request":    {...},
      "truncated":  bool,
      "data":       {...},
      "next_hints": [...]
    }

Tools NEVER touch the network, never execute `java`, never read files outside
`ARTEX_JADX_WORKSPACE` (except the archive path handed in by the operator).
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
from pathlib import Path
from typing import Any

from . import fingerprint as fp
from . import taxonomy
from .decompile import decompile_jar
from .indexer import Indexer
from .store import (
    decompile_dir,
    index_path,
    open_index,
    require_local_jar,
    safe_relative_to,
    sha256_file,
    workspace_root,
)


_DEFAULT_LIMIT = 200
_MAX_LIMIT = 1000


def _env(req: dict | None, data: Any, jar_sha256: str = "", *,
         truncated: bool = False, next_hints: list[str] | None = None) -> dict:
    return {
        "jar_sha256": jar_sha256,
        "request": req or {},
        "truncated": truncated,
        "data": data,
        "next_hints": next_hints or [],
    }


def _clamp(n: int, lo: int = 1, hi: int = _MAX_LIMIT) -> int:
    return max(lo, min(int(n), hi))


# =========================================================================
# Lifecycle
# =========================================================================

def decompile(jar_path: str, force: bool = False) -> dict:
    jar = require_local_jar(jar_path)
    sha = sha256_file(jar)
    idx = index_path(sha)
    out = decompile_dir(sha)

    cached = idx.exists() and out.exists() and not force
    if not cached:
        if idx.exists():
            idx.unlink()
        dres = decompile_jar(jar, out)
        with open_index(sha, create=True) as conn:
            indexer = Indexer(conn, out)
            summary = indexer.index_tree()
            # Write app_fingerprint row.
            mf = fp.read_manifest(jar)
            fwks = fp.detect_frameworks(conn)
            counts = taxonomy.classify(conn, main_class=str(mf["main_class"]))
            obf = fp.obfuscation_score(conn)
            class_count = conn.execute("SELECT COUNT(*) AS n FROM classes").fetchone()["n"]
            method_count = conn.execute("SELECT COUNT(*) AS n FROM methods").fetchone()["n"]
            conn.execute(
                """INSERT OR REPLACE INTO app_fingerprint
                   (jar_sha256, main_class, java_version, size_bytes, class_count,
                    method_count, signed, obfuscation_score, frameworks_json,
                    built_at_iso, partial_decompile)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (sha, mf["main_class"], mf["java_version"], jar.stat().st_size,
                 class_count, method_count, int(bool(mf["signed"])),
                 obf, json.dumps(fwks), mf["built_at"],
                 int(dres.partial or summary["partial"])),
            )
            conn.commit()
            partial = bool(dres.partial or summary["partial"])
    else:
        with open_index(sha) as conn:
            class_count = conn.execute("SELECT COUNT(*) AS n FROM classes").fetchone()["n"]
            partial = bool(conn.execute(
                "SELECT partial_decompile FROM app_fingerprint WHERE jar_sha256=?",
                (sha,),
            ).fetchone()["partial_decompile"])

    return _env(
        {"jar_path": str(jar), "force": force},
        {
            "jar_sha256": sha,
            "out_dir": str(out),
            "index_db": str(idx),
            "class_count": int(class_count),
            "cached": cached,
            "partial": partial,
        },
        jar_sha256=sha,
        next_hints=["summarize_app", "list_entry_points", "fingerprint"],
    )


def fingerprint(jar_sha256: str) -> dict:
    with open_index(jar_sha256) as conn:
        row = conn.execute(
            "SELECT * FROM app_fingerprint WHERE jar_sha256=?", (jar_sha256,)
        ).fetchone()
        if row is None:
            raise ValueError(f"no fingerprint for {jar_sha256}")
        data = dict(row)
        data["frameworks"] = json.loads(data.pop("frameworks_json"))
        data["signed"] = bool(data["signed"])
        data["partial_decompile"] = bool(data["partial_decompile"])
    return _env({"jar_sha256": jar_sha256}, data, jar_sha256=jar_sha256,
                next_hints=["summarize_app", "list_entry_points"])


def manifest(jar_path: str) -> dict:
    jar = require_local_jar(jar_path)
    sha = sha256_file(jar)
    return _env({"jar_path": str(jar)}, fp.read_manifest(jar),
                jar_sha256=sha, next_hints=["decompile"])


# =========================================================================
# Discovery
# =========================================================================

def summarize_app(jar_sha256: str) -> dict:
    with open_index(jar_sha256) as conn:
        fprow = conn.execute(
            "SELECT * FROM app_fingerprint WHERE jar_sha256=?", (jar_sha256,)
        ).fetchone()
        if fprow is None:
            raise ValueError(f"no fingerprint for {jar_sha256} — call decompile first")
        ep_counts = taxonomy.category_counts(conn)
        top_pkgs = [
            {"name": r["name"], "class_count": int(r["class_count"])}
            for r in conn.execute(
                "SELECT name, class_count FROM packages ORDER BY class_count DESC LIMIT 10"
            )
        ]
        size_mb = round(int(fprow["size_bytes"]) / (1024 * 1024), 2)
        data = {
            "main_class": fprow["main_class"] or "",
            "java_version": fprow["java_version"] or "",
            "size_mb": size_mb,
            "class_count": int(fprow["class_count"]),
            "method_count": int(fprow["method_count"]),
            "frameworks": json.loads(fprow["frameworks_json"]),
            "obfuscation": {
                "score": float(fprow["obfuscation_score"]),
                "likely": "high" if fprow["obfuscation_score"] >= 0.3 else "low",
            },
            "signed": bool(fprow["signed"]),
            "entry_points_by_category": ep_counts,
            "top_packages": top_pkgs,
            "partial_decompile": bool(fprow["partial_decompile"]),
        }
    hints = []
    for cat in ("deserialization", "network_outbound", "crypto_init", "ui_handler", "jni", "ipc"):
        if ep_counts.get(cat, 0):
            hints.append(f"list_entry_points:{cat}")
        if len(hints) >= 4:
            break
    return _env({"jar_sha256": jar_sha256}, data, jar_sha256=jar_sha256, next_hints=hints[:5])


def list_packages(jar_sha256: str, prefix: str = "", limit: int = 500) -> dict:
    limit = _clamp(limit)
    with open_index(jar_sha256) as conn:
        rows = conn.execute(
            """SELECT name, class_count FROM packages
               WHERE name LIKE ? ORDER BY name LIMIT ?""",
            (f"{prefix}%", limit + 1),
        ).fetchall()
    truncated = len(rows) > limit
    data = [{"name": r["name"], "class_count": int(r["class_count"])} for r in rows[:limit]]
    return _env({"prefix": prefix, "limit": limit}, data, jar_sha256=jar_sha256,
                truncated=truncated, next_hints=["list_classes"])


def list_classes(jar_sha256: str, package: str, limit: int = 500) -> dict:
    limit = _clamp(limit)
    with open_index(jar_sha256) as conn:
        pkg = conn.execute("SELECT id FROM packages WHERE name=?", (package,)).fetchone()
        if pkg is None:
            return _env({"package": package}, [], jar_sha256=jar_sha256)
        rows = conn.execute(
            """SELECT id, fqn, kind FROM classes WHERE package_id=?
               ORDER BY simple_name LIMIT ?""",
            (pkg["id"], limit + 1),
        ).fetchall()
    truncated = len(rows) > limit
    data = [{"id": int(r["id"]), "fqn": r["fqn"], "kind": r["kind"]} for r in rows[:limit]]
    return _env({"package": package, "limit": limit}, data, jar_sha256=jar_sha256,
                truncated=truncated, next_hints=["describe_class"])


def list_entry_points(jar_sha256: str, category: str, limit: int = 200) -> dict:
    limit = _clamp(limit)
    with open_index(jar_sha256) as conn:
        rows = conn.execute(
            """SELECT ep.method_id, ep.reason, ep.confidence,
                      m.signature, m.name, c.fqn
               FROM entry_points ep
               JOIN methods m ON m.id = ep.method_id
               JOIN classes c ON c.id = m.class_id
               WHERE ep.category=?
               ORDER BY ep.confidence DESC, c.fqn
               LIMIT ?""",
            (category, limit + 1),
        ).fetchall()
    truncated = len(rows) > limit
    data = [
        {
            "method_id": int(r["method_id"]),
            "class_fqn": r["fqn"],
            "method_sig": r["signature"],
            "reason": r["reason"],
            "confidence": float(r["confidence"]),
        }
        for r in rows[:limit]
    ]
    return _env({"category": category, "limit": limit}, data, jar_sha256=jar_sha256,
                truncated=truncated, next_hints=["describe_method", "method_body", "callers_of"])


# =========================================================================
# Inspection
# =========================================================================

def describe_class(jar_sha256: str, class_id: int | None = None, fqn: str | None = None) -> dict:
    if class_id is None and not fqn:
        raise ValueError("describe_class needs class_id or fqn")
    with open_index(jar_sha256) as conn:
        if class_id is not None:
            cls = conn.execute("SELECT * FROM classes WHERE id=?", (int(class_id),)).fetchone()
        else:
            cls = conn.execute("SELECT * FROM classes WHERE fqn=?", (fqn,)).fetchone()
        if cls is None:
            raise ValueError(f"class not found: id={class_id} fqn={fqn}")
        cid = int(cls["id"])
        methods = [
            {"id": int(r["id"]), "name": r["name"], "signature": r["signature"],
             "lines": [int(r["start_line"]), int(r["end_line"])]}
            for r in conn.execute(
                "SELECT id,name,signature,start_line,end_line FROM methods WHERE class_id=? ORDER BY start_line",
                (cid,),
            )
        ]
        fields = [
            {"id": int(r["id"]), "name": r["name"], "type": r["type"], "modifiers": r["modifiers"]}
            for r in conn.execute(
                "SELECT id,name,type,modifiers FROM fields WHERE class_id=? ORDER BY line", (cid,)
            )
        ]
        annotations = [
            {"name": r["name"], "args": json.loads(r["value_json"]), "line": int(r["line"])}
            for r in conn.execute(
                "SELECT name,value_json,line FROM annotations WHERE target_kind='class' AND target_id=?",
                (cid,),
            )
        ]
    data = {
        "id": cid,
        "fqn": cls["fqn"],
        "simple_name": cls["simple_name"],
        "kind": cls["kind"],
        "modifiers": cls["modifiers"],
        "extends": cls["extends_fqn"],
        "implements": json.loads(cls["implements_json"]),
        "file_path": cls["file_path"],
        "lines": [int(cls["start_line"]), int(cls["end_line"])],
        "fields": fields,
        "methods": methods,
        "annotations": annotations,
    }
    return _env({"class_id": class_id, "fqn": fqn}, data, jar_sha256=jar_sha256,
                next_hints=["describe_method", "method_body"])


def describe_method(jar_sha256: str, method_id: int) -> dict:
    with open_index(jar_sha256) as conn:
        m = conn.execute(
            """SELECT m.*, c.fqn AS class_fqn
               FROM methods m JOIN classes c ON c.id=m.class_id
               WHERE m.id=?""",
            (int(method_id),),
        ).fetchone()
        if m is None:
            raise ValueError(f"method not found: {method_id}")
        annotations = [
            {"name": r["name"], "args": json.loads(r["value_json"])}
            for r in conn.execute(
                "SELECT name,value_json FROM annotations WHERE target_kind='method' AND target_id=?",
                (method_id,),
            )
        ]
        strings = [
            {"value": r["value"], "line": int(r["line"])}
            for r in conn.execute(
                "SELECT value,line FROM strings WHERE method_id=? LIMIT 50",
                (method_id,),
            )
        ]
        calls_out = [
            {"callee_name": r["callee_name"], "receiver_type": r["receiver_type"],
             "callee_id": r["callee_id"], "line": int(r["line"]),
             "resolved": r["callee_id"] is not None}
            for r in conn.execute(
                "SELECT callee_name,receiver_type,callee_id,line FROM calls WHERE caller_id=? LIMIT 50",
                (method_id,),
            )
        ]
        field_access = [
            {"field_name": r["field_name"], "field_id": r["field_id"], "kind": r["kind"],
             "line": int(r["line"])}
            for r in conn.execute(
                "SELECT field_name,field_id,kind,line FROM field_accesses WHERE method_id=? LIMIT 50",
                (method_id,),
            )
        ]
        eps = [
            {"category": r["category"], "reason": r["reason"], "confidence": float(r["confidence"])}
            for r in conn.execute(
                "SELECT category,reason,confidence FROM entry_points WHERE method_id=?",
                (method_id,),
            )
        ]
    data = {
        "id": int(m["id"]),
        "class_fqn": m["class_fqn"],
        "name": m["name"],
        "signature": m["signature"],
        "return_type": m["return_type"],
        "params": json.loads(m["params_json"]),
        "modifiers": m["modifiers"],
        "is_static": bool(m["is_static"]),
        "is_ctor": bool(m["is_ctor"]),
        "lines": [int(m["start_line"]), int(m["end_line"])],
        "loc": int(m["loc"]),
        "cyclomatic": int(m["cyclomatic"]),
        "annotations": annotations,
        "strings": strings,
        "calls_out": calls_out,
        "field_access": field_access,
        "entry_point": eps,
    }
    return _env({"method_id": method_id}, data, jar_sha256=jar_sha256,
                next_hints=["method_body", "callers_of", "callees_of"])


def method_body(jar_sha256: str, method_id: int, max_lines: int = 300) -> dict:
    max_lines = _clamp(max_lines, 1, 2000)
    with open_index(jar_sha256) as conn:
        row = conn.execute(
            """SELECT m.start_line, m.end_line, c.file_path
               FROM methods m JOIN classes c ON c.id=m.class_id
               WHERE m.id=?""",
            (int(method_id),),
        ).fetchone()
        if row is None:
            raise ValueError(f"method not found: {method_id}")
    file_path = row["file_path"]
    start, end = int(row["start_line"]), int(row["end_line"])
    target = safe_relative_to(decompile_dir(jar_sha256), file_path)
    text = target.read_text(encoding="utf-8", errors="replace").splitlines()
    truncated = (end - start + 1) > max_lines
    end_eff = min(end, start - 1 + max_lines)
    body = "\n".join(text[start - 1:end_eff])
    data = {
        "method_id": int(method_id),
        "file_path": file_path,
        "start_line": start,
        "end_line": end_eff,
        "total_lines": end - start + 1,
        "body": body,
    }
    return _env({"method_id": method_id, "max_lines": max_lines}, data,
                jar_sha256=jar_sha256, truncated=truncated,
                next_hints=["callers_of", "callees_of", "string_search"])


# =========================================================================
# Data flow
# =========================================================================

def callers_of(jar_sha256: str, method_id: int, limit: int = 200) -> dict:
    limit = _clamp(limit)
    with open_index(jar_sha256) as conn:
        rows = conn.execute(
            """SELECT ca.line, ca.caller_id,
                      m.signature, m.name, c.fqn
               FROM calls ca
               JOIN methods m ON m.id=ca.caller_id
               JOIN classes c ON c.id=m.class_id
               WHERE ca.callee_id=?
               LIMIT ?""",
            (int(method_id), limit + 1),
        ).fetchall()
    truncated = len(rows) > limit
    data = [
        {
            "caller_id": int(r["caller_id"]),
            "class_fqn": r["fqn"],
            "method_sig": r["signature"],
            "line": int(r["line"]),
            "resolved": True,
        }
        for r in rows[:limit]
    ]
    return _env({"method_id": method_id, "limit": limit}, data,
                jar_sha256=jar_sha256, truncated=truncated,
                next_hints=["describe_method", "method_body", "trace_calls"])


def callees_of(jar_sha256: str, method_id: int, limit: int = 200) -> dict:
    limit = _clamp(limit)
    with open_index(jar_sha256) as conn:
        rows = conn.execute(
            """SELECT ca.callee_name, ca.receiver_type, ca.callee_id, ca.line
               FROM calls ca WHERE ca.caller_id=? LIMIT ?""",
            (int(method_id), limit + 1),
        ).fetchall()
    truncated = len(rows) > limit
    data = [
        {
            "callee_id": int(r["callee_id"]) if r["callee_id"] is not None else None,
            "callee_name": r["callee_name"],
            "receiver_type": r["receiver_type"],
            "line": int(r["line"]),
            "resolved": r["callee_id"] is not None,
        }
        for r in rows[:limit]
    ]
    return _env({"method_id": method_id, "limit": limit}, data,
                jar_sha256=jar_sha256, truncated=truncated,
                next_hints=["describe_method", "trace_calls", "method_search"])


def readers_of(jar_sha256: str, field_id: int, limit: int = 200) -> dict:
    return _field_accessors(jar_sha256, field_id, kind="read", limit=limit)


def writers_of(jar_sha256: str, field_id: int, limit: int = 200) -> dict:
    return _field_accessors(jar_sha256, field_id, kind="write", limit=limit)


def _field_accessors(jar_sha256: str, field_id: int, *, kind: str, limit: int) -> dict:
    limit = _clamp(limit)
    with open_index(jar_sha256) as conn:
        rows = conn.execute(
            """SELECT fa.method_id, fa.line, m.signature, c.fqn
               FROM field_accesses fa
               JOIN methods m ON m.id=fa.method_id
               JOIN classes c ON c.id=m.class_id
               WHERE fa.field_id=? AND fa.kind=?
               LIMIT ?""",
            (int(field_id), kind, limit + 1),
        ).fetchall()
    truncated = len(rows) > limit
    data = [
        {
            "method_id": int(r["method_id"]),
            "class_fqn": r["fqn"],
            "method_sig": r["signature"],
            "line": int(r["line"]),
        }
        for r in rows[:limit]
    ]
    return _env({"field_id": field_id, "kind": kind, "limit": limit}, data,
                jar_sha256=jar_sha256, truncated=truncated,
                next_hints=["describe_method", "method_body"])


def trace_calls(jar_sha256: str, from_method_id: int, to_method_id: int | None = None,
                direction: str = "down", max_depth: int = 6, max_paths: int = 20) -> dict:
    """Bounded BFS in the call graph. Only follows resolved edges."""
    if direction not in ("down", "up"):
        raise ValueError("direction must be 'down' or 'up'")
    max_depth = _clamp(max_depth, 1, 10)
    max_paths = _clamp(max_paths, 1, 50)
    paths: list[list[int]] = []
    with open_index(jar_sha256) as conn:
        def neighbours(mid: int) -> list[int]:
            if direction == "down":
                return [int(r["callee_id"]) for r in conn.execute(
                    "SELECT DISTINCT callee_id FROM calls WHERE caller_id=? AND callee_id IS NOT NULL",
                    (mid,))]
            return [int(r["caller_id"]) for r in conn.execute(
                "SELECT DISTINCT caller_id FROM calls WHERE callee_id=?", (mid,))]

        # BFS keeping visited per-path (not global) to allow diamonds but bound to max_depth.
        queue: list[list[int]] = [[int(from_method_id)]]
        while queue and len(paths) < max_paths:
            path = queue.pop(0)
            if len(path) > max_depth:
                continue
            last = path[-1]
            if to_method_id is not None and last == int(to_method_id) and len(path) > 1:
                paths.append(path)
                continue
            for nxt in neighbours(last):
                if nxt in path:
                    continue
                new_path = path + [nxt]
                if to_method_id is None and len(new_path) == max_depth + 1:
                    paths.append(new_path)
                else:
                    queue.append(new_path)

        # Hydrate node metadata for every unique method in the returned paths.
        unique_ids = {mid for p in paths for mid in p}
        meta: dict[int, dict] = {}
        if unique_ids:
            placeholders = ",".join("?" * len(unique_ids))
            for r in conn.execute(
                f"""SELECT m.id, m.signature, c.fqn
                    FROM methods m JOIN classes c ON c.id=m.class_id
                    WHERE m.id IN ({placeholders})""",
                tuple(unique_ids),
            ):
                meta[int(r["id"])] = {"id": int(r["id"]), "class_fqn": r["fqn"],
                                      "method_sig": r["signature"]}
    hydrated = [[meta[mid] for mid in p if mid in meta] for p in paths]
    truncated = len(paths) >= max_paths
    data = {"paths": hydrated, "path_count": len(hydrated)}
    return _env(
        {"from_method_id": from_method_id, "to_method_id": to_method_id,
         "direction": direction, "max_depth": max_depth, "max_paths": max_paths},
        data, jar_sha256=jar_sha256, truncated=truncated,
        next_hints=["describe_method", "method_body"],
    )


# =========================================================================
# Search
# =========================================================================

def method_search(jar_sha256: str, name_regex: str = "", return_type: str = "",
                  param_type: str = "", annotation: str = "", modifier: str = "",
                  limit: int = 200) -> dict:
    limit = _clamp(limit)
    with open_index(jar_sha256) as conn:
        q = """SELECT DISTINCT m.id, m.name, m.signature, m.return_type, m.modifiers,
                               c.fqn AS class_fqn
                FROM methods m JOIN classes c ON c.id=m.class_id"""
        joins: list[str] = []
        conds: list[str] = []
        params: list[Any] = []
        if annotation:
            joins.append("JOIN annotations a ON a.target_kind='method' AND a.target_id=m.id")
            conds.append("a.name = ?")
            params.append(annotation)
        if return_type:
            conds.append("m.return_type LIKE ?")
            params.append(f"%{return_type}%")
        if param_type:
            conds.append("m.params_json LIKE ?")
            params.append(f"%{param_type}%")
        if modifier:
            conds.append("m.modifiers LIKE ?")
            params.append(f"%{modifier}%")
        if joins:
            q += " " + " ".join(joins)
        if conds:
            q += " WHERE " + " AND ".join(conds)
        q += " ORDER BY c.fqn LIMIT ?"
        params.append(limit + 1)
        rows = conn.execute(q, tuple(params)).fetchall()

    # name_regex is applied in Python — SQLite regex requires an extension.
    if name_regex:
        try:
            pat = re.compile(name_regex)
        except re.error as exc:
            raise ValueError(f"invalid name_regex: {exc}") from exc
        rows = [r for r in rows if pat.search(r["name"])]

    truncated = len(rows) > limit
    data = [
        {
            "method_id": int(r["id"]),
            "class_fqn": r["class_fqn"],
            "name": r["name"],
            "signature": r["signature"],
            "return_type": r["return_type"],
            "modifiers": r["modifiers"],
        }
        for r in rows[:limit]
    ]
    return _env(
        {"name_regex": name_regex, "return_type": return_type,
         "param_type": param_type, "annotation": annotation, "modifier": modifier,
         "limit": limit},
        data, jar_sha256=jar_sha256, truncated=truncated,
        next_hints=["describe_method", "method_body", "callers_of"],
    )


def string_search(jar_sha256: str, substring: str, case_insensitive: bool = True,
                  limit: int = 200) -> dict:
    limit = _clamp(limit)
    with open_index(jar_sha256) as conn:
        if case_insensitive:
            rows = conn.execute(
                """SELECT s.method_id, s.value, s.line, m.signature, c.fqn
                   FROM strings s
                   JOIN methods m ON m.id=s.method_id
                   JOIN classes c ON c.id=m.class_id
                   WHERE LOWER(s.value) LIKE LOWER(?)
                   LIMIT ?""",
                (f"%{substring}%", limit + 1),
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT s.method_id, s.value, s.line, m.signature, c.fqn
                   FROM strings s
                   JOIN methods m ON m.id=s.method_id
                   JOIN classes c ON c.id=m.class_id
                   WHERE s.value LIKE ?
                   LIMIT ?""",
                (f"%{substring}%", limit + 1),
            ).fetchall()
    truncated = len(rows) > limit
    data = [
        {
            "method_id": int(r["method_id"]),
            "class_fqn": r["fqn"],
            "method_sig": r["signature"],
            "value": r["value"],
            "line": int(r["line"]),
        }
        for r in rows[:limit]
    ]
    return _env(
        {"substring": substring, "case_insensitive": case_insensitive, "limit": limit},
        data, jar_sha256=jar_sha256, truncated=truncated,
        next_hints=["method_body", "describe_method"],
    )


# =========================================================================
# Convenience bundles
# =========================================================================

_SINK_RULES = {
    "sql":              {"callee_names": ["executeQuery", "executeUpdate", "execute", "prepareStatement"]},
    "command_exec":     {"callee_names": ["exec", "start"], "string_markers": ["Runtime.getRuntime", "ProcessBuilder"]},
    "reflection":       {"callee_names": ["invoke", "newInstance", "getDeclaredMethod"], "string_markers": ["Class.forName"]},
    "deserialization":  {"callee_names": ["readObject", "readUnshared"], "string_markers": ["ObjectInputStream", "enableDefaultTyping", "XMLDecoder"]},
    "file_write":       {"callee_names": ["write", "writeBytes", "writeString"], "string_markers": ["FileOutputStream", "Files.write"]},
    "http_outbound":    {"callee_names": ["send", "newCall", "openConnection", "execute"]},
    "crypto_weak":      {"string_markers": ["DES", "RC4", "MD5", "SHA1"]},
    "jni":              {"callee_names": ["loadLibrary", "load"]},
}

_SOURCE_RULES = {
    "ui_input":       {"callee_names": ["getText", "getPassword", "getSelectedItem"]},
    "file_read":      {"callee_names": ["readLine", "readAllBytes", "readString"], "string_markers": ["FileInputStream"]},
    "socket_read":    {"callee_names": ["read", "readLine"], "string_markers": ["Socket.getInputStream"]},
    "arg_main":       {"category": "main"},
    "prefs_read":     {"callee_names": ["get", "getInt", "getBoolean"], "string_markers": ["Preferences.userRoot"]},
    "clipboard_read": {"callee_names": ["getData", "getContents"], "string_markers": ["Toolkit.getDefaultToolkit"]},
}


def _rule_matches(conn: sqlite3.Connection, rules: dict, limit: int) -> list[sqlite3.Row]:
    ids: set[int] = set()
    for cname in rules.get("callee_names", []):
        for r in conn.execute("SELECT DISTINCT caller_id FROM calls WHERE callee_name=? LIMIT ?",
                              (cname, limit)):
            ids.add(int(r["caller_id"]))
    for marker in rules.get("string_markers", []):
        for r in conn.execute("SELECT DISTINCT method_id FROM strings WHERE value LIKE ? LIMIT ?",
                              (f"%{marker}%", limit)):
            ids.add(int(r["method_id"]))
    if "category" in rules:
        for r in conn.execute("SELECT method_id FROM entry_points WHERE category=? LIMIT ?",
                              (rules["category"], limit)):
            ids.add(int(r["method_id"]))
    if not ids:
        return []
    placeholders = ",".join("?" * len(ids))
    return conn.execute(
        f"""SELECT m.id, m.signature, c.fqn
            FROM methods m JOIN classes c ON c.id=m.class_id
            WHERE m.id IN ({placeholders}) LIMIT ?""",
        (*ids, limit),
    ).fetchall()


def find_sinks(jar_sha256: str, category: str, limit: int = 100) -> dict:
    if category not in _SINK_RULES:
        raise ValueError(f"unknown sink category: {category} (known: {sorted(_SINK_RULES)})")
    limit = _clamp(limit)
    with open_index(jar_sha256) as conn:
        rows = _rule_matches(conn, _SINK_RULES[category], limit + 1)
    truncated = len(rows) > limit
    data = [{"method_id": int(r["id"]), "class_fqn": r["fqn"],
             "method_sig": r["signature"], "sink_kind": category} for r in rows[:limit]]
    return _env({"category": category, "limit": limit}, data,
                jar_sha256=jar_sha256, truncated=truncated,
                next_hints=["callers_of", "trace_calls", "method_body"])


def find_sources(jar_sha256: str, category: str, limit: int = 100) -> dict:
    if category not in _SOURCE_RULES:
        raise ValueError(f"unknown source category: {category} (known: {sorted(_SOURCE_RULES)})")
    limit = _clamp(limit)
    with open_index(jar_sha256) as conn:
        rows = _rule_matches(conn, _SOURCE_RULES[category], limit + 1)
    truncated = len(rows) > limit
    data = [{"method_id": int(r["id"]), "class_fqn": r["fqn"],
             "method_sig": r["signature"], "source_kind": category} for r in rows[:limit]]
    return _env({"category": category, "limit": limit}, data,
                jar_sha256=jar_sha256, truncated=truncated,
                next_hints=["callees_of", "trace_calls"])
