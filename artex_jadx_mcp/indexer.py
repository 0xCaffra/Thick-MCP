"""Tree-sitter-java walk → SQLite index.

One instance per decompiled tree. Parses every *.java file in a single pass,
inserts rows in batched transactions, then runs a syntactic resolver that
best-effort fills `calls.callee_id` and `field_accesses.field_id` for intra-jar
references.

Design notes:

- The parser tolerates partial source. jadx sometimes emits unparseable
  constructs; we log those files to `meta` as `parse_failures` but keep going.
- We do NOT attempt virtual-dispatch resolution. A call is "resolved" only when
  the receiver type is syntactically determinable (this-calls, calls on fields
  whose declared type is a class in this jar, static calls on known class
  names). Everything else stays unresolved — the planner can still ask about
  `callee_name` directly.
- All string literals in method bodies are recorded, truncated to 2000 chars.
  Literal-concatenation (`"a" + "b"`) is not folded; each fragment is one row.
"""
from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:
    import tree_sitter_java
    from tree_sitter import Language, Parser
except ImportError as exc:  # pragma: no cover
    raise RuntimeError(
        "tree-sitter / tree-sitter-java not installed. Run `pip install -e .` in the MCP root."
    ) from exc

log = logging.getLogger(__name__)

_JAVA_LANGUAGE = Language(tree_sitter_java.language())

# Node-type sets used repeatedly.
_TYPE_DECL_NODES = {
    "class_declaration",
    "interface_declaration",
    "enum_declaration",
    "record_declaration",
    "annotation_type_declaration",
}
_MEMBER_METHOD_NODES = {"method_declaration", "constructor_declaration"}

_MAX_STRING_CHARS = 2000
_MAX_INIT_CHARS = 500


# ---------- parsed-file intermediate state ----------

@dataclass
class _ParsedFile:
    file_path: str  # relative to decompile_dir
    package: str = ""
    imports: list[str] = field(default_factory=list)  # fully-qualified imports
    # Short-name → fqn map built from imports. "ObjectMapper" → "com.fasterxml.jackson.databind.ObjectMapper"
    import_map: dict[str, str] = field(default_factory=dict)


def _node_text(node, source: bytes) -> str:
    return source[node.start_byte:node.end_byte].decode("utf-8", errors="replace")


def _lineno(node) -> int:
    """tree-sitter uses 0-indexed rows; we store 1-indexed."""
    return node.start_point[0] + 1


def _end_lineno(node) -> int:
    return node.end_point[0] + 1


# ---------- Indexer ----------

