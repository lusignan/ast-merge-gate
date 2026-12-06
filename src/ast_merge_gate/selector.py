"""Reverse symbol index and 1-hop fixture/helper test graph resolver."""
from __future__ import annotations

import ast
import os
import re
from collections import defaultdict
from collections.abc import Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from .ast_diff import changed_symbols
from .config import (
    MergeGateConfig,
    compile_glob,
    is_source_file,
    matches_any_glob,
    normalize_posix_rel,
    resolve_contained_path,
)

_IDENT_RE = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]{3,}\b", re.ASCII)
_SHORT_CALL_RE = re.compile(r"\.([A-Za-z_][A-Za-z0-9_]{0,2})\s*\(", re.ASCII)
_DOTTED_RE = re.compile(
    r"\b([A-Za-z_][A-Za-z0-9_]*)(?=\.([A-Za-z_][A-Za-z0-9_]*)\b)",
    re.ASCII,
)
_DOTTED_CHAIN_RE = re.compile(
    r"\b[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+\b",
    re.ASCII,
)
_TARGET_STR_RE = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*$",
    re.ASCII,
)
_PRECEDING_CALL_RE = re.compile(
    r"(?:^|[^A-Za-z0-9_.])([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)\s*$",
    re.ASCII,
)
_KW_ASSIGN_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\s*=$", re.ASCII)
_FROM_HEADER_RE = re.compile(r"^from[ \t]+(\.*[A-Za-z_][A-Za-z0-9_.]*|\.+)[ \t]+import[ \t]+(.*)$")
_STRING_PREFIXES: frozenset[str] = frozenset({"r", "u", "b", "f", "fr", "rf", "br", "rb"})

_SKIP_WALK_DIRS: frozenset[str] = frozenset({
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".agents",
    ".claude",
    "node_modules",
    "build",
    "dist",
})


@dataclass(frozen=True)
class SelectionPlan(Mapping[str, tuple[str, ...]]):
    """Deterministic mapping from selected test files to triggering reasons."""

    selected: tuple[str, ...]
    reasons: dict[str, tuple[str, ...]]
    changed_files: tuple[str, ...]
    changed_symbols: tuple[str, ...]
    full_suite_triggered: bool
    missing_always_run: tuple[str, ...] = ()

    def __getitem__(self, key: str) -> tuple[str, ...]:
        return self.reasons[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self.reasons)

    def __len__(self) -> int:
        return len(self.reasons)

    def to_dict(self) -> dict[str, Any]:
        return {
            "selected": list(self.selected),
            "reasons": {k: list(v) for k, v in self.reasons.items()},
            "changed_files": list(self.changed_files),
            "changed_symbols": list(self.changed_symbols),
            "full_suite_triggered": self.full_suite_triggered,
            "missing_always_run": list(self.missing_always_run),
        }


@dataclass(frozen=True)
class CodeReferences:
    """Actual code symbol references extracted from a Python source file or AST."""

    idents: frozenset[str]
    short_calls: frozenset[str]
    dotted: frozenset[str]
    imported_modules: frozenset[str]


@dataclass(frozen=True)
class _HelperTarget:
    helper_sym: str | None
    helper_mods: tuple[str, ...]


class _CallFrame:
    __slots__ = ("arg0_buf", "arg_index", "cur_buf", "kind", "kw_name", "opener", "saw_arg0_str")

    def __init__(self, opener: str, kind: str | None) -> None:
        self.opener = opener
        self.kind = kind
        self.arg_index = 0
        self.saw_arg0_str = False
        self.kw_name: str | None = None
        self.arg0_buf: list[str] = []
        self.cur_buf: list[str] = []


def _add_dotted_slices(parts: Sequence[str], dotted: set[str]) -> None:
    n = len(parts)
    for i in range(n - 1):
        acc = parts[i]
        for j in range(i + 1, n):
            acc = f"{acc}.{parts[j]}"
            dotted.add(acc)


def _add_module_suffixes(segs: Sequence[str], imported_modules: set[str]) -> None:
    for idx in range(len(segs)):
        imported_modules.add(".".join(segs[idx:]))


def _record_target_string(
    raw: str,
    owner_hint: str | None,
    idents: set[str],
    dotted: set[str],
    imported_modules: set[str],
) -> None:
    if _TARGET_STR_RE.match(raw) is None:
        return
    if "." not in raw:
        if len(raw) >= 4:
            idents.add(raw)
        if owner_hint:
            dotted.add(f"{owner_hint}.{raw}")
        return
    parts = raw.split(".")
    for seg in parts:
        if len(seg) >= 4:
            idents.add(seg)
    _add_dotted_slices(parts, dotted)
    _add_module_suffixes(parts[:-1], imported_modules)


