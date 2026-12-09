"""Reverse symbol index and 1-hop fixture/helper test graph resolver."""
from __future__ import annotations

import ast
import os
import re
from collections import defaultdict, deque
from collections.abc import Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from .ast_diff import changed_symbols, has_semantic_ast_change, module_stem_for_path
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
    ".tox",
    ".nox",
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
    has_semantic_source_changes: bool = False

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
            "has_semantic_source_changes": self.has_semantic_source_changes,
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


def _resolve_import_from_base(
    importer_mod: str,
    is_package: bool,
    module: str | None,
    level: int,
) -> str:
    """Resolve an ``ast.ImportFrom`` base module path for absolute or relative imports."""
    mod_clean = (module or "").strip()
    if level <= 0:
        return mod_clean
    if not importer_mod:
        return ""
    mod_parts = importer_mod.split(".")
    pkg_parts = mod_parts if is_package else mod_parts[:-1]
    up = level - 1
    if up > len(pkg_parts):
        return ""
    base_parts = pkg_parts[: len(pkg_parts) - up] if up > 0 else list(pkg_parts)
    if mod_clean:
        base_parts.extend(s for s in mod_clean.split(".") if s)
    return ".".join(base_parts)


def _extract_from_ast(
    tree: ast.AST,
    *,
    importer_mod: str = "",
    is_package: bool = False,
) -> CodeReferences:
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

            resolved_base = (
                _resolve_import_from_base(importer_mod, is_package, node.module, node.level)
                if node.level > 0 and importer_mod
                else ""
            )
            res_segs = [s for s in resolved_base.split(".") if s] if resolved_base else []
            if res_segs:
                _add_module_suffixes(res_segs, imported_modules)
                _add_dotted_slices(res_segs, dotted)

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
                if res_segs:
                    res_comb = [*res_segs, sym]
                    _add_module_suffixes(res_comb, imported_modules)
                    _add_dotted_slices(res_comb, dotted)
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


