"""Entry-point classifier for desktop Java.

Runs as a post-pass over the populated index DB. Writes rows into `entry_points`
with a category (see docs/jadx-mcp-spec.md §5), a human-readable reason, and a
confidence score in [0.0, 1.0].

The classifier is syntactic. It never tries to prove reachability; it just says
"this method is shaped like a <category> entry point". The planner is expected
to confirm with `method_body` + `callers_of` before filing a finding.
"""
from __future__ import annotations

import sqlite3
from typing import Iterable


# Each rule is a (category, confidence, reason_template, matcher).
# Matcher is applied inside `classify(conn)` below. Rules are ordered — first
# match on a given method wins (that's what `INSERT OR IGNORE` enforces via the
# UNIQUE guard on (method_id, category)).

UI_LISTENER_METHODS = {
    # java.awt.event
    ("actionPerformed", "ActionListener"),
    ("mouseClicked", "MouseListener"),
    ("mousePressed", "MouseListener"),
    ("mouseReleased", "MouseListener"),
    ("keyPressed", "KeyListener"),
    ("keyReleased", "KeyListener"),
    ("itemStateChanged", "ItemListener"),
    ("focusGained", "FocusListener"),
    ("focusLost", "FocusListener"),
    ("windowClosing", "WindowListener"),
    ("windowOpened", "WindowListener"),
    # javax.swing.event
    ("stateChanged", "ChangeListener"),
    ("valueChanged", "ListSelectionListener"),
    ("tableChanged", "TableModelListener"),
    # javafx.event.EventHandler
    ("handle", "EventHandler"),
    # drag & drop
    ("drop", "DropTargetListener"),
    ("dragEnter", "DropTargetListener"),
}

DESERIALIZATION_OVERRIDES = {
    "readObject", "readResolve", "readExternal",
}

# string-literal hits inside a method body make it a (category) entry-point user
STRING_MARKERS = [
    ("deserialization", 0.6, "references ObjectMapper.enableDefaultTyping", "enableDefaultTyping"),
    ("deserialization", 0.6, "references XMLDecoder", "XMLDecoder"),
    ("deserialization", 0.5, "references SnakeYAML unsafe load", "yaml.load"),
    ("network_outbound", 0.7, "references HttpClient.send", "HttpClient"),
    ("network_outbound", 0.7, "references OkHttpClient", "OkHttpClient"),
    ("network_outbound", 0.6, "references URL.openConnection", "openConnection"),
    ("network_outbound", 0.6, "references SSLContext.init", "SSLContext"),
    ("local_persistence", 0.8, "references JDBC H2 URL", "jdbc:h2:"),
    ("local_persistence", 0.8, "references JDBC SQLite URL", "jdbc:sqlite:"),
    ("local_persistence", 0.8, "references JDBC Derby URL", "jdbc:derby:"),
    ("local_persistence", 0.5, "references Preferences.userRoot", "Preferences"),
    ("ipc", 0.7, "references RMI registry", "LocateRegistry"),
    ("ipc", 0.6, "references ServerSocket", "ServerSocket"),
    ("jni", 0.9, "loads a native library", "loadLibrary"),
    ("jni", 0.9, "loads a native library", "System.load"),
    ("crypto_init", 0.8, "Cipher.getInstance", "Cipher.getInstance"),
    ("crypto_init", 0.7, "KeyStore.load", "KeyStore"),
    ("crypto_init", 0.7, "MessageDigest.getInstance", "MessageDigest"),
    ("crypto_init", 0.7, "Mac.getInstance", "Mac.getInstance"),
    ("file_io_handler", 0.5, "JFileChooser.showOpenDialog", "showOpenDialog"),
]

# Callee-name based markers (via the calls table, resolver-independent).
CALLEE_MARKERS = [
    ("network_outbound", 0.6, "calls newCall()", "newCall"),
    ("network_outbound", 0.5, "calls openConnection()", "openConnection"),
    ("deserialization", 0.7, "calls readObject()", "readObject"),
    ("crypto_init", 0.7, "calls getInstance() (crypto)", "getInstance"),  # noisy; keep confidence modest
    ("jni", 0.9, "calls loadLibrary()", "loadLibrary"),
]