def _expr_owner_hint(expr: ast.expr | None) -> str | None:
    if isinstance(expr, ast.Name):
        return expr.id
    if isinstance(expr, ast.Attribute):
        return expr.attr
    return None


def _expr_str_const(expr: ast.expr | None) -> str | None:
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return expr.value
    return None


def _extract_call_target_strings(
    node: ast.Call,
    idents: set[str],
    dotted: set[str],
    imported_modules: set[str],
) -> None:
    func = node.func
    args = node.args

    if isinstance(func, ast.Attribute):
        attr = func.attr
        if attr in ("setattr", "delattr"):
            kw_map = {kw.arg: kw.value for kw in node.keywords if kw.arg is not None} if node.keywords else {}
            owner_hint = _expr_owner_hint(args[0] if args else kw_map.get("target"))
            s0 = _expr_str_const(args[0]) if args else None
            if s0 is not None and (len(args) >= 2 or attr == "delattr" or "value" in kw_map):
                _record_target_string(s0, None, idents, dotted, imported_modules)
            elif len(args) >= 2:
                s1 = _expr_str_const(args[1])
                if s1 is not None:
                    _record_target_string(s1, owner_hint, idents, dotted, imported_modules)
            if kw_map:
                if s0 is None:
                    st = _expr_str_const(kw_map.get("target"))
                    if st is not None:
                        _record_target_string(st, None, idents, dotted, imported_modules)
                sn = _expr_str_const(kw_map.get("name"))
                if sn is not None:
                    _record_target_string(sn, owner_hint, idents, dotted, imported_modules)
            return

        if attr == "patch":
            s0 = _expr_str_const(args[0]) if args else None
            if s0 is not None:
                _record_target_string(s0, None, idents, dotted, imported_modules)
            elif node.keywords:
                for kw in node.keywords:
                    if kw.arg == "target":
                        st = _expr_str_const(kw.value)
                        if st is not None:
                            _record_target_string(st, None, idents, dotted, imported_modules)
                        break
            return

        if attr == "object" and (
            (isinstance(func.value, ast.Name) and func.value.id == "patch")
            or (isinstance(func.value, ast.Attribute) and func.value.attr == "patch")
        ):
            kw_map = {kw.arg: kw.value for kw in node.keywords if kw.arg is not None} if node.keywords else {}
            owner_hint = _expr_owner_hint(args[0] if args else kw_map.get("target"))
            s1 = _expr_str_const(args[1]) if len(args) >= 2 else None
            if s1 is not None:
                _record_target_string(s1, owner_hint, idents, dotted, imported_modules)
            else:
                sa = _expr_str_const(kw_map.get("attribute"))
                if sa is not None:
                    _record_target_string(sa, owner_hint, idents, dotted, imported_modules)
            return

        if attr == "usefixtures":
            for arg in args:
                sa = _expr_str_const(arg)
                if sa is not None:
                    _record_target_string(sa, None, idents, dotted, imported_modules)
            return
        return

    if isinstance(func, ast.Name):
        fname = func.id
        if fname in ("setattr", "getattr", "hasattr", "delattr"):
            if len(args) >= 2:
                s1 = _expr_str_const(args[1])
                if s1 is not None:
                    _record_target_string(s1, _expr_owner_hint(args[0]), idents, dotted, imported_modules)
            return

        if fname == "patch":
            s0 = _expr_str_const(args[0]) if args else None
            if s0 is not None:
                _record_target_string(s0, None, idents, dotted, imported_modules)
            elif node.keywords:
                for kw in node.keywords:
                    if kw.arg == "target":
                        st = _expr_str_const(kw.value)
                        if st is not None:
                            _record_target_string(st, None, idents, dotted, imported_modules)
                        break
            return

        if fname == "usefixtures":
            for arg in args:
                sa = _expr_str_const(arg)
                if sa is not None:
                    _record_target_string(sa, None, idents, dotted, imported_modules)
            return


def _unwind_attr_chain(node: ast.Attribute) -> list[str] | None:
    parts: list[str] = [node.attr]
    cur: ast.expr = node.value
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
        parts.reverse()
        return parts
    return None