def extract_code_references(
    text: str,
    *,
    importer_mod: str = "",
    is_package: bool = False,
) -> CodeReferences:
    """Extract executable code symbol references while ignoring comments, docstrings, and prose strings."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return _extract_from_broken_source(text)
    return _extract_from_ast(tree, importer_mod=importer_mod, is_package=is_package)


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


def _source_root_prefixes(target_root: Path, cfg: MergeGateConfig) -> tuple[str, ...]:
    """Return non-package container directories (e.g. ``src/``) stripped from module names."""
    prefixes: list[str] = []
    candidates: list[str] = ["src", *cfg.pythonpaths]
    for pat in cfg.source_globs:
        norm = normalize_posix_rel(pat)
        first = norm.split("/", 1)[0]
        if first and not any(ch in first for ch in ("*", "?", "[")):
            candidates.append(first)
    for cand in dict.fromkeys(candidates):
        cand_norm = normalize_posix_rel(cand).strip("/")
        if not cand_norm:
            continue
        cand_dir = target_root / cand_norm
        if cand_dir.is_dir() and not (cand_dir / "__init__.py").is_file():
            prefixes.append(cand_norm + "/")
    prefixes.sort(key=len, reverse=True)
    return tuple(prefixes)


def _rel_to_module_info(rel_posix: str, root_prefixes: Sequence[str]) -> tuple[str, bool]:
    """Map a POSIX relative ``.py`` path to ``(dotted_module_name, is_package)``."""
    norm = normalize_posix_rel(rel_posix)
    if not norm.endswith(".py"):
        return "", False
    stripped = norm
    for pref in root_prefixes:
        if stripped.startswith(pref):
            stripped = stripped[len(pref) :]
            break
    no_ext = stripped[:-3]
    parts = [p for p in no_ext.split("/") if p]
    if not parts:
        return "", False
    if parts[-1] == "__init__":
        pkg_parts = parts[:-1]
        return (".".join(pkg_parts), True) if pkg_parts else ("", True)
    return ".".join(parts), False


def _extract_source_imports(
    tree: ast.AST,
    importer_mod: str,
    is_package: bool,
    known_modules: frozenset[str],
) -> set[str]:
    """Extract imported source module targets from ``tree`` (absolute, relative, and re-exports)."""
    deps: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                target = alias.name.strip()
                if target and target != importer_mod:
                    deps.add(target)
        elif isinstance(node, ast.ImportFrom):
            base = _resolve_import_from_base(importer_mod, is_package, node.module, node.level)
            for alias in node.names:
                if alias.name == "*":
                    if base and base != importer_mod:
                        deps.add(base)
                    continue
                cand = f"{base}.{alias.name}" if base else alias.name
                if cand in known_modules:
                    if cand != importer_mod:
                        deps.add(cand)
                else:
                    if cand and cand != importer_mod:
                        deps.add(cand)
                    if base and base != importer_mod:
                        deps.add(base)
    return deps


def _extract_module_defined_symbols(tree: ast.AST, module_stem: str | None) -> frozenset[str]:
    """Extract structural symbol names defined by a source module for transitive resolution."""
    if not isinstance(tree, ast.Module):
        return frozenset()
    syms: set[str] = set()

    def _is_dunder_name(name: str) -> bool:
        return name.startswith("__") and name.endswith("__")

    def _walk_stmts(stmts: Sequence[ast.stmt]) -> None:
        for stmt in stmts:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if len(stmt.name) >= 4 and not _is_dunder_name(stmt.name):
                    syms.add(stmt.name)
            elif isinstance(stmt, ast.ClassDef):
                if len(stmt.name) >= 4:
                    syms.add(stmt.name)
                for cstmt in stmt.body:
                    if isinstance(cstmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and not _is_dunder_name(
                        cstmt.name
                    ):
                        syms.add(f"{stmt.name}.{cstmt.name}")
                        if len(cstmt.name) >= 4:
                            syms.add(cstmt.name)
            elif isinstance(stmt, ast.Assign):
                for target in stmt.targets:
                    for name in _collect_assign_names(target):
                        if _is_dunder_name(name):
                            continue
                        if len(name) >= 4:
                            syms.add(name)
                            if module_stem:
                                syms.add(f"{module_stem}.{name}")
                        elif module_stem and any(ch.isalpha() for ch in name) and name == name.upper():
                            syms.add(f"{module_stem}.{name}")
            elif isinstance(stmt, ast.AnnAssign):
                for name in _collect_assign_names(stmt.target):
                    if _is_dunder_name(name):
                        continue
                    if len(name) >= 4:
                        syms.add(name)
                        if module_stem:
                            syms.add(f"{module_stem}.{name}")
                    elif module_stem and any(ch.isalpha() for ch in name) and name == name.upper():
                        syms.add(f"{module_stem}.{name}")
            elif isinstance(stmt, (ast.If, ast.Try, ast.With, ast.AsyncWith)):
                for child in ast.iter_child_nodes(stmt):
                    if isinstance(child, ast.stmt):
                        _walk_stmts([child])
                    elif isinstance(child, ast.ExceptHandler):
                        _walk_stmts(child.body)

    _walk_stmts(tree.body)
    return frozenset(syms)


def _walk_all_python_files(target_root: Path) -> list[tuple[str, str]]:
    """Walk ``target_root`` once and return sorted ``(rel_posix, abs_path)`` pairs for ``.py`` files."""
    found: list[tuple[str, str]] = []
    root_str = str(target_root)
    sep = os.sep
    for dirpath, dirnames, filenames in os.walk(root_str):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_WALK_DIRS and not d.endswith(".egg-info")]
        rel_dir = os.path.relpath(dirpath, root_str)
        prefix = "" if rel_dir == "." else rel_dir.replace("\\", "/") + "/"
        for fname in filenames:
            if fname.endswith(".py"):
                found.append((prefix + fname, dirpath + sep + fname))
    found.sort(key=lambda item: item[0])
    return found


def _is_helper_candidate(rel: str, test_dir_prefixes: Sequence[str]) -> bool:
    """Return True when a non-test ``.py`` file belongs to a test helper or ``conftest.py`` tree."""
    if PurePosixPath(rel).name == "conftest.py":
        return True
    if rel.startswith("tests/") or "/tests/" in rel:
        return True
    return any(rel.startswith(pref) for pref in test_dir_prefixes)


def _test_dir_prefixes(test_globs: Sequence[str]) -> tuple[str, ...]:
    """Extract literal leading test directories from ``test_globs`` for helper discovery."""
    prefixes: list[str] = []
    for pat in test_globs:
        norm = normalize_posix_rel(pat)
        parts = norm.split("/")
        lit: list[str] = []
        for seg in parts[:-1]:
            if any(ch in seg for ch in ("*", "?", "[")):
                break
            lit.append(seg)
        if lit:
            prefixes.append("/".join(lit) + "/")
    return tuple(dict.fromkeys(prefixes))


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
    """Single-pass AST code-reference, 1-hop helper, and transitive source import graph index."""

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
        helper_module_targets: dict[str, set[_HelperTarget]] | None = None,
        reverse_import_graph: dict[str, set[str]] | None = None,
        module_defined_symbols: dict[str, frozenset[str]] | None = None,
        source_root_prefixes: tuple[str, ...] = (),
    ) -> None:
        self.test_files = test_files
        self.ident_to_tests = ident_to_tests
        self.short_call_to_tests = short_call_to_tests
        self.dotted_to_tests = dotted_to_tests
        self.module_import_to_tests = module_import_to_tests
        self.helper_ident_targets = helper_ident_targets
        self.helper_short_call_targets = helper_short_call_targets
        self.helper_dotted_targets = helper_dotted_targets
        self.helper_module_targets = helper_module_targets if helper_module_targets is not None else {}
        self.helper_files = helper_files
        self.broken_helpers = broken_helpers
        self.reverse_import_graph = reverse_import_graph if reverse_import_graph is not None else {}
        self.module_defined_symbols = (
            module_defined_symbols if module_defined_symbols is not None else {}
        )
        self.source_root_prefixes = source_root_prefixes

    @classmethod
    def build(cls, target_root: Path, cfg: MergeGateConfig) -> SelectorIndex:
        """Scan test, helper, and source files under ``target_root`` in a single pass."""
        all_py = _walk_all_python_files(target_root)
        compiled_test_globs = tuple(compile_glob(pat) for pat in cfg.test_globs)
        root_prefixes = _source_root_prefixes(target_root, cfg)
        helper_prefixes = _test_dir_prefixes(cfg.test_globs)

        test_files_list: list[tuple[str, str]] = []
        helper_files_list: list[tuple[str, str]] = []
        source_files_list: list[tuple[str, str]] = []

        for rel, abs_path in all_py:
            if any(pat.match(rel) is not None for pat in compiled_test_globs):
                test_files_list.append((rel, abs_path))
            elif is_source_file(rel, cfg, target_root):
                source_files_list.append((rel, abs_path))
            elif _is_helper_candidate(rel, helper_prefixes):
                helper_files_list.append((rel, abs_path))

        ident_to_tests: dict[str, set[str]] = defaultdict(set)
        short_call_to_tests: dict[str, set[str]] = defaultdict(set)
        dotted_to_tests: dict[str, set[str]] = defaultdict(set)
        module_import_to_tests: dict[str, set[str]] = defaultdict(set)

        for rel, text in _read_files_ordered(test_files_list):
            t_mod, t_is_pkg = _rel_to_module_info(rel, root_prefixes)
            refs = extract_code_references(text, importer_mod=t_mod, is_package=t_is_pkg)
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
        helper_module_targets: dict[str, set[_HelperTarget]] = defaultdict(set)
        broken_helpers: list[str] = []

        for rel, text in _read_files_ordered(helper_files_list):
            aliases = _helper_module_aliases(rel)
            h_mod, h_is_pkg = _rel_to_module_info(rel, root_prefixes)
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

                refs = _extract_from_ast(stmt, importer_mod=h_mod, is_package=h_is_pkg)
                for target in targets:
                    for tok in refs.idents:
                        helper_ident_targets[tok].add(target)
                    for short_tok in refs.short_calls:
                        helper_short_call_targets[short_tok].add(target)
                    for pair in refs.dotted:
                        helper_dotted_targets[pair].add(target)
                    for mod in refs.imported_modules:
                        helper_module_targets[mod].add(target)

        # Build reverse source-to-source module import graph and per-module defined symbol map
        source_mod_info: dict[str, tuple[str, bool]] = {}
        known_modules_set: set[str] = set()
        for rel, _ in source_files_list:
            mod_name, is_pkg = _rel_to_module_info(rel, root_prefixes)
            if mod_name:
                source_mod_info[rel] = (mod_name, is_pkg)
                known_modules_set.add(mod_name)
        known_modules = frozenset(known_modules_set)

        reverse_import_graph: dict[str, set[str]] = defaultdict(set)
        module_defined_symbols: dict[str, frozenset[str]] = {}
        for rel, text in _read_files_ordered(source_files_list):
            info = source_mod_info.get(rel)
            if info is None:
                continue
            mod_name, is_pkg = info
            try:
                src_tree = ast.parse(text)
            except (SyntaxError, ValueError):
                continue
            for imported_mod in _extract_source_imports(src_tree, mod_name, is_pkg, known_modules):
                reverse_import_graph[imported_mod].add(mod_name)
            module_defined_symbols[mod_name] = _extract_module_defined_symbols(
                src_tree,
                module_stem_for_path(rel),
            )

        return cls(
            test_files=tuple(rel for rel, _ in test_files_list),
            ident_to_tests=dict(ident_to_tests),
            short_call_to_tests=dict(short_call_to_tests),
            dotted_to_tests=dict(dotted_to_tests),
            module_import_to_tests=dict(module_import_to_tests),
            helper_ident_targets=dict(helper_ident_targets),
            helper_short_call_targets=dict(helper_short_call_targets),
            helper_dotted_targets=dict(helper_dotted_targets),
            helper_module_targets=dict(helper_module_targets),
            helper_files=tuple(rel for rel, _ in helper_files_list),
            broken_helpers=tuple(broken_helpers),
            reverse_import_graph=dict(reverse_import_graph),
            module_defined_symbols=module_defined_symbols,
            source_root_prefixes=root_prefixes,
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

    def transitive_dependents(self, start_mod: str) -> tuple[str, ...]:
        """BFS over ``reverse_import_graph`` to return all transitively dependent source modules."""
        if not start_mod:
            return ()
        visited: set[str] = {start_mod}
        queue: deque[str] = deque([start_mod])
        dependents: list[str] = []
        while queue:
            curr = queue.popleft()
            for nxt in sorted(self.reverse_import_graph.get(curr, ())):
                if nxt not in visited:
                    visited.add(nxt)
                    dependents.append(nxt)
                    queue.append(nxt)
        return tuple(dependents)

    def resolve_module(self, mod_name: str) -> set[str]:
        """Return all test files referencing ``mod_name`` or its defined symbols (directly or via 1-hop helpers)."""
        if not mod_name:
            return set()
        matched = set(self.module_import_to_tests.get(mod_name, ()))
        for target in self.helper_module_targets.get(mod_name, ()):
            if target.helper_sym is not None:
                matched.update(self._direct_tests_for_symbol(target.helper_sym))
            for h_mod in target.helper_mods:
                matched.update(self.module_import_to_tests.get(h_mod, ()))
        for sym in self.module_defined_symbols.get(mod_name, ()):
            matched.update(self.resolve_symbol(sym))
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
    has_semantic_source_changes = False

    missing_always_run: list[str] = []
    for rel in cfg.always_run:
        contained = resolve_contained_path(target_root, rel)
        if contained is not None and contained[1].is_file():
            reasons_map[contained[0]].add("always_run")
        else:
            missing_always_run.append(normalize_posix_rel(rel) or rel)
            full_suite = True

    helper_set = set(idx.helper_files)
    root_prefixes = idx.source_root_prefixes or _source_root_prefixes(target_root, cfg)

    for raw_path, (old_src, new_src) in sorted(file_diffs.items()):
        rel = normalize_posix_rel(raw_path)

        if matches_any_glob(rel, cfg.full_suite_trigger_globs):
            full_suite = True
            all_changed_symbols.add("*")
            continue

        if PurePosixPath(rel).name == "conftest.py":
            parent_dir = PurePosixPath(rel).parent.as_posix()
            if parent_dir in ("", "."):
                full_suite = True
                all_changed_symbols.add("*")
            else:
                prefix = parent_dir + "/"
                for test_file in idx.test_files:
                    if test_file.startswith(prefix):
                        reasons_map[test_file].add(f"conftest:{rel}")
            continue

        if matches_any_glob(rel, cfg.test_globs):
            contained_test = resolve_contained_path(target_root, rel)
            if new_src is not None and contained_test is not None and contained_test[1].is_file():
                reasons_map[contained_test[0]].add("test_modified")
            continue

        if rel in helper_set or ((rel.startswith("tests/") or "/tests/" in rel) and rel.endswith(".py")):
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
            semantic_change = bool(syms) or has_semantic_ast_change(old_src, new_src)
            if semantic_change:
                has_semantic_source_changes = True
                all_changed_symbols.update(syms)
                if "*" in syms:
                    full_suite = True
                else:
                    for sym in syms:
                        for test_file in idx.resolve_symbol(sym):
                            reasons_map[test_file].add(sym)
                    src_mod, _ = _rel_to_module_info(rel, root_prefixes)
                    if src_mod:
                        for dep_mod in idx.transitive_dependents(src_mod):
                            for test_file in idx.resolve_module(dep_mod):
                                reasons_map[test_file].add(f"transitive:{dep_mod}")
                        if not syms:
                            for test_file in idx.resolve_module(src_mod):
                                reasons_map[test_file].add(f"module:{src_mod}")

    if has_semantic_source_changes and not full_suite:
        has_existing_selection = any(
            (contained_tf := resolve_contained_path(target_root, tf)) is not None
            and contained_tf[1].is_file()
            for tf in reasons_map
        )
        if not has_existing_selection:
            full_suite = True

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
        has_semantic_source_changes=has_semantic_source_changes,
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