class Indexer:
    def __init__(self, conn: sqlite3.Connection, decompile_dir: Path) -> None:
        self.conn = conn
        self.root = decompile_dir.resolve()
        self.parser = Parser(_JAVA_LANGUAGE)

        # Caches to avoid round-tripping the DB.
        self._package_ids: dict[str, int] = {}
        self._class_ids_by_fqn: dict[str, int] = {}
        # Per-class fields: class_id → {field_name: field_id}
        self._fields_by_class: dict[int, dict[str, int]] = {}
        # Per-class methods list: class_id → list of (method_id, name, param_count)
        self._methods_by_class: dict[int, list[tuple[int, str, int]]] = {}
        # Field declared type (per method, best-effort) — populated per-method during walk.

        self._parse_failures: list[str] = []
        self._partial = False

    # ---- public entrypoint ----

    def index_tree(self) -> dict[str, Any]:
        """Walk every *.java file under the decompile root. Returns summary."""
        java_files = sorted(self.root.rglob("*.java"))
        total = len(java_files)
        log.info("indexing %d java files under %s", total, self.root)

        for path in java_files:
            try:
                self._index_file(path)
            except Exception as exc:
                self._parse_failures.append(str(path.relative_to(self.root)))
                self._partial = True
                log.debug("parse failed on %s: %s", path, exc)

        self.conn.commit()

        self._refresh_package_counts()
        self._resolve_calls_pass()
        self._resolve_field_accesses_pass()
        self.conn.commit()

        meta = {
            "file_count": total,
            "parse_failures": len(self._parse_failures),
            "partial": self._partial,
        }
        self.conn.execute(
            "INSERT OR REPLACE INTO meta(key,value) VALUES ('index_summary', ?)",
            (json.dumps(meta),),
        )
        self.conn.commit()
        return meta

    # ---- file-level ----

    def _index_file(self, path: Path) -> None:
        source = path.read_bytes()
        tree = self.parser.parse(source)
        root = tree.root_node

        pf = _ParsedFile(file_path=str(path.relative_to(self.root)).replace("\\", "/"))

        # Pass 1: package + imports (top-level only).
        for child in root.children:
            if child.type == "package_declaration":
                ident = child.child_by_field_name("name") or _first_child_of_types(
                    child, {"scoped_identifier", "identifier"}
                )
                if ident is not None:
                    pf.package = _node_text(ident, source).strip()
            elif child.type == "import_declaration":
                ident = _first_child_of_types(child, {"scoped_identifier", "identifier"})
                if ident is not None:
                    imp = _node_text(ident, source).strip()
                    pf.imports.append(imp)
                    short = imp.rsplit(".", 1)[-1]
                    pf.import_map[short] = imp

        # Pass 2: top-level type declarations.
        for child in root.named_children:
            if child.type in _TYPE_DECL_NODES:
                self._index_type_decl(child, source, pf, enclosing_fqn=None)

    # ---- type declarations ----

    def _index_type_decl(self, node, source: bytes, pf: _ParsedFile, *, enclosing_fqn: str | None) -> int:
        name_node = node.child_by_field_name("name") or _first_child_of_type(node, "identifier")
        if name_node is None:
            # Anonymous — treat as skipped for indexing purposes.
            return -1
        simple = _node_text(name_node, source)
        if enclosing_fqn:
            fqn = f"{enclosing_fqn}${simple}"
        else:
            fqn = f"{pf.package}.{simple}" if pf.package else simple

        kind = {
            "class_declaration": "class",
            "interface_declaration": "interface",
            "enum_declaration": "enum",
            "record_declaration": "record",
            "annotation_type_declaration": "annotation",
        }[node.type]

        mods = self._extract_modifiers(node, source)
        extends_fqn, implements = self._extract_inheritance(node, source, pf)
        pkg_id = self._ensure_package(pf.package)

        cur = self.conn.execute(
            """INSERT OR IGNORE INTO classes
               (fqn, simple_name, package_id, kind, modifiers, extends_fqn, implements_json,
                file_path, start_line, end_line, loc)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (fqn, simple, pkg_id, kind, " ".join(mods), extends_fqn,
             json.dumps(implements), pf.file_path,
             _lineno(node), _end_lineno(node),
             max(1, _end_lineno(node) - _lineno(node) + 1)),
        )
        if cur.lastrowid:
            class_id = cur.lastrowid
        else:
            row = self.conn.execute(
                "SELECT id FROM classes WHERE fqn=?", (fqn,)
            ).fetchone()
            class_id = int(row["id"])
        self._class_ids_by_fqn[fqn] = class_id

        # Class-level annotations.
        for ann in _collect_annotations(node, source):
            self.conn.execute(
                "INSERT INTO annotations(target_kind,target_id,name,value_json,line) "
                "VALUES ('class',?,?,?,?)",
                (class_id, ann["name"], json.dumps(ann["args"]), ann["line"]),
            )

        # Walk members.
        body = node.child_by_field_name("body")
        if body is not None:
            for member in body.named_children:
                if member.type in _TYPE_DECL_NODES:
                    self._index_type_decl(member, source, pf, enclosing_fqn=fqn)
                elif member.type == "field_declaration":
                    self._index_field(member, source, class_id)
                elif member.type in _MEMBER_METHOD_NODES:
                    self._index_method(member, source, class_id, pf, enclosing_fqn=fqn)
                elif member.type == "enum_body_declarations":
                    for inner in member.named_children:
                        if inner.type in _MEMBER_METHOD_NODES:
                            self._index_method(inner, source, class_id, pf, enclosing_fqn=fqn)
                        elif inner.type == "field_declaration":
                            self._index_field(inner, source, class_id)
                        elif inner.type in _TYPE_DECL_NODES:
                            self._index_type_decl(inner, source, pf, enclosing_fqn=fqn)

        return class_id

    def _extract_modifiers(self, node, source: bytes) -> list[str]:
        mods: list[str] = []
        for c in node.named_children:
            if c.type == "modifiers":
                for m in c.children:
                    text = _node_text(m, source)
                    # tree-sitter emits bare keywords; annotations also live under modifiers.
                    if m.type in {"annotation", "marker_annotation"}:
                        continue
                    if text and text.strip() and text[:1].isalpha():
                        mods.append(text.strip())
                break
        return mods

    def _extract_inheritance(self, node, source: bytes, pf: _ParsedFile) -> tuple[str | None, list[str]]:
        extends_fqn = None
        implements: list[str] = []
        for c in node.named_children:
            if c.type == "superclass":
                type_node = _first_child_of_type(c, "type_identifier") or _first_child_of_type(c, "scoped_type_identifier")
                if type_node is not None:
                    extends_fqn = self._resolve_type_name(_node_text(type_node, source), pf)
            elif c.type in {"super_interfaces", "extends_interfaces"}:
                for t in _descendants_of_types(c, {"type_identifier", "scoped_type_identifier"}):
                    implements.append(self._resolve_type_name(_node_text(t, source), pf))
        return extends_fqn, implements

    def _resolve_type_name(self, name: str, pf: _ParsedFile) -> str:
        name = name.split("<", 1)[0].strip()  # drop generics
        if "." in name:
            return name
        if name in pf.import_map:
            return pf.import_map[name]
        if pf.package:
            return f"{pf.package}.{name}"
        return name

    # ---- fields ----

    def _index_field(self, node, source: bytes, class_id: int) -> None:
        mods = self._extract_modifiers(node, source)
        type_node = node.child_by_field_name("type")
        type_text = _node_text(type_node, source) if type_node else ""

        # A single field_declaration can declare many names: `int a, b, c;`
        for decl in _children_of_type(node, "variable_declarator"):
            name_node = decl.child_by_field_name("name") or _first_child_of_type(decl, "identifier")
            if name_node is None:
                continue
            name = _node_text(name_node, source)
            init_node = decl.child_by_field_name("value")
            init_text = _node_text(init_node, source)[:_MAX_INIT_CHARS] if init_node else None

            cur = self.conn.execute(
                """INSERT INTO fields(class_id,name,type,modifiers,initializer,line)
                   VALUES (?,?,?,?,?,?)""",
                (class_id, name, type_text.strip(), " ".join(mods), init_text, _lineno(decl)),
            )
            field_id = cur.lastrowid
            self._fields_by_class.setdefault(class_id, {})[name] = field_id

            for ann in _collect_annotations(node, source):
                self.conn.execute(
                    "INSERT INTO annotations(target_kind,target_id,name,value_json,line) "
                    "VALUES ('field',?,?,?,?)",
                    (field_id, ann["name"], json.dumps(ann["args"]), ann["line"]),
                )

    # ---- methods ----

    def _index_method(self, node, source: bytes, class_id: int, pf: _ParsedFile, *, enclosing_fqn: str) -> None:
        is_ctor = node.type == "constructor_declaration"
        name_node = node.child_by_field_name("name") or _first_child_of_type(node, "identifier")
        name = _node_text(name_node, source) if name_node else ("<init>" if is_ctor else "<unknown>")
        return_type_node = node.child_by_field_name("type") if not is_ctor else None
        return_type = _node_text(return_type_node, source).strip() if return_type_node else ("<init>" if is_ctor else "void")

        params = self._extract_params(node, source)
        params_repr = ",".join(p["type"] for p in params)
        signature = f"{name}({params_repr}):{return_type}" if not is_ctor else f"{name}({params_repr})"

        mods = self._extract_modifiers(node, source)
        is_static = int("static" in mods)

        cur = self.conn.execute(
            """INSERT INTO methods
               (class_id,name,signature,return_type,params_json,modifiers,is_ctor,is_static,
                start_line,end_line,loc,cyclomatic)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (class_id, name, signature, return_type, json.dumps(params), " ".join(mods),
             int(is_ctor), is_static, _lineno(node), _end_lineno(node),
             max(1, _end_lineno(node) - _lineno(node) + 1),
             _approx_cyclomatic(node)),
        )
        method_id = cur.lastrowid
        self._methods_by_class.setdefault(class_id, []).append((method_id, name, len(params)))

        for ann in _collect_annotations(node, source):
            self.conn.execute(
                "INSERT INTO annotations(target_kind,target_id,name,value_json,line) "
                "VALUES ('method',?,?,?,?)",
                (method_id, ann["name"], json.dumps(ann["args"]), ann["line"]),
            )

        body = node.child_by_field_name("body")
        if body is not None:
            # Build a local map of parameter-name → type, and field-name → type (from this class)
            # so receiver types can be inferred for calls/field_access.
            local_types: dict[str, str] = {p["name"]: p["type"] for p in params}
            # Field types are not stored indexed yet at insert time; re-read from DB for this class.
            for row in self.conn.execute(
                "SELECT name,type FROM fields WHERE class_id=?", (class_id,)
            ):
                local_types.setdefault(row["name"], row["type"] or "")

            self._walk_body(body, source, method_id, pf, enclosing_fqn, local_types)

    def _extract_params(self, node, source: bytes) -> list[dict[str, str]]:
        params: list[dict[str, str]] = []
        fp = node.child_by_field_name("parameters") or _first_child_of_type(node, "formal_parameters")
        if fp is None:
            return params
        for p in fp.named_children:
            if p.type == "formal_parameter":
                type_node = p.child_by_field_name("type")
                name_node = p.child_by_field_name("name") or _first_child_of_type(p, "identifier")
                params.append({
                    "type": _node_text(type_node, source).strip() if type_node else "",
                    "name": _node_text(name_node, source).strip() if name_node else "",
                })
            elif p.type == "spread_parameter":
                type_node = _first_child_of_type(p, "type_identifier") or _first_child_of_type(p, "scoped_type_identifier")
                name_node = _first_child_of_type(p, "variable_declarator")
                if name_node is not None:
                    inner = _first_child_of_type(name_node, "identifier")
                    nm = _node_text(inner, source) if inner else ""
                else:
                    nm = ""
                params.append({
                    "type": (_node_text(type_node, source) + "[]") if type_node else "...",
                    "name": nm,
                })
        return params

    # ---- method body walk: calls, field access, strings ----

    def _walk_body(self, body, source: bytes, method_id: int, pf: _ParsedFile,
                   enclosing_fqn: str, local_types: dict[str, str]) -> None:
        # Iterate every descendant once. We care about:
        #   method_invocation, field_access (read), assignment_expression where left is field
        #   string_literal (inside expressions)
        # Keep things in one pass rather than recursion to avoid stack depth on big methods.
        stack = [body]
        while stack:
            n = stack.pop()
            for c in n.children:
                stack.append(c)
            t = n.type
            if t == "method_invocation":
                self._record_call(n, source, method_id, pf, enclosing_fqn, local_types)
            elif t == "object_creation_expression":
                self._record_ctor_call(n, source, method_id, pf)
            elif t == "assignment_expression":
                self._record_assignment(n, source, method_id, local_types)
            elif t == "field_access":
                # Count as read unless parent is the LHS of an assignment (handled in _record_assignment).
                self._record_field_read(n, source, method_id, local_types)
            elif t == "string_literal":
                self._record_string(n, source, method_id)

    def _record_call(self, node, source: bytes, method_id: int, pf: _ParsedFile,
                     enclosing_fqn: str, local_types: dict[str, str]) -> None:
        name_node = node.child_by_field_name("name") or _first_child_of_type(node, "identifier")
        if name_node is None:
            return
        callee_name = _node_text(name_node, source)
        receiver_node = node.child_by_field_name("object")
        receiver_type: str | None = None
        if receiver_node is not None:
            rtext = _node_text(receiver_node, source).strip()
            # Simple cases: `this`, local name, `ClassName`.
            if rtext == "this":
                receiver_type = enclosing_fqn
            elif rtext in local_types:
                receiver_type = self._resolve_type_name(local_types[rtext], pf)
            elif rtext and rtext[0].isupper() and "." not in rtext and "(" not in rtext:
                receiver_type = self._resolve_type_name(rtext, pf)
        else:
            receiver_type = enclosing_fqn  # unqualified call inside the class
        args = node.child_by_field_name("arguments")
        arg_count = len(args.named_children) if args is not None else 0

        self.conn.execute(
            """INSERT INTO calls(caller_id,callee_name,callee_sig_hint,receiver_type,line)
               VALUES (?,?,?,?,?)""",
            (method_id, callee_name, f"{callee_name}({arg_count})", receiver_type, _lineno(node)),
        )

    def _record_ctor_call(self, node, source: bytes, method_id: int, pf: _ParsedFile) -> None:
        type_node = node.child_by_field_name("type")
        if type_node is None:
            return
        type_name = _node_text(type_node, source).split("<", 1)[0].strip()
        resolved = self._resolve_type_name(type_name, pf)
        args = node.child_by_field_name("arguments")
        arg_count = len(args.named_children) if args is not None else 0
        self.conn.execute(
            """INSERT INTO calls(caller_id,callee_name,callee_sig_hint,receiver_type,line)
               VALUES (?,?,?,?,?)""",
            (method_id, "<init>", f"<init>({arg_count})", resolved, _lineno(node)),
        )

    def _record_assignment(self, node, source: bytes, method_id: int, local_types: dict[str, str]) -> None:
        left = node.child_by_field_name("left") or (node.named_children[0] if node.named_children else None)
        if left is None:
            return
        if left.type == "field_access":
            fname_node = left.child_by_field_name("field") or _first_child_of_type(left, "identifier")
            if fname_node is not None:
                self.conn.execute(
                    "INSERT INTO field_accesses(method_id,field_name,kind,line) VALUES (?,?,?,?)",
                    (method_id, _node_text(fname_node, source), "write", _lineno(node)),
                )
        elif left.type == "identifier":
            # Bare identifier assignment — could be a field of `this` or a local.
            name = _node_text(left, source)
            if name in local_types:
                return  # local var, not a field
            self.conn.execute(
                "INSERT INTO field_accesses(method_id,field_name,kind,line) VALUES (?,?,?,?)",
                (method_id, name, "write", _lineno(node)),
            )

    def _record_field_read(self, node, source: bytes, method_id: int, local_types: dict[str, str]) -> None:
        fname_node = node.child_by_field_name("field") or _first_child_of_type(node, "identifier")
        if fname_node is None:
            return
        name = _node_text(fname_node, source)
        self.conn.execute(
            "INSERT INTO field_accesses(method_id,field_name,kind,line) VALUES (?,?,?,?)",
            (method_id, name, "read", _lineno(node)),
        )

    def _record_string(self, node, source: bytes, method_id: int) -> None:
        text = _node_text(node, source)
        # Strip outer quotes if present.
        if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
            text = text[1:-1]
        if not text:
            return
        self.conn.execute(
            "INSERT INTO strings(method_id,value,line) VALUES (?,?,?)",
            (method_id, text[:_MAX_STRING_CHARS], _lineno(node)),
        )

    # ---- resolution passes ----

    def _resolve_calls_pass(self) -> None:
        """Fill `calls.callee_id` where receiver_type matches a class we indexed."""
        # Build lookup maps: (receiver_type, callee_name) -> candidate method ids.
        self.conn.execute(
            """UPDATE calls
               SET callee_id = (
                 SELECT m.id FROM methods m
                 JOIN classes c ON c.id = m.class_id
                 WHERE c.fqn = calls.receiver_type
                   AND m.name = calls.callee_name
                 LIMIT 1
               )
               WHERE callee_id IS NULL AND receiver_type IS NOT NULL"""
        )

    def _resolve_field_accesses_pass(self) -> None:
        """Fill `field_accesses.field_id` for intra-class field references."""
        self.conn.execute(
            """UPDATE field_accesses
               SET field_id = (
                 SELECT f.id FROM fields f
                 JOIN methods m ON m.class_id = f.class_id
                 WHERE m.id = field_accesses.method_id
                   AND f.name = field_accesses.field_name
                 LIMIT 1
               )
               WHERE field_id IS NULL"""
        )

    # ---- package counts ----

    def _ensure_package(self, name: str) -> int:
        if name in self._package_ids:
            return self._package_ids[name]
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO packages(name) VALUES (?)", (name,)
        )
        if cur.lastrowid:
            pkg_id = cur.lastrowid
        else:
            pkg_id = int(self.conn.execute(
                "SELECT id FROM packages WHERE name=?", (name,)
            ).fetchone()["id"])
        self._package_ids[name] = pkg_id
        return pkg_id

    def _refresh_package_counts(self) -> None:
        self.conn.execute(
            """UPDATE packages SET class_count = (
                   SELECT COUNT(*) FROM classes WHERE classes.package_id = packages.id
               )"""
        )