def _extract_from_ast(tree: ast.AST) -> CodeReferences:
    """Walk ``tree`` collecting only executable code references while ignoring comments/strings."""
    idents: set[str] = set()
    short_calls: set[str] = set()
    dotted: set[str] = set()
    imported_modules: set[str] = set()

    stack: list[ast.AST] = [tree]
    while stack:
        node = stack.pop()

        if isinstance(node, ast.Name):
            if len(node.id) >= 4:
                idents.add(node.id)
            continue

        if isinstance(node, ast.Constant):
            continue

        if isinstance(node, ast.Attribute):
            chain = _unwind_attr_chain(node)
            if chain is not None:
                for seg in chain:
                    if len(seg) >= 4:
                        idents.add(seg)
                _add_dotted_slices(chain, dotted)
            else:
                if len(node.attr) >= 4:
                    idents.add(node.attr)
                stack.append(node.value)
            continue

        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Attribute) and 1 <= len(func.attr) <= 3:
                short_calls.add(func.attr)
            _extract_call_target_strings(node, idents, dotted, imported_modules)
            stack.append(func)
            stack.extend(node.args)
            for kw in node.keywords:
                stack.append(kw.value)
            continue

        if isinstance(node, ast.arg):
            if len(node.arg) >= 4:
                idents.add(node.arg)
            if node.annotation is not None:
                stack.append(node.annotation)
            continue

        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if not node.name.startswith("test_") and len(node.name) >= 4:
                idents.add(node.name)
            stack.extend(ast.iter_child_nodes(node))
            continue

        if isinstance(node, ast.Import):
            for alias in node.names:
                segs = [s for s in alias.name.split(".") if s]
                _add_module_suffixes(segs, imported_modules)
                for seg in segs:
                    if len(seg) >= 4:
                        idents.add(seg)
                _add_dotted_slices(segs, dotted)
                if alias.asname and len(alias.asname) >= 4:
                    idents.add(alias.asname)
            continue

        if isinstance(node, ast.ImportFrom):
            mod_clean = (node.module or "").strip()
            mod_segs = [s for s in mod_clean.split(".") if s]
            _add_module_suffixes(mod_segs, imported_modules)
            for seg in mod_segs:
                if len(seg) >= 4:
                    idents.add(seg)
            _add_dotted_slices(mod_segs, dotted)
            for alias in node.names:
                if alias.name == "*":
                    continue
                sym = alias.name
                if len(sym) >= 4:
                    idents.add(sym)
                if alias.asname and len(alias.asname) >= 4:
                    idents.add(alias.asname)
                if mod_clean:
                    comb = [*mod_segs, sym]
                    _add_module_suffixes(comb, imported_modules)
                    _add_dotted_slices(comb, dotted)
                else:
                    imported_modules.add(sym)
            continue

        stack.extend(ast.iter_child_nodes(node))

    return CodeReferences(
        idents=frozenset(idents),
        short_calls=frozenset(short_calls),
        dotted=frozenset(dotted),
        imported_modules=frozenset(imported_modules),
    )


def _classify_call_name(call_expr: str) -> str | None:
    if call_expr == "patch.object" or call_expr.endswith(".patch.object"):
        return "patch_object"
    if call_expr.endswith(".setattr"):
        return "attr_setattr"
    if call_expr.endswith(".delattr"):
        return "attr_delattr"
    if call_expr in ("setattr", "getattr", "hasattr", "delattr"):
        return "bare_attr"
    if call_expr == "patch" or call_expr.endswith(".patch"):
        return "patch"
    if call_expr == "usefixtures" or call_expr.endswith(".usefixtures"):
        return "usefixtures"
    return None


def _owner_hint_from_text(raw_arg0: str) -> str | None:
    cleaned = raw_arg0.strip()
    if not cleaned or _TARGET_STR_RE.match(cleaned) is None:
        return None
    return cleaned.rsplit(".", 1)[-1]


def _capture_call_frame_string(
    frame: _CallFrame,
    raw_inner: str,
    targets: list[tuple[str, str | None]],
) -> None:
    kind = frame.kind
    if kind is None or _TARGET_STR_RE.match(raw_inner) is None:
        return
    if kind in ("attr_setattr", "attr_delattr"):
        if frame.kw_name is None:
            if frame.arg_index == 0:
                targets.append((raw_inner, None))
                frame.saw_arg0_str = True
            elif frame.arg_index == 1 and not frame.saw_arg0_str:
                targets.append((raw_inner, _owner_hint_from_text("".join(frame.arg0_buf))))
        elif frame.kw_name == "name":
            targets.append((raw_inner, _owner_hint_from_text("".join(frame.arg0_buf))))
        elif frame.kw_name == "target":
            targets.append((raw_inner, None))
        return
    if kind == "bare_attr":
        if frame.kw_name is None and frame.arg_index == 1:
            targets.append((raw_inner, _owner_hint_from_text("".join(frame.arg0_buf))))
        return
    if kind == "patch":
        if (frame.kw_name is None and frame.arg_index == 0) or frame.kw_name == "target":
            targets.append((raw_inner, None))
        return
    if kind == "patch_object":
        if (frame.kw_name is None and frame.arg_index == 1) or frame.kw_name == "attribute":
            targets.append((raw_inner, _owner_hint_from_text("".join(frame.arg0_buf))))
        return
    if kind == "usefixtures" and frame.kw_name is None:
        targets.append((raw_inner, None))