def classify(conn: sqlite3.Connection, *, main_class: str | None) -> dict[str, int]:
    """Populate the entry_points table. Returns per-category counts."""
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_ep_method_cat ON entry_points(method_id, category)"
    )

    counts: dict[str, int] = {}

    # ---- main() ----
    for row in conn.execute(
        """SELECT m.id AS mid, c.fqn AS cfqn
           FROM methods m JOIN classes c ON c.id = m.class_id
           WHERE m.name='main' AND m.is_static=1 AND m.params_json LIKE '%String[]%'"""
    ):
        reason = "public static void main(String[])"
        confidence = 1.0 if main_class and row["cfqn"] == main_class else 0.8
        _insert_ep(conn, row["mid"], "main", reason, confidence, counts)

    # ---- UI listener methods ----
    for method_name, listener_hint in UI_LISTENER_METHODS:
        # Match on method name and either (a) implementing a class whose name contains the listener hint
        # (b) having an @Override annotation.
        for row in conn.execute(
            """SELECT m.id AS mid, c.implements_json AS impls
               FROM methods m JOIN classes c ON c.id = m.class_id
               WHERE m.name = ?""",
            (method_name,),
        ):
            impls = row["impls"] or "[]"
            if listener_hint in impls:
                _insert_ep(conn, row["mid"], "ui_handler",
                           f"overrides {listener_hint}.{method_name}", 1.0, counts)
            else:
                # Structural match — method name only.
                _insert_ep(conn, row["mid"], "ui_handler",
                           f"name matches {listener_hint}.{method_name}", 0.5, counts)

    # ---- @FXML methods ----
    for row in conn.execute(
        """SELECT a.target_id AS mid
           FROM annotations a
           WHERE a.target_kind='method' AND a.name='FXML'"""
    ):
        _insert_ep(conn, row["mid"], "ui_handler", "@FXML annotated", 1.0, counts)

    # ---- deserialization overrides ----
    for name in DESERIALIZATION_OVERRIDES:
        for row in conn.execute("SELECT id FROM methods WHERE name=?", (name,)):
            _insert_ep(conn, row["id"], "deserialization",
                       f"overrides {name}()", 0.9, counts)

    # ---- string-literal markers (inside method bodies) ----
    for cat, conf, reason, needle in STRING_MARKERS:
        for row in conn.execute(
            "SELECT DISTINCT method_id FROM strings WHERE value LIKE ?",
            (f"%{needle}%",),
        ):
            _insert_ep(conn, row["method_id"], cat, reason, conf, counts)

    # ---- callee-name markers ----
    for cat, conf, reason, name in CALLEE_MARKERS:
        for row in conn.execute(
            "SELECT DISTINCT caller_id FROM calls WHERE callee_name=?",
            (name,),
        ):
            _insert_ep(conn, row["caller_id"], cat, reason, conf, counts)

    # ---- native methods / System.loadLibrary classes ----
    for row in conn.execute(
        "SELECT id FROM methods WHERE modifiers LIKE '%native%'"
    ):
        _insert_ep(conn, row["id"], "jni", "declares a native method", 0.95, counts)

    conn.commit()
    return counts


def _insert_ep(conn: sqlite3.Connection, method_id: int, category: str,
               reason: str, confidence: float, counts: dict[str, int]) -> None:
    cur = conn.execute(
        """INSERT OR IGNORE INTO entry_points(method_id, category, reason, confidence)
           VALUES (?,?,?,?)""",
        (method_id, category, reason, float(confidence)),
    )
    if cur.rowcount:
        counts[category] = counts.get(category, 0) + 1


def category_counts(conn: sqlite3.Connection) -> dict[str, int]:
    out: dict[str, int] = {}
    for row in conn.execute("SELECT category, COUNT(*) AS n FROM entry_points GROUP BY category"):
        out[row["category"]] = int(row["n"])
    return out