# ---------- helpers independent of Indexer state ----------

def _first_child_of_type(node, type_name: str):
    for c in node.children:
        if c.type == type_name:
            return c
    return None


def _first_child_of_types(node, types: set[str]):
    for c in node.children:
        if c.type in types:
            return c
    return None


def _children_of_type(node, type_name: str):
    return [c for c in node.children if c.type == type_name]


def _descendants_of_types(node, types: set[str]):
    out = []
    stack = list(node.children)
    while stack:
        n = stack.pop()
        if n.type in types:
            out.append(n)
        for c in n.children:
            stack.append(c)
    return out


def _collect_annotations(node, source: bytes) -> list[dict[str, Any]]:
    """Annotations directly attached to `node` (searches its immediate modifiers child)."""
    out: list[dict[str, Any]] = []
    for c in node.named_children:
        if c.type == "modifiers":
            for m in c.named_children:
                if m.type in {"annotation", "marker_annotation"}:
                    name_node = _first_child_of_type(m, "identifier") or _first_child_of_type(m, "scoped_identifier")
                    name = _node_text(name_node, source) if name_node else ""
                    args = {}
                    args_node = m.child_by_field_name("arguments")
                    if args_node is not None:
                        args["raw"] = _node_text(args_node, source)[:500]
                    out.append({"name": name, "args": args, "line": _lineno(m)})
            break
    return out


_CYCLOMATIC_TRIGGERS = {
    "if_statement", "for_statement", "while_statement", "do_statement",
    "switch_statement", "catch_clause", "ternary_expression",
    "conditional_expression", "lambda_expression",
    # &&/|| boosts are accounted for via binary_expression with operator check — skipped for phase 1
}


def _approx_cyclomatic(node) -> int:
    count = 1
    stack = [node]
    while stack:
        n = stack.pop()
        for c in n.children:
            stack.append(c)
        if n.type in _CYCLOMATIC_TRIGGERS:
            count += 1
    return count