def _strip_comments_and_strings_preserving_targets(
    text: str,
) -> tuple[str, list[tuple[str, str | None]]]:
    """Deterministic Python lexical scrubber stripping comments and prose strings.

    Replaces ``#...`` comments and all string literals (single/double/triple-quoted,
    with escape handling and string prefixes such as ``r``/``f``/``b``/``u``/``rf``)
    with spaces while preserving newlines and capturing string target literals passed
    to dynamic reflection/patching calls.
    """
    out: list[str] = []
    targets: list[tuple[str, str | None]] = []
    frames: list[_CallFrame] = []
    i = 0
    n = len(text)

    while i < n:
        ch = text[i]

        if ch == "#":
            while i < n and text[i] != "\n":
                out.append(" ")
                i += 1
            continue

        if ch in ("'", '"'):
            prefix = ""
            p_len = 0
            if (
                len(out) >= 2
                and (out[-2] + out[-1]).lower() in _STRING_PREFIXES
                and (len(out) == 2 or not (out[-3].isalnum() or out[-3] == "_"))
            ):
                p_len = 2
                prefix = (out[-2] + out[-1]).lower()
            elif (
                len(out) >= 1
                and out[-1].lower() in _STRING_PREFIXES
                and (len(out) == 1 or not (out[-2].isalnum() or out[-2] == "_"))
            ):
                p_len = 1
                prefix = out[-1].lower()

            if p_len:
                out[-p_len:] = [" "] * p_len
                if frames and frames[-1].kind is not None:
                    top_p = frames[-1]
                    if len(top_p.cur_buf) >= p_len:
                        del top_p.cur_buf[-p_len:]
                    if (
                        (top_p.arg_index == 0 and top_p.kw_name is None)
                        or top_p.kw_name == "target"
                    ) and len(top_p.arg0_buf) >= p_len:
                        del top_p.arg0_buf[-p_len:]

            is_triple = text[i : i + 3] == ch * 3
            quote = ch * 3 if is_triple else ch
            q_len = 3 if is_triple else 1
            out.extend(" " * q_len)
            i += q_len
            inner_start = i

            if is_triple:
                while i < n:
                    if text[i] == "\\" and i + 1 < n:
                        out.append(" ")
                        out.append("\n" if text[i + 1] == "\n" else " ")
                        i += 2
                        continue
                    if text[i : i + 3] == quote:
                        inner_end = i
                        out.extend("   ")
                        i += 3
                        break
                    out.append("\n" if text[i] == "\n" else " ")
                    i += 1
                else:
                    inner_end = i
            else:
                while i < n:
                    if text[i] == "\\" and i + 1 < n:
                        out.append(" ")
                        out.append("\n" if text[i + 1] == "\n" else " ")
                        i += 2
                        continue
                    if text[i] == ch:
                        inner_end = i
                        out.append(" ")
                        i += 1
                        break
                    if text[i] == "\n":
                        inner_end = i
                        out.append("\n")
                        i += 1
                        break
                    out.append(" ")
                    i += 1
                else:
                    inner_end = i

            if frames and frames[-1].kind is not None and "f" not in prefix and "b" not in prefix:
                _capture_call_frame_string(frames[-1], text[inner_start:inner_end], targets)
            continue

        if ch in ("(", "[", "{"):
            kind: str | None = None
            if ch == "(":
                tail = "".join(out[-128:])
                m = _PRECEDING_CALL_RE.search(tail)
                if m is not None:
                    kind = _classify_call_name(m.group(1))
            if frames and frames[-1].kind is not None:
                parent = frames[-1]
                parent.cur_buf.append(ch)
                if (parent.arg_index == 0 and parent.kw_name is None) or parent.kw_name == "target":
                    parent.arg0_buf.append(ch)
            frames.append(_CallFrame(ch, kind))
            out.append(ch)
            i += 1
            continue

        if ch in (")", "]", "}"):
            expected = {"(": ")", "[": "]", "{": "}"}
            if frames and expected.get(frames[-1].opener) == ch:
                frames.pop()
            out.append(ch)
            i += 1
            continue

        if frames and frames[-1].kind is not None:
            top = frames[-1]
            if ch == ",":
                top.arg_index += 1
                top.kw_name = None
                top.cur_buf.clear()
            elif ch == "=":
                prev_ch = text[i - 1] if i > 0 else ""
                next_ch = text[i + 1] if i + 1 < n else ""
                if prev_ch not in ("=", "!", "<", ">", ":") and next_ch != "=":
                    m_kw = _KW_ASSIGN_RE.search("".join(top.cur_buf) + "=")
                    if m_kw is not None:
                        top.kw_name = m_kw.group(1)
                        top.cur_buf.clear()
                        if top.arg_index == 0:
                            top.arg0_buf.clear()
                    else:
                        top.cur_buf.append(ch)
                else:
                    top.cur_buf.append(ch)
            else:
                top.cur_buf.append(ch)
                if (top.arg_index == 0 and top.kw_name is None) or top.kw_name == "target":
                    top.arg0_buf.append(ch)

        out.append(ch)
        i += 1

    return "".join(out), targets


