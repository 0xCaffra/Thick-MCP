"""Framework detection, obfuscation score, and manifest parsing.

Framework detection runs over the index (import statements folded into
`classes.implements_json` / annotations / string literals). Obfuscation score is
the fraction of classes with short simple names, clamped.

Manifest parsing is independent of decompilation — reads META-INF/MANIFEST.MF
straight from the archive zip, which lets us return `main_class` before the
(slow) decompile is done.
"""
from __future__ import annotations

import sqlite3
import zipfile
from pathlib import Path


_FRAMEWORK_MARKERS = {
    # name → (match_in_strings OR annotation OR implements)
    "swing":              [("string", "javax.swing"), ("string", "JFrame")],
    "javafx":             [("string", "javafx."), ("annotation", "FXML")],
    "awt":                [("string", "java.awt.")],
    "jackson-databind":   [("string", "com.fasterxml.jackson"), ("string", "ObjectMapper")],
    "gson":               [("string", "com.google.gson")],
    "snakeyaml":          [("string", "org.yaml.snakeyaml")],
    "okhttp3":            [("string", "okhttp3."), ("string", "OkHttpClient")],
    "apache-httpclient":  [("string", "org.apache.http")],
    "jdbc":               [("string", "jdbc:")],
    "h2":                 [("string", "jdbc:h2:")],
    "sqlite":             [("string", "jdbc:sqlite:")],
    "derby":              [("string", "jdbc:derby:")],
    "bouncycastle":       [("string", "org.bouncycastle")],
    "log4j":              [("string", "org.apache.log4j"), ("string", "org.apache.logging.log4j")],
    "slf4j":              [("string", "org.slf4j")],
    "guava":              [("string", "com.google.common")],
    "netty":              [("string", "io.netty.")],
    "rmi":                [("string", "java.rmi.")],
    "jna":                [("string", "com.sun.jna")],
    "lombok":             [("annotation", "Data"), ("annotation", "Getter"), ("annotation", "Builder")],
    "jaxb":               [("string", "javax.xml.bind"), ("string", "jakarta.xml.bind")],
}


def detect_frameworks(conn: sqlite3.Connection) -> list[str]:
    hit: set[str] = set()
    for name, markers in _FRAMEWORK_MARKERS.items():
        for kind, needle in markers:
            if kind == "string":
                row = conn.execute(
                    "SELECT 1 FROM strings WHERE value LIKE ? LIMIT 1",
                    (f"%{needle}%",),
                ).fetchone()
                if row:
                    hit.add(name)
                    break
            elif kind == "annotation":
                row = conn.execute(
                    "SELECT 1 FROM annotations WHERE name=? LIMIT 1", (needle,)
                ).fetchone()
                if row:
                    hit.add(name)
                    break
            elif kind == "implements":
                row = conn.execute(
                    "SELECT 1 FROM classes WHERE implements_json LIKE ? LIMIT 1",
                    (f"%{needle}%",),
                ).fetchone()
                if row:
                    hit.add(name)
                    break
    return sorted(hit)


def obfuscation_score(conn: sqlite3.Connection) -> float:
    total = conn.execute("SELECT COUNT(*) AS n FROM classes").fetchone()["n"]
    if not total:
        return 0.0
    short = conn.execute(
        "SELECT COUNT(*) AS n FROM classes WHERE LENGTH(simple_name) <= 2"
    ).fetchone()["n"]
    return round(min(1.0, short / total), 3)


# ---- MANIFEST.MF ----

def read_manifest(jar_path: Path) -> dict[str, str | int | bool]:
    """Return a dict with Main-Class, Java version, signing flag, entry count."""
    out: dict[str, str | int | bool] = {
        "main_class": "",
        "java_version": "",
        "signed": False,
        "built_at": "",
        "entry_count": 0,
    }
    with zipfile.ZipFile(jar_path) as zf:
        names = zf.namelist()
        out["entry_count"] = len(names)
        out["signed"] = any(
            n.startswith("META-INF/") and n.upper().endswith((".RSA", ".DSA", ".EC", ".SF"))
            for n in names
        )
        if "META-INF/MANIFEST.MF" in names:
            raw = zf.read("META-INF/MANIFEST.MF").decode("utf-8", errors="replace")
            # MANIFEST.MF supports continuation lines (next line starts with space).
            lines: list[str] = []
            for ln in raw.splitlines():
                if ln.startswith(" ") and lines:
                    lines[-1] += ln[1:]
                else:
                    lines.append(ln)
            kv: dict[str, str] = {}
            for ln in lines:
                if ":" in ln:
                    k, v = ln.split(":", 1)
                    kv[k.strip()] = v.strip()
            out["main_class"] = kv.get("Main-Class", "")
            out["java_version"] = kv.get("Build-Jdk-Spec") or kv.get("Build-Jdk") or ""
            out["built_at"] = kv.get("Built-On") or kv.get("Build-Time") or ""
    return out