def _extract_from_broken_source(text: str) -> CodeReferences:
    """Fallback reference extractor for Python files with syntax errors."""
    scrubbed, captured_targets = _strip_comments_and_strings_preserving_targets(text)
    idents: set[str] = set(_IDENT_RE.findall(scrubbed))
    short_calls: set[str] = set()
    dotted: set[str] = set()
    imported_modules: set[str] = set()

    if "(" in scrubbed and "." in scrubbed:
        short_calls.update(_SHORT_CALL_RE.findall(scrubbed))
    if "." in scrubbed:
        for left, right in _DOTTED_RE.findall(scrubbed):
            dotted.add(f"{left}.{right}")
        for chain in _DOTTED_CHAIN_RE.findall(scrubbed):
            _add_dotted_slices(chain.split("."), dotted)
    if "import" in scrubbed:
        imp_mods, imp_dotted = _extract_imports(scrubbed)
        imported_modules.update(imp_mods)
        dotted.update(imp_dotted)

    for raw_target, owner_hint in captured_targets:
        _record_target_string(raw_target, owner_hint, idents, dotted, imported_modules)

    return CodeReferences(
        idents=frozenset(idents),
        short_calls=frozenset(short_calls),
        dotted=frozenset(dotted),
        imported_modules=frozenset(imported_modules),
    )


def extract_code_references(text: str) -> CodeReferences:
    """Extract executable code symbol references while ignoring comments, docstrings, and prose strings."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return _extract_from_broken_source(text)
    return _extract_from_ast(tree)


def _helper_module_aliases(rel_posix: str) -> tuple[str, ...]:
    """Compute import module aliases for a helper file under ``tests/``."""
    p = PurePosixPath(rel_posix)
    parts = list(p.with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    if not parts:
        return ()
    aliases: list[str] = []
    for idx in range(len(parts)):
        aliases.append(".".join(parts[idx:]))
    return tuple(dict.fromkeys(aliases))


def _strip_comment(line: str) -> str:
    idx = line.find("#")
    return line[:idx] if idx != -1 else line


def _extract_imports(text: str) -> tuple[set[str], set[str]]:
    """Extract imported module aliases and ``module_leaf.symbol`` dotted pairs from ``text``.

    Strips ``# ...`` comments line-by-line before parsing multi-line parenthesized or
    backslash-continued imports so inline comments containing ``)`` or commas never
    truncate subsequent imported symbols or helper modules.
    """
    imported_modules: set[str] = set()
    imported_dotted: set[str] = set()

    lines = text.splitlines()
    i = 0
    n = len(lines)
    while i < n:
        stripped = lines[i].lstrip(" \t")
        i += 1
        if not stripped:
            continue

        if stripped.startswith(("import ", "import\t")):
            clause = _strip_comment(stripped[6:]).strip()
            while clause.endswith("\\") and i < n:
                clause = clause[:-1] + " " + _strip_comment(lines[i]).strip()
                i += 1
            for chunk in clause.split(","):
                mod = chunk.strip().split(" as ", 1)[0].strip()
                if not mod:
                    continue
                segs = [s for s in mod.split(".") if s]
                _add_module_suffixes(segs, imported_modules)
                _add_dotted_slices(segs, imported_dotted)
            continue

        if not stripped.startswith(("from ", "from\t")):
            continue

        header_no_comment = _strip_comment(stripped).rstrip()
        m = _FROM_HEADER_RE.match(header_no_comment)
        if m is None:
            continue

        mod_raw = m.group(1).strip()
        rest = m.group(2).strip()
        if rest.startswith("("):
            after_open = rest[1:]
            close_idx = after_open.find(")")
            if close_idx != -1:
                names_raw = after_open[:close_idx]
            else:
                chunks = [after_open]
                while i < n:
                    nxt = _strip_comment(lines[i])
                    i += 1
                    c_idx = nxt.find(")")
                    if c_idx != -1:
                        chunks.append(nxt[:c_idx])
                        break
                    chunks.append(nxt)
                names_raw = " ".join(chunks)
        else:
            chunks = [rest]
            while chunks[-1].endswith("\\") and i < n:
                chunks[-1] = chunks[-1][:-1]
                chunks.append(_strip_comment(lines[i]).strip())
                i += 1
            names_raw = " ".join(chunks)

        mod_clean = mod_raw.lstrip(".")
        mod_segs = [s for s in mod_clean.split(".") if s]
        _add_module_suffixes(mod_segs, imported_modules)
        _add_dotted_slices(mod_segs, imported_dotted)

        for comma_chunk in names_raw.split(","):
            chunk = comma_chunk.strip()
            if not chunk or chunk == "*":
                continue
            sym = chunk.split(" as ", 1)[0].strip()
            if not sym or not sym.isidentifier():
                continue
            if mod_clean:
                comb = [*mod_segs, sym]
                _add_module_suffixes(comb, imported_modules)
                _add_dotted_slices(comb, imported_dotted)
            else:
                imported_modules.add(sym)

    return imported_modules, imported_dotted


def _collect_assign_names(target: ast.AST) -> list[str]:
    names: list[str] = []
    if isinstance(target, ast.Name):
        names.append(target.id)
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            names.extend(_collect_assign_names(elt))
    elif isinstance(target, ast.Starred):
        names.extend(_collect_assign_names(target.value))
    return names


def _scan_root_dirs(target_root: Path, test_globs: Sequence[str]) -> list[Path]:
    """Return minimal subdirectories to scan for ``test_globs`` plus ``tests/`` helpers."""
    top_dirs: set[str] = set()
    for pat in test_globs:
        norm = normalize_posix_rel(pat)
        first = norm.split("/", 1)[0]
        if not first or any(ch in first for ch in ("*", "?", "[")):
            return [target_root]
        top_dirs.add(first)
    top_dirs.add("tests")
    roots: list[Path] = []
    for name in sorted(top_dirs):
        candidate = target_root / name
        if candidate.is_dir():
            roots.append(candidate)
    return roots


def _walk_python_files(target_root: Path, test_globs: Sequence[str]) -> list[tuple[str, str]]:
    """Walk test/helper roots once and return sorted ``(rel_posix, abs_path)`` pairs."""
    found: list[tuple[str, str]] = []
    root_str = str(target_root)
    sep = os.sep
    for scan_root in _scan_root_dirs(target_root, test_globs):
        for dirpath, dirnames, filenames in os.walk(str(scan_root)):
            dirnames[:] = [d for d in dirnames if d not in _SKIP_WALK_DIRS and not d.endswith(".egg-info")]
            rel_dir = os.path.relpath(dirpath, root_str)
            prefix = "" if rel_dir == "." else rel_dir.replace("\\", "/") + "/"
            for fname in filenames:
                if fname.endswith(".py"):
                    found.append((prefix + fname, dirpath + sep + fname))
    found.sort(key=lambda item: item[0])
    return found


def _read_utf8_file(item: tuple[str, str]) -> tuple[str, str]:
    rel, abs_path = item
    with open(abs_path, "rb") as handle:
        return rel, handle.read().decode("utf-8", "replace")


def _read_files_ordered(items: Sequence[tuple[str, str]]) -> list[tuple[str, str]]:
    """Read ``(rel_posix, abs_path)`` files in parallel on Windows for NTFS syscall throughput."""
    if os.name == "nt" and len(items) >= 32:
        workers = min(8, max(4, (os.cpu_count() or 4) * 2))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            return list(pool.map(_read_utf8_file, items))
    return [_read_utf8_file(item) for item in items]


class SelectorIndex:
    """Single-pass AST code-reference & 1-hop helper graph index over a repository's test suite."""

    def __init__(
        self,
        *,
        test_files: tuple[str, ...],
        ident_to_tests: dict[str, set[str]],
        short_call_to_tests: dict[str, set[str]],
        dotted_to_tests: dict[str, set[str]],
        module_import_to_tests: dict[str, set[str]],
        helper_ident_targets: dict[str, set[_HelperTarget]],
        helper_short_call_targets: dict[str, set[_HelperTarget]],
        helper_dotted_targets: dict[str, set[_HelperTarget]],
        helper_files: tuple[str, ...],
        broken_helpers: tuple[str, ...],
    ) -> None:
        self.test_files = test_files
        self.ident_to_tests = ident_to_tests
        self.short_call_to_tests = short_call_to_tests
        self.dotted_to_tests = dotted_to_tests
        self.module_import_to_tests = module_import_to_tests
        self.helper_ident_targets = helper_ident_targets
        self.helper_short_call_targets = helper_short_call_targets
        self.helper_dotted_targets = helper_dotted_targets
        self.helper_files = helper_files
        self.broken_helpers = broken_helpers

    @classmethod
    def build(cls, target_root: Path, cfg: MergeGateConfig) -> SelectorIndex:
        """Scan all test and helper files under ``target_root`` in a single pass."""
        all_py = _walk_python_files(target_root, cfg.test_globs)
        compiled_test_globs = tuple(compile_glob(pat) for pat in cfg.test_globs)
        test_files_list: list[tuple[str, str]] = []
        helper_files_list: list[tuple[str, str]] = []

        for rel, abs_path in all_py:
            if any(pat.match(rel) is not None for pat in compiled_test_globs):
                test_files_list.append((rel, abs_path))
            elif rel.startswith("tests/"):
                helper_files_list.append((rel, abs_path))

        ident_to_tests: dict[str, set[str]] = defaultdict(set)
        short_call_to_tests: dict[str, set[str]] = defaultdict(set)
        dotted_to_tests: dict[str, set[str]] = defaultdict(set)
        module_import_to_tests: dict[str, set[str]] = defaultdict(set)

        for rel, text in _read_files_ordered(test_files_list):
            refs = extract_code_references(text)
            for tok in refs.idents:
                ident_to_tests[tok].add(rel)
            for short_tok in refs.short_calls:
                short_call_to_tests[short_tok].add(rel)
            for pair in refs.dotted:
                dotted_to_tests[pair].add(rel)
            for mod in refs.imported_modules:
                module_import_to_tests[mod].add(rel)

        helper_ident_targets: dict[str, set[_HelperTarget]] = defaultdict(set)
        helper_short_call_targets: dict[str, set[_HelperTarget]] = defaultdict(set)
        helper_dotted_targets: dict[str, set[_HelperTarget]] = defaultdict(set)
        broken_helpers: list[str] = []

        for rel, abs_path in helper_files_list:
            with open(abs_path, "rb") as handle:
                text = handle.read().decode("utf-8", "replace")
            aliases = _helper_module_aliases(rel)
            try:
                tree = ast.parse(text)
            except (SyntaxError, ValueError):
                broken_helpers.append(rel)
                continue

            for stmt in tree.body:
                targets: list[_HelperTarget] = []
                if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    targets.append(_HelperTarget(helper_sym=stmt.name, helper_mods=aliases))
                elif isinstance(stmt, ast.Assign):
                    names = [n for t in stmt.targets for n in _collect_assign_names(t)]
                    if names:
                        for name in names:
                            targets.append(_HelperTarget(helper_sym=name, helper_mods=aliases))
                    else:
                        targets.append(_HelperTarget(helper_sym=None, helper_mods=aliases))
                elif isinstance(stmt, ast.AnnAssign):
                    names = _collect_assign_names(stmt.target)
                    if names:
                        for name in names:
                            targets.append(_HelperTarget(helper_sym=name, helper_mods=aliases))
                    else:
                        targets.append(_HelperTarget(helper_sym=None, helper_mods=aliases))
                else:
                    targets.append(_HelperTarget(helper_sym=None, helper_mods=aliases))

                refs = _extract_from_ast(stmt)
                for target in targets:
                    for tok in refs.idents:
                        helper_ident_targets[tok].add(target)
                    for short_tok in refs.short_calls:
                        helper_short_call_targets[short_tok].add(target)
                    for pair in refs.dotted:
                        helper_dotted_targets[pair].add(target)

        return cls(
            test_files=tuple(rel for rel, _ in test_files_list),
            ident_to_tests=dict(ident_to_tests),
            short_call_to_tests=dict(short_call_to_tests),
            dotted_to_tests=dict(dotted_to_tests),
            module_import_to_tests=dict(module_import_to_tests),
            helper_ident_targets=dict(helper_ident_targets),
            helper_short_call_targets=dict(helper_short_call_targets),
            helper_dotted_targets=dict(helper_dotted_targets),
            helper_files=tuple(rel for rel, _ in helper_files_list),
            broken_helpers=tuple(broken_helpers),
        )

    def _direct_tests_for_symbol(self, sym: str) -> set[str]:
        if "." in sym:
            return set(self.dotted_to_tests.get(sym, ()))
        if len(sym) >= 4:
            return set(self.ident_to_tests.get(sym, ()))
        return set(self.short_call_to_tests.get(sym, ()))

    def _helper_targets_for_symbol(self, sym: str) -> set[_HelperTarget]:
        if "." in sym:
            return set(self.helper_dotted_targets.get(sym, ()))
        if len(sym) >= 4:
            return set(self.helper_ident_targets.get(sym, ()))
        return set(self.helper_short_call_targets.get(sym, ()))

    def resolve_symbol(self, sym: str) -> set[str]:
        """Return all test files referencing ``sym`` directly or via 1-hop test helpers."""
        matched = self._direct_tests_for_symbol(sym)
        for target in self._helper_targets_for_symbol(sym):
            if target.helper_sym is not None:
                matched.update(self._direct_tests_for_symbol(target.helper_sym))
            for h_mod in target.helper_mods:
                matched.update(self.module_import_to_tests.get(h_mod, ()))
        return matched


def select_tests_for_changes(
    target_root: Path,
    file_diffs: Mapping[str, tuple[str | None, str | None]],
    cfg: MergeGateConfig,
    *,
    index: SelectorIndex | None = None,
) -> SelectionPlan:
    """Build a deterministic :class:`SelectionPlan` for a mapping of changed files.

    ``file_diffs`` maps each changed POSIX relative path to ``(old_src, new_src)``.
    """
    idx = index if index is not None else SelectorIndex.build(target_root, cfg)
    reasons_map: dict[str, set[str]] = defaultdict(set)
    changed_files_sorted = tuple(sorted(normalize_posix_rel(p) for p in file_diffs))
    all_changed_symbols: set[str] = set()
    full_suite = bool(idx.broken_helpers)

    missing_always_run: list[str] = []
    for rel in cfg.always_run:
        contained = resolve_contained_path(target_root, rel)
        if contained is not None and contained[1].is_file():
            reasons_map[contained[0]].add("always_run")
        else:
            missing_always_run.append(normalize_posix_rel(rel) or rel)
            full_suite = True

    helper_set = set(idx.helper_files)

    for raw_path, (old_src, new_src) in sorted(file_diffs.items()):
        rel = normalize_posix_rel(raw_path)

        if matches_any_glob(rel, cfg.full_suite_trigger_globs):
            full_suite = True
            all_changed_symbols.add("*")
            continue

        if matches_any_glob(rel, cfg.test_globs):
            contained_test = resolve_contained_path(target_root, rel)
            if new_src is not None and contained_test is not None and contained_test[1].is_file():
                reasons_map[contained_test[0]].add("test_modified")
            continue

        if rel in helper_set or (rel.startswith("tests/") and rel.endswith(".py")):
            syms = changed_symbols(old_src, new_src, file_path=rel)
            all_changed_symbols.update(syms)
            if "*" in syms:
                full_suite = True
            else:
                aliases = _helper_module_aliases(rel)
                for sym in syms:
                    for test_file in idx.resolve_symbol(sym):
                        reasons_map[test_file].add(sym)
                    for alias in aliases:
                        for test_file in idx.module_import_to_tests.get(alias, ()):
                            reasons_map[test_file].add(sym)
            continue

        if is_source_file(rel, cfg, target_root):
            syms = changed_symbols(old_src, new_src, file_path=rel)
            all_changed_symbols.update(syms)
            if "*" in syms:
                full_suite = True
            else:
                for sym in syms:
                    for test_file in idx.resolve_symbol(sym):
                        reasons_map[test_file].add(sym)

    if full_suite:
        all_changed_symbols.add("*")
        for test_file in idx.test_files:
            reasons_map[test_file].add("*")

    existing_reasons: dict[str, tuple[str, ...]] = {}
    for test_file in sorted(reasons_map):
        contained_tf = resolve_contained_path(target_root, test_file)
        if contained_tf is not None and contained_tf[1].is_file():
            existing_reasons[contained_tf[0]] = tuple(sorted(reasons_map[test_file]))

    return SelectionPlan(
        selected=tuple(existing_reasons.keys()),
        reasons=existing_reasons,
        changed_files=changed_files_sorted,
        changed_symbols=tuple(sorted(all_changed_symbols)),
        full_suite_triggered=full_suite,
        missing_always_run=tuple(missing_always_run),
    )


def select_tests_from_symbols(
    index: SelectorIndex,
    symbols: Sequence[str],
    cfg: MergeGateConfig,
    target_root: Path,
) -> SelectionPlan:
    """Fast path resolving already-computed ``symbols`` against a prebuilt ``SelectorIndex``."""
    reasons_map: dict[str, set[str]] = defaultdict(set)
    full_suite = "*" in symbols or bool(index.broken_helpers)

    missing_always_run: list[str] = []
    for rel in cfg.always_run:
        contained = resolve_contained_path(target_root, rel)
        if contained is not None and contained[1].is_file():
            reasons_map[contained[0]].add("always_run")
        else:
            missing_always_run.append(normalize_posix_rel(rel) or rel)
            full_suite = True

    if full_suite:
        for test_file in index.test_files:
            reasons_map[test_file].add("*")
    else:
        for sym in symbols:
            for test_file in index.resolve_symbol(sym):
                reasons_map[test_file].add(sym)

    existing_reasons: dict[str, tuple[str, ...]] = {}
    for tf, reasons in sorted(reasons_map.items()):
        contained_tf = resolve_contained_path(target_root, tf)
        if contained_tf is not None and contained_tf[1].is_file():
            existing_reasons[contained_tf[0]] = tuple(sorted(reasons))
    return SelectionPlan(
        selected=tuple(existing_reasons.keys()),
        reasons=existing_reasons,
        changed_files=(),
        changed_symbols=tuple(sorted(set(symbols) | ({"*"} if full_suite else set()))),
        full_suite_triggered=full_suite,
        missing_always_run=tuple(missing_always_run),
    )
