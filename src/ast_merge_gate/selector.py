"""Reverse symbol index and 1-hop fixture/helper test graph resolver."""
from __future__ import annotations

import ast
import os
import re
from collections import defaultdict, deque
from collections.abc import Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from .ast_diff import (
    changed_symbols,
    changed_symbols_detailed,
    has_semantic_ast_change,
    module_stem_for_path,
)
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
_PY_PATH_RE = re.compile(
    r"^(?:\./)?([A-Za-z_][A-Za-z0-9_]*(?:/[A-Za-z_][A-Za-z0-9_]*)+)\.py$",
    re.ASCII,
)
_DOTTED_MOD_STR_RE = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+$",
    re.ASCII,
)
_MOD_NAME_RE = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*$",
    re.ASCII,
)
_CLI_M_RE = re.compile(
    r"(?:^|[ \t'\"(\[;&|])-m[ \t]+([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)(?=$|[ \t'\");&|])",
    re.ASCII,
)
_NON_MODULE_EXTS: frozenset[str] = frozenset({
    "bin",
    "cfg",
    "css",
    "csv",
    "db",
    "dll",
    "dylib",
    "egg",
    "env",
    "exe",
    "gif",
    "gz",
    "html",
    "ini",
    "jpeg",
    "jpg",
    "js",
    "json",
    "lock",
    "log",
    "md",
    "png",
    "py",
    "pyc",
    "pyi",
    "pyo",
    "sh",
    "so",
    "sql",
    "sqlite",
    "svg",
    "tar",
    "toml",
    "ts",
    "txt",
    "whl",
    "xml",
    "yaml",
    "yml",
    "zip",
})
_PATH_JOIN_NAMES: frozenset[str] = frozenset({
    "Path",
    "PosixPath",
    "PurePath",
    "PurePosixPath",
    "WindowsPath",
})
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
    attr_idents: frozenset[str] = frozenset()
    patch_targets: frozenset[str] = frozenset()
    fixture_requests: frozenset[str] = frozenset()


@dataclass(frozen=True)
class _HelperTarget:
    helper_sym: str | None
    helper_mods: tuple[str, ...]
    conftest_scope: str | None = None
    broadcast_conftest: bool = False
    fixture_names: tuple[str, ...] = ()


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


def _is_docstring_stmt(stmt: ast.stmt) -> bool:
    return (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Constant)
        and isinstance(stmt.value.value, str)
    )


def _segments_to_py_module(raw_segments: Sequence[str]) -> str | None:
    parts: list[str] = []
    for seg in raw_segments:
        for chunk in seg.replace("\\", "/").split("/"):
            if not chunk or chunk == ".":
                continue
            if chunk == "..":
                return None
            parts.append(chunk)
    if not parts or not parts[-1].endswith(".py"):
        return None
    last_stem = parts[-1][:-3]
    mod_segs = parts[:-1] if last_stem == "__init__" else [*parts[:-1], last_stem]
    if not mod_segs or any(not s.isidentifier() for s in mod_segs):
        return None
    return ".".join(mod_segs)


def _extract_string_module_refs(val: str, imported_modules: set[str]) -> None:
    if not val:
        return
    if val.endswith(".py") and ("/" in val or "\\" in val):
        norm = val.replace("\\", "/")
        if _PY_PATH_RE.match(norm) is not None:
            mod = _segments_to_py_module(norm.split("/"))
            if mod:
                imported_modules.add(mod)
    elif (
        "." in val
        and " " not in val
        and "\n" not in val
        and "\t" not in val
        and "/" not in val
        and "\\" not in val
        and _DOTTED_MOD_STR_RE.match(val) is not None
    ):
        last_seg = val.rsplit(".", 1)[1]
        if last_seg.lower() not in _NON_MODULE_EXTS:
            imported_modules.add(val)
    if "-m" in val:
        for match in _CLI_M_RE.finditer(val):
            pkg = match.group(1)
            imported_modules.add(pkg)
            imported_modules.add(f"{pkg}.__main__")


def _extract_div_path_module(node: ast.BinOp) -> str | None:
    parts: list[str] = []
    cur: ast.expr = node
    while isinstance(cur, ast.BinOp) and isinstance(cur.op, ast.Div):
        right_s = _expr_str_const(cur.right)
        if right_s is None:
            break
        parts.append(right_s)
        cur = cur.left
    left_s = _expr_str_const(cur)
    if left_s is not None:
        parts.append(left_s)
    if not parts:
        return None
    parts.reverse()
    return _segments_to_py_module(parts)


def _extract_path_call_module(node: ast.Call) -> str | None:
    if not node.args:
        return None
    func = node.func
    is_path_call = (
        (isinstance(func, ast.Name) and func.id in _PATH_JOIN_NAMES)
        or (isinstance(func, ast.Attribute) and (func.attr in _PATH_JOIN_NAMES or func.attr == "join"))
    )
    if not is_path_call:
        return None
    tail_strs: list[str] = []
    for arg in reversed(node.args):
        s = _expr_str_const(arg)
        if s is None:
            break
        tail_strs.append(s)
    if not tail_strs or not tail_strs[0].endswith(".py"):
        return None
    tail_strs.reverse()
    return _segments_to_py_module(tail_strs)


def _fixture_decorator_info(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
) -> tuple[bool, bool, str | None]:
    """Return ``(is_fixture, is_autouse, custom_name)`` for a function's decorators."""
    is_fixture = False
    is_autouse = False
    custom_name: str | None = None
    for dec in node.decorator_list:
        callee: ast.expr = dec.func if isinstance(dec, ast.Call) else dec
        dec_name: str | None = None
        if isinstance(callee, ast.Name):
            dec_name = callee.id
        elif isinstance(callee, ast.Attribute):
            dec_name = callee.attr
        if dec_name not in ("fixture", "yield_fixture"):
            continue
        is_fixture = True
        if isinstance(dec, ast.Call):
            for kw in dec.keywords:
                if kw.arg == "autouse" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                    is_autouse = True
                elif kw.arg == "name":
                    sname = _expr_str_const(kw.value)
                    if sname and sname.isidentifier():
                        custom_name = sname
    return is_fixture, is_autouse, custom_name


def _record_target_string(
    raw: str,
    owner_hint: str | None,
    idents: set[str],
    short_calls: set[str],
    dotted: set[str],
    imported_modules: set[str],
    attr_idents: set[str],
    patch_targets: set[str],
    fixture_requests: set[str],
    *,
    is_attr_target: bool = True,
    is_patch_target: bool = False,
    is_fixture: bool = False,
) -> None:
    if _TARGET_STR_RE.match(raw) is None:
        return
    if is_fixture:
        if "." not in raw:
            fixture_requests.add(raw)
            if len(raw) >= 4:
                idents.add(raw)
        else:
            parts = raw.split(".")
            for seg in parts:
                if len(seg) >= 4:
                    idents.add(seg)
            _add_dotted_slices(parts, dotted)
        return
    if "." not in raw:
        if len(raw) >= 4:
            idents.add(raw)
            if is_attr_target:
                attr_idents.add(raw)
        elif is_attr_target and 1 <= len(raw) <= 3:
            short_calls.add(raw)
        if owner_hint:
            dotted.add(f"{owner_hint}.{raw}")
        return
    parts = raw.split(".")
    for seg in parts:
        if len(seg) >= 4:
            idents.add(seg)
    _add_dotted_slices(parts, dotted)
    base_mod = ".".join(parts[:-1])
    if base_mod:
        imported_modules.add(base_mod)
    if is_patch_target:
        patch_targets.add(raw)
    if is_attr_target:
        leaf = parts[-1]
        if len(leaf) >= 4:
            attr_idents.add(leaf)
        elif 1 <= len(leaf) <= 3:
            short_calls.add(leaf)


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
    short_calls: set[str],
    dotted: set[str],
    imported_modules: set[str],
    attr_idents: set[str],
    patch_targets: set[str],
    fixture_requests: set[str],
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
                _record_target_string(
                    s0,
                    None,
                    idents,
                    short_calls,
                    dotted,
                    imported_modules,
                    attr_idents,
                    patch_targets,
                    fixture_requests,
                    is_attr_target=True,
                    is_patch_target=True,
                )
            elif len(args) >= 2:
                s1 = _expr_str_const(args[1])
                if s1 is not None:
                    _record_target_string(
                        s1,
                        owner_hint,
                        idents,
                        short_calls,
                        dotted,
                        imported_modules,
                        attr_idents,
                        patch_targets,
                        fixture_requests,
                        is_attr_target=True,
                        is_patch_target=("." in s1),
                    )
            if kw_map:
                if s0 is None:
                    st = _expr_str_const(kw_map.get("target"))
                    if st is not None:
                        _record_target_string(
                            st,
                            None,
                            idents,
                            short_calls,
                            dotted,
                            imported_modules,
                            attr_idents,
                            patch_targets,
                            fixture_requests,
                            is_attr_target=True,
                            is_patch_target=True,
                        )
                sn = _expr_str_const(kw_map.get("name"))
                if sn is not None:
                    _record_target_string(
                        sn,
                        owner_hint,
                        idents,
                        short_calls,
                        dotted,
                        imported_modules,
                        attr_idents,
                        patch_targets,
                        fixture_requests,
                        is_attr_target=True,
                        is_patch_target=("." in sn),
                    )
            return

        if attr == "patch":
            s0 = _expr_str_const(args[0]) if args else None
            if s0 is not None:
                _record_target_string(
                    s0,
                    None,
                    idents,
                    short_calls,
                    dotted,
                    imported_modules,
                    attr_idents,
                    patch_targets,
                    fixture_requests,
                    is_attr_target=True,
                    is_patch_target=True,
                )
            elif node.keywords:
                for kw in node.keywords:
                    if kw.arg == "target":
                        st = _expr_str_const(kw.value)
                        if st is not None:
                            _record_target_string(
                                st,
                                None,
                                idents,
                                short_calls,
                                dotted,
                                imported_modules,
                                attr_idents,
                                patch_targets,
                                fixture_requests,
                                is_attr_target=True,
                                is_patch_target=True,
                            )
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
                _record_target_string(
                    s1,
                    owner_hint,
                    idents,
                    short_calls,
                    dotted,
                    imported_modules,
                    attr_idents,
                    patch_targets,
                    fixture_requests,
                    is_attr_target=True,
                )
            else:
                sa = _expr_str_const(kw_map.get("attribute"))
                if sa is not None:
                    _record_target_string(
                        sa,
                        owner_hint,
                        idents,
                        short_calls,
                        dotted,
                        imported_modules,
                        attr_idents,
                        patch_targets,
                        fixture_requests,
                        is_attr_target=True,
                    )
            return

        if attr == "usefixtures":
            for arg in args:
                sa = _expr_str_const(arg)
                if sa is not None:
                    _record_target_string(
                        sa,
                        None,
                        idents,
                        short_calls,
                        dotted,
                        imported_modules,
                        attr_idents,
                        patch_targets,
                        fixture_requests,
                        is_attr_target=False,
                        is_fixture=True,
                    )
            return
        return

    if isinstance(func, ast.Name):
        fname = func.id
        if fname in ("setattr", "getattr", "hasattr", "delattr"):
            if len(args) >= 2:
                s1 = _expr_str_const(args[1])
                if s1 is not None:
                    _record_target_string(
                        s1,
                        _expr_owner_hint(args[0]),
                        idents,
                        short_calls,
                        dotted,
                        imported_modules,
                        attr_idents,
                        patch_targets,
                        fixture_requests,
                        is_attr_target=True,
                    )
            return

        if fname == "patch":
            s0 = _expr_str_const(args[0]) if args else None
            if s0 is not None:
                _record_target_string(
                    s0,
                    None,
                    idents,
                    short_calls,
                    dotted,
                    imported_modules,
                    attr_idents,
                    patch_targets,
                    fixture_requests,
                    is_attr_target=True,
                    is_patch_target=True,
                )
            elif node.keywords:
                for kw in node.keywords:
                    if kw.arg == "target":
                        st = _expr_str_const(kw.value)
                        if st is not None:
                            _record_target_string(
                                st,
                                None,
                                idents,
                                short_calls,
                                dotted,
                                imported_modules,
                                attr_idents,
                                patch_targets,
                                fixture_requests,
                                is_attr_target=True,
                                is_patch_target=True,
                            )
                        break
            return

        if fname == "usefixtures":
            for arg in args:
                sa = _expr_str_const(arg)
                if sa is not None:
                    _record_target_string(
                        sa,
                        None,
                        idents,
                        short_calls,
                        dotted,
                        imported_modules,
                        attr_idents,
                        patch_targets,
                        fixture_requests,
                        is_attr_target=False,
                        is_fixture=True,
                    )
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
    """Walk ``tree`` collecting only executable code references while ignoring comments/docstrings."""
    idents: set[str] = set()
    short_calls: set[str] = set()
    dotted: set[str] = set()
    imported_modules: set[str] = set()
    attr_idents: set[str] = set()
    patch_targets: set[str] = set()
    fixture_requests: set[str] = set()

    stack: list[ast.AST] = [tree]
    while stack:
        node = stack.pop()

        if isinstance(node, ast.Name):
            if len(node.id) >= 4:
                idents.add(node.id)
            continue

        if isinstance(node, ast.Constant):
            if isinstance(node.value, str):
                _extract_string_module_refs(node.value, imported_modules)
            continue

        if isinstance(node, ast.Module):
            body = node.body
            start = 1 if (body and _is_docstring_stmt(body[0])) else 0
            stack.extend(body[start:])
            continue

        if isinstance(node, ast.Attribute):
            chain = _unwind_attr_chain(node)
            if chain is not None:
                for idx_seg, seg in enumerate(chain):
                    if len(seg) >= 4:
                        idents.add(seg)
                        if idx_seg >= 1:
                            attr_idents.add(seg)
                _add_dotted_slices(chain, dotted)
            else:
                if len(node.attr) >= 4:
                    idents.add(node.attr)
                    attr_idents.add(node.attr)
                stack.append(node.value)
            continue

        if isinstance(node, ast.BinOp):
            if (
                isinstance(node.op, ast.Div)
                and isinstance(node.right, ast.Constant)
                and isinstance(node.right.value, str)
                and node.right.value.endswith(".py")
            ):
                div_mod = _extract_div_path_module(node)
                if div_mod:
                    imported_modules.add(div_mod)
            stack.append(node.left)
            stack.append(node.right)
            continue

        if isinstance(node, (ast.List, ast.Tuple)):
            elts = node.elts
            for idx_elt in range(len(elts) - 1):
                if _expr_str_const(elts[idx_elt]) == "-m":
                    next_s = _expr_str_const(elts[idx_elt + 1])
                    if next_s and _MOD_NAME_RE.match(next_s) is not None:
                        imported_modules.add(next_s)
                        imported_modules.add(f"{next_s}.__main__")
            stack.extend(elts)
            continue

        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Attribute) and 1 <= len(func.attr) <= 3:
                short_calls.add(func.attr)
            _extract_call_target_strings(
                node,
                idents,
                short_calls,
                dotted,
                imported_modules,
                attr_idents,
                patch_targets,
                fixture_requests,
            )
            path_mod = _extract_path_call_module(node)
            if path_mod:
                imported_modules.add(path_mod)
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

        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if not node.name.startswith("test_") and len(node.name) >= 4:
                idents.add(node.name)
            is_fix, _, _ = _fixture_decorator_info(node)
            if node.name.startswith("test_") or is_fix:
                for arg in (
                    *node.args.posonlyargs,
                    *node.args.args,
                    *node.args.kwonlyargs,
                ):
                    if arg.arg not in ("self", "cls"):
                        fixture_requests.add(arg.arg)
            stack.extend(node.decorator_list)
            type_params = getattr(node, "type_params", None)
            if type_params:
                stack.extend(type_params)
            stack.append(node.args)
            if node.returns is not None:
                stack.append(node.returns)
            body = node.body
            start = 1 if (body and _is_docstring_stmt(body[0])) else 0
            stack.extend(body[start:])
            continue

        if isinstance(node, ast.ClassDef):
            if not node.name.startswith("test_") and len(node.name) >= 4:
                idents.add(node.name)
            stack.extend(node.decorator_list)
            type_params = getattr(node, "type_params", None)
            if type_params:
                stack.extend(type_params)
            stack.extend(node.bases)
            for kw in node.keywords:
                stack.append(kw.value)
            body = node.body
            start = 1 if (body and _is_docstring_stmt(body[0])) else 0
            stack.extend(body[start:])
            continue

        if isinstance(node, ast.Import):
            for alias in node.names:
                segs = [s for s in alias.name.split(".") if s]
                if segs:
                    imported_modules.add(".".join(segs))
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
            for seg in mod_segs:
                if len(seg) >= 4:
                    idents.add(seg)
            _add_dotted_slices(mod_segs, dotted)

            resolved_base = ""
            if node.level > 0:
                if importer_mod:
                    resolved_base = _resolve_import_from_base(
                        importer_mod, is_package, node.module, node.level
                    )
            elif mod_segs:
                resolved_base = ".".join(mod_segs)

            res_segs = [s for s in resolved_base.split(".") if s] if resolved_base else []
            if resolved_base:
                imported_modules.add(resolved_base)
                _add_dotted_slices(res_segs, dotted)
            elif node.level > 0 and mod_segs:
                imported_modules.add(".".join(mod_segs))

            for alias in node.names:
                if alias.name == "*":
                    continue
                sym = alias.name
                if len(sym) >= 4:
                    idents.add(sym)
                if alias.asname and len(alias.asname) >= 4:
                    idents.add(alias.asname)
                if mod_segs:
                    _add_dotted_slices([*mod_segs, sym], dotted)
                if resolved_base:
                    imported_modules.add(f"{resolved_base}.{sym}")
                    _add_dotted_slices([*res_segs, sym], dotted)
                elif node.level > 0 and mod_segs:
                    imported_modules.add(f"{'.'.join(mod_segs)}.{sym}")
            continue

        stack.extend(ast.iter_child_nodes(node))

    return CodeReferences(
        idents=frozenset(idents),
        short_calls=frozenset(short_calls),
        dotted=frozenset(dotted),
        imported_modules=frozenset(imported_modules),
        attr_idents=frozenset(attr_idents),
        patch_targets=frozenset(patch_targets),
        fixture_requests=frozenset(fixture_requests),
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
    targets: list[tuple[str, str | None, str]],
) -> None:
    kind = frame.kind
    if kind is None or _TARGET_STR_RE.match(raw_inner) is None:
        return
    if kind in ("attr_setattr", "attr_delattr"):
        if frame.kw_name is None:
            if frame.arg_index == 0:
                targets.append((raw_inner, None, "patch"))
                frame.saw_arg0_str = True
            elif frame.arg_index == 1 and not frame.saw_arg0_str:
                targets.append((raw_inner, _owner_hint_from_text("".join(frame.arg0_buf)), "attr"))
        elif frame.kw_name == "name":
            targets.append((raw_inner, _owner_hint_from_text("".join(frame.arg0_buf)), "attr"))
        elif frame.kw_name == "target":
            targets.append((raw_inner, None, "patch"))
        return
    if kind == "bare_attr":
        if frame.kw_name is None and frame.arg_index == 1:
            targets.append((raw_inner, _owner_hint_from_text("".join(frame.arg0_buf)), "attr"))
        return
    if kind == "patch":
        if (frame.kw_name is None and frame.arg_index == 0) or frame.kw_name == "target":
            targets.append((raw_inner, None, "patch"))
        return
    if kind == "patch_object":
        if (frame.kw_name is None and frame.arg_index == 1) or frame.kw_name == "attribute":
            targets.append((raw_inner, _owner_hint_from_text("".join(frame.arg0_buf)), "attr"))
        return
    if kind == "usefixtures" and frame.kw_name is None:
        targets.append((raw_inner, None, "fixture"))


def _strip_comments_and_strings_preserving_targets(
    text: str,
) -> tuple[str, list[tuple[str, str | None, str]]]:
    """Deterministic Python lexical scrubber stripping comments and prose strings.

    Replaces ``#...`` comments and all string literals (single/double/triple-quoted,
    with escape handling and string prefixes such as ``r``/``f``/``b``/``u``/``rf``)
    with spaces while preserving newlines and capturing string target literals passed
    to dynamic reflection/patching calls.
    """
    out: list[str] = []
    targets: list[tuple[str, str | None, str]] = []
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
    attr_idents: set[str] = set()
    patch_targets: set[str] = set()
    fixture_requests: set[str] = set()

    if "(" in scrubbed and "." in scrubbed:
        short_calls.update(_SHORT_CALL_RE.findall(scrubbed))
    if "." in scrubbed:
        for left, right in _DOTTED_RE.findall(scrubbed):
            dotted.add(f"{left}.{right}")
            if len(right) >= 4:
                attr_idents.add(right)
        for chain in _DOTTED_CHAIN_RE.findall(scrubbed):
            _add_dotted_slices(chain.split("."), dotted)
    if "import" in scrubbed:
        imp_mods, imp_dotted = _extract_imports(scrubbed)
        imported_modules.update(imp_mods)
        dotted.update(imp_dotted)

    for raw_target, owner_hint, target_kind in captured_targets:
        _record_target_string(
            raw_target,
            owner_hint,
            idents,
            short_calls,
            dotted,
            imported_modules,
            attr_idents,
            patch_targets,
            fixture_requests,
            is_attr_target=(target_kind != "fixture"),
            is_patch_target=(target_kind == "patch"),
            is_fixture=(target_kind == "fixture"),
        )

    return CodeReferences(
        idents=frozenset(idents),
        short_calls=frozenset(short_calls),
        dotted=frozenset(dotted),
        imported_modules=frozenset(imported_modules),
        attr_idents=frozenset(attr_idents),
        patch_targets=frozenset(patch_targets),
        fixture_requests=frozenset(fixture_requests),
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
                if segs:
                    imported_modules.add(".".join(segs))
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
        if mod_segs:
            imported_modules.add(".".join(mod_segs))
        _add_dotted_slices(mod_segs, imported_dotted)

        for comma_chunk in names_raw.split(","):
            chunk = comma_chunk.strip()
            if not chunk or chunk == "*":
                continue
            sym = chunk.split(" as ", 1)[0].strip()
            if not sym or not sym.isidentifier():
                continue
            if mod_segs:
                comb = [*mod_segs, sym]
                imported_modules.add(".".join(comb))
                _add_dotted_slices(comb, imported_dotted)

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


def _is_type_checking_guard(test: ast.expr) -> bool:
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    return isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"


def _extract_source_imports(
    tree: ast.AST,
    importer_mod: str,
    is_package: bool,
    known_modules: frozenset[str],
) -> set[str]:
    """Extract runtime imported source module targets from ``tree`` (skipping ``TYPE_CHECKING``)."""
    deps: set[str] = set()
    stack: list[ast.AST] = [tree]
    while stack:
        node = stack.pop()
        if isinstance(node, ast.If) and _is_type_checking_guard(node.test):
            stack.extend(node.orelse)
            continue
        if isinstance(node, ast.Import):
            for alias in node.names:
                target = alias.name.strip()
                if target and target != importer_mod:
                    deps.add(target)
            continue
        if isinstance(node, ast.ImportFrom):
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
            continue
        stack.extend(ast.iter_child_nodes(node))
    return deps


def _extract_pkg_reexports(
    tree: ast.AST,
    pkg_mod: str,
    known_modules: frozenset[str],
) -> dict[str, set[str]]:
    """Extract ``pkg.exported_name -> {target_module}`` re-exports from a package ``__init__.py``."""
    reexports: dict[str, set[str]] = defaultdict(set)
    if not pkg_mod:
        return reexports

    stack: list[ast.AST] = [tree]
    while stack:
        node = stack.pop()
        if isinstance(node, ast.If) and _is_type_checking_guard(node.test):
            stack.extend(node.orelse)
            continue
        if isinstance(node, ast.ImportFrom):
            base = _resolve_import_from_base(pkg_mod, True, node.module, node.level)
            for alias in node.names:
                if alias.name == "*":
                    if base and base != pkg_mod:
                        reexports[f"{pkg_mod}.*"].add(base)
                    continue
                exported = alias.asname or alias.name
                cand = f"{base}.{alias.name}" if base else alias.name
                target = cand if cand in known_modules else base
                if target and target != pkg_mod:
                    reexports[f"{pkg_mod}.{exported}"].add(target)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                target = alias.name.strip()
                if alias.asname and target and target != pkg_mod:
                    reexports[f"{pkg_mod}.{alias.asname}"].add(target)
        else:
            stack.extend(ast.iter_child_nodes(node))

    if isinstance(tree, ast.Module):
        for stmt in tree.body:
            dict_val: ast.AST | None = None
            if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
                dict_val = stmt.value
            if isinstance(dict_val, ast.Dict):
                for key_node, val_node in zip(dict_val.keys, dict_val.values):
                    if (
                        isinstance(key_node, ast.Constant)
                        and isinstance(key_node.value, str)
                        and isinstance(val_node, ast.Constant)
                        and isinstance(val_node.value, str)
                    ):
                        key_name = key_node.value.strip()
                        val_mod = val_node.value.strip().lstrip(".")
                        if not key_name.isidentifier() or not val_mod:
                            continue
                        cand_rel = f"{pkg_mod}.{val_mod}"
                        if cand_rel in known_modules and cand_rel != pkg_mod:
                            reexports[f"{pkg_mod}.{key_name}"].add(cand_rel)
                        elif val_mod in known_modules and val_mod != pkg_mod:
                            reexports[f"{pkg_mod}.{key_name}"].add(val_mod)
    return reexports


def _expand_module_refs(
    imported_modules: Iterable[str],
    dotted: Iterable[str],
    patch_targets: Iterable[str],
    pkg_reexports: Mapping[str, frozenset[str]],
    known_modules: frozenset[str],
    root_prefixes: Sequence[str] = (),
) -> set[str]:
    """Expand raw module/dotted/patch refs through package re-exports, source prefixes, and known modules."""
    dotted_root_prefixes = tuple(
        p.strip("/").replace("/", ".") + "." for p in root_prefixes if p.strip("/")
    )
    expanded: set[str] = set()
    queue: deque[str] = deque()

    def _enqueue(mod: str) -> None:
        if mod and mod not in expanded:
            expanded.add(mod)
            queue.append(mod)

    for m in imported_modules:
        _enqueue(m)

    for pt in patch_targets:
        parts = pt.split(".")
        for end in range(len(parts), 0, -1):
            pref = ".".join(parts[:end])
            if pref in pkg_reexports:
                _enqueue(pref)
                break
            if pref in known_modules:
                _enqueue(pref)
                if end == len(parts) - 1:
                    _enqueue(pt)
                break

    for d in dotted:
        if d in pkg_reexports or d in known_modules:
            _enqueue(d)
        elif "." in d:
            parent_d = d.rsplit(".", 1)[0]
            if parent_d in known_modules and f"{parent_d}.*" in pkg_reexports:
                _enqueue(d)

    while queue:
        curr = queue.popleft()
        for dp in dotted_root_prefixes:
            if curr.startswith(dp):
                _enqueue(curr[len(dp) :])
        if curr in pkg_reexports:
            leaf = curr.rsplit(".", 1)[1] if "." in curr else ""
            for target in pkg_reexports[curr]:
                _enqueue(target)
                if leaf:
                    chained = f"{target}.{leaf}"
                    if chained not in known_modules:
                        _enqueue(chained)
        star_key = f"{curr}.*"
        if star_key in pkg_reexports:
            for target in pkg_reexports[star_key]:
                _enqueue(target)
        if curr not in known_modules and curr not in pkg_reexports and "." in curr:
            parts = curr.split(".")
            for end in range(len(parts) - 1, 0, -1):
                pref = ".".join(parts[:end])
                if pref in pkg_reexports:
                    for target in pkg_reexports[pref]:
                        _enqueue(target)
                    break
                if pref in known_modules:
                    _enqueue(pref)
                    star_pref = f"{pref}.*"
                    if star_pref in pkg_reexports and end == len(parts) - 1:
                        leaf = parts[-1]
                        for target in pkg_reexports[star_pref]:
                            _enqueue(target)
                            chained = f"{target}.{leaf}"
                            if chained not in known_modules:
                                _enqueue(chained)
                    break

    return expanded


def _ast_referenced_names(node: ast.AST) -> set[str]:
    """Return all identifier names and dotted attribute prefixes referenced inside ``node``."""
    names: set[str] = set()
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name):
            names.add(sub.id)
        elif isinstance(sub, ast.arg):
            names.add(sub.arg)
        elif isinstance(sub, ast.Attribute):
            chain = _unwind_attr_chain(sub)
            if chain is not None:
                names.add(chain[0])
                acc = chain[0]
                for seg in chain[1:]:
                    acc = f"{acc}.{seg}"
                    names.add(acc)
    return names


def _collect_conftest_local_bindings(
    tree: ast.Module,
    h_mod: str,
    h_is_pkg: bool,
    pkg_reexports: Mapping[str, frozenset[str]],
    known_modules: frozenset[str],
    root_prefixes: Sequence[str] = (),
) -> tuple[dict[str, set[str]], set[str]]:
    """Map local names in a ``conftest.py`` to their transitive source modules and track def usage."""
    local_bindings: dict[str, set[str]] = defaultdict(set)
    used_in_defs: set[str] = set()

    def _collect_imports(stmts: Sequence[ast.stmt]) -> None:
        for stmt in stmts:
            if isinstance(stmt, ast.Import):
                for alias in stmt.names:
                    target = alias.name.strip()
                    if not target:
                        continue
                    mods = _expand_module_refs(
                        (target,), (), (), pkg_reexports, known_modules, root_prefixes
                    )
                    if alias.asname:
                        local_bindings[alias.asname].update(mods)
                    elif "." in target:
                        local_bindings[target].update(mods)
                    else:
                        local_bindings[target].update(mods)
            elif isinstance(stmt, ast.ImportFrom):
                if stmt.level > 0:
                    base = _resolve_import_from_base(h_mod, h_is_pkg, stmt.module, stmt.level)
                else:
                    base = (stmt.module or "").strip()
                for alias in stmt.names:
                    if alias.name == "*":
                        continue
                    bound = alias.asname or alias.name
                    cand = f"{base}.{alias.name}" if base else alias.name
                    if cand in pkg_reexports:
                        raw_mods: tuple[str, ...] = (cand, base) if base else (cand,)
                    elif cand in known_modules:
                        raw_mods = (cand,)
                    elif base:
                        raw_mods = (base, cand)
                    else:
                        raw_mods = (cand,)
                    mods = _expand_module_refs(
                        raw_mods, (), (), pkg_reexports, known_modules, root_prefixes
                    )
                    local_bindings[bound].update(mods)
            elif isinstance(stmt, (ast.If, ast.Try, ast.With, ast.AsyncWith)):
                if isinstance(stmt, ast.If) and _is_type_checking_guard(stmt.test):
                    continue
                for child in ast.iter_child_nodes(stmt):
                    if isinstance(child, ast.stmt):
                        _collect_imports([child])
                    elif isinstance(child, ast.ExceptHandler):
                        _collect_imports(child.body)

    _collect_imports(tree.body)

    stmt_defs: list[tuple[tuple[str, ...], set[str], set[str]]] = []
    for stmt in tree.body:
        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            continue
        refs = _extract_from_ast(stmt, importer_mod=h_mod, is_package=h_is_pkg)
        direct_mods = _expand_module_refs(
            refs.imported_modules,
            refs.dotted,
            refs.patch_targets,
            pkg_reexports,
            known_modules,
            root_prefixes,
        )
        ref_names = _ast_referenced_names(stmt)
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            used_in_defs.update(ref_names)
            _, _, custom_name = _fixture_decorator_info(stmt)
            def_names: tuple[str, ...] = (stmt.name, custom_name) if custom_name else (stmt.name,)
            stmt_defs.append((def_names, direct_mods, ref_names))
        elif isinstance(stmt, ast.ClassDef):
            used_in_defs.update(ref_names)
            stmt_defs.append(((stmt.name,), direct_mods, ref_names))
        elif isinstance(stmt, ast.Assign):
            names = tuple(n for t in stmt.targets for n in _collect_assign_names(t))
            if names:
                stmt_defs.append((names, direct_mods, ref_names))
        elif isinstance(stmt, ast.AnnAssign):
            names = tuple(_collect_assign_names(stmt.target))
            if names:
                stmt_defs.append((names, direct_mods, ref_names))

    # Fixed-point propagation across module constants, helper functions, and chained fixtures
    for _ in range(len(stmt_defs) + 1):
        changed = False
        for def_names, direct_mods, ref_names in stmt_defs:
            resolved = set(direct_mods)
            for rname in ref_names:
                bound_mods = local_bindings.get(rname)
                if bound_mods:
                    resolved.update(bound_mods)
            if not resolved:
                continue
            for dname in def_names:
                cur = local_bindings[dname]
                before = len(cur)
                cur.update(resolved)
                if len(cur) > before:
                    changed = True
        if not changed:
            break

    return dict(local_bindings), used_in_defs


def _extract_module_defined_symbols_split(
    tree: ast.AST,
    module_stem: str | None,
) -> tuple[frozenset[str], frozenset[str], frozenset[str]]:
    """Extract ``(module_scoped, class_and_method, class_names)`` symbols defined by a source module."""
    if not isinstance(tree, ast.Module):
        return frozenset(), frozenset(), frozenset()
    mod_syms: set[str] = set()
    cls_method_syms: set[str] = set()
    cls_names: set[str] = set()

    def _is_dunder_name(name: str) -> bool:
        return name.startswith("__") and name.endswith("__")

    def _walk_class(cls_node: ast.ClassDef, parent_chain: str | None) -> None:
        chain = f"{parent_chain}.{cls_node.name}" if parent_chain else cls_node.name
        if len(cls_node.name) >= 4:
            cls_method_syms.add(cls_node.name)
            cls_names.add(cls_node.name)
        elif parent_chain is None and module_stem and not _is_dunder_name(cls_node.name):
            stem_cls = f"{module_stem}.{cls_node.name}"
            cls_method_syms.add(stem_cls)
            cls_names.add(stem_cls)
        if parent_chain is not None:
            cls_method_syms.add(chain)
            cls_names.add(chain)
        for cstmt in cls_node.body:
            if isinstance(cstmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and not _is_dunder_name(
                cstmt.name
            ):
                cls_method_syms.add(f"{chain}.{cstmt.name}")
                if len(cstmt.name) >= 4:
                    cls_method_syms.add(cstmt.name)
            elif isinstance(cstmt, ast.ClassDef):
                _walk_class(cstmt, chain)

    def _walk_stmts(stmts: Sequence[ast.stmt]) -> None:
        for stmt in stmts:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if not _is_dunder_name(stmt.name):
                    if len(stmt.name) >= 4:
                        mod_syms.add(stmt.name)
                    elif module_stem:
                        mod_syms.add(f"{module_stem}.{stmt.name}")
            elif isinstance(stmt, ast.ClassDef):
                _walk_class(stmt, None)
            elif isinstance(stmt, ast.Assign):
                for target in stmt.targets:
                    for name in _collect_assign_names(target):
                        if _is_dunder_name(name):
                            continue
                        if len(name) >= 4:
                            mod_syms.add(name)
                            if module_stem:
                                mod_syms.add(f"{module_stem}.{name}")
                        elif module_stem and any(ch.isalpha() for ch in name) and name == name.upper():
                            mod_syms.add(f"{module_stem}.{name}")
            elif isinstance(stmt, ast.AnnAssign):
                for name in _collect_assign_names(stmt.target):
                    if _is_dunder_name(name):
                        continue
                    if len(name) >= 4:
                        mod_syms.add(name)
                        if module_stem:
                            mod_syms.add(f"{module_stem}.{name}")
                    elif module_stem and any(ch.isalpha() for ch in name) and name == name.upper():
                        mod_syms.add(f"{module_stem}.{name}")
            elif isinstance(stmt, (ast.If, ast.Try, ast.With, ast.AsyncWith)):
                if isinstance(stmt, ast.If) and _is_type_checking_guard(stmt.test):
                    _walk_stmts(stmt.orelse)
                    continue
                for child in ast.iter_child_nodes(stmt):
                    if isinstance(child, ast.stmt):
                        _walk_stmts([child])
                    elif isinstance(child, ast.ExceptHandler):
                        _walk_stmts(child.body)

    _walk_stmts(tree.body)
    return frozenset(mod_syms), frozenset(cls_method_syms), frozenset(cls_names)


def _extract_module_defined_symbols(tree: ast.AST, module_stem: str | None) -> frozenset[str]:
    """Extract structural symbol names defined by a source module for transitive resolution."""
    mod_syms, cls_method_syms, _ = _extract_module_defined_symbols_split(tree, module_stem)
    return mod_syms | cls_method_syms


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
        attr_to_tests: dict[str, set[str]] | None = None,
        helper_attr_targets: dict[str, set[_HelperTarget]] | None = None,
        fixture_to_tests: dict[str, set[str]] | None = None,
        broken_test_files: frozenset[str] = frozenset(),
        module_defined_scoped_symbols: dict[str, frozenset[str]] | None = None,
        module_defined_class_method_symbols: dict[str, frozenset[str]] | None = None,
        module_defined_class_symbols: dict[str, frozenset[str]] | None = None,
        conftest_scope_tests: dict[str, frozenset[str]] | None = None,
        conftest_toplevel_mod_scopes: dict[str, set[str]] | None = None,
        conftest_autouse_mod_scopes: dict[str, set[str]] | None = None,
        conftest_fixture_mod_targets: dict[str, set[tuple[str, str]]] | None = None,
        pkg_reexports: dict[str, frozenset[str]] | None = None,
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
        self.attr_to_tests = attr_to_tests if attr_to_tests is not None else {}
        self.helper_attr_targets = helper_attr_targets if helper_attr_targets is not None else {}
        self.fixture_to_tests = fixture_to_tests if fixture_to_tests is not None else {}
        self.broken_test_files = broken_test_files
        self.module_defined_scoped_symbols = (
            module_defined_scoped_symbols if module_defined_scoped_symbols is not None else {}
        )
        self.module_defined_class_method_symbols = (
            module_defined_class_method_symbols
            if module_defined_class_method_symbols is not None
            else {}
        )
        self.module_defined_class_symbols = (
            module_defined_class_symbols if module_defined_class_symbols is not None else {}
        )
        self.conftest_scope_tests = conftest_scope_tests if conftest_scope_tests is not None else {}
        self.conftest_toplevel_mod_scopes = (
            conftest_toplevel_mod_scopes if conftest_toplevel_mod_scopes is not None else {}
        )
        self.conftest_autouse_mod_scopes = (
            conftest_autouse_mod_scopes if conftest_autouse_mod_scopes is not None else {}
        )
        self.conftest_fixture_mod_targets = (
            conftest_fixture_mod_targets if conftest_fixture_mod_targets is not None else {}
        )
        self.pkg_reexports = pkg_reexports if pkg_reexports is not None else {}

    @classmethod
    def build(cls, target_root: Path, cfg: MergeGateConfig) -> SelectorIndex:
        """Scan source, test, and helper/conftest files under ``target_root`` in a single pass."""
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

        # Phase 1: Parse source files first for known_modules, __init__.py re-exports,
        # reverse_import_graph, and split module/class defined symbol maps.
        source_mod_info: dict[str, tuple[str, bool]] = {}
        known_modules_set: set[str] = set()
        for rel, _ in source_files_list:
            mod_name, is_pkg = _rel_to_module_info(rel, root_prefixes)
            if mod_name:
                source_mod_info[rel] = (mod_name, is_pkg)
                known_modules_set.add(mod_name)
        known_modules = frozenset(known_modules_set)

        reverse_import_graph: dict[str, set[str]] = defaultdict(set)
        pkg_reexports_mut: dict[str, set[str]] = defaultdict(set)
        module_defined_symbols: dict[str, frozenset[str]] = {}
        module_defined_scoped_symbols: dict[str, frozenset[str]] = {}
        module_defined_class_method_symbols: dict[str, frozenset[str]] = {}
        module_defined_class_symbols: dict[str, frozenset[str]] = {}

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
            if is_pkg:
                for export_key, reexport_targets in _extract_pkg_reexports(
                    src_tree, mod_name, known_modules
                ).items():
                    pkg_reexports_mut[export_key].update(reexport_targets)
            mod_syms, cls_meth_syms, cls_syms = _extract_module_defined_symbols_split(
                src_tree,
                module_stem_for_path(rel),
            )
            module_defined_scoped_symbols[mod_name] = mod_syms
            module_defined_class_method_symbols[mod_name] = cls_meth_syms
            module_defined_class_symbols[mod_name] = cls_syms
            module_defined_symbols[mod_name] = mod_syms | cls_meth_syms

        pkg_reexports: dict[str, frozenset[str]] = {
            key: frozenset(vals) for key, vals in pkg_reexports_mut.items()
        }

        # Phase 2: Index test files with expanded module refs, attr_idents, and fixture requests.
        ident_to_tests: dict[str, set[str]] = defaultdict(set)
        short_call_to_tests: dict[str, set[str]] = defaultdict(set)
        dotted_to_tests: dict[str, set[str]] = defaultdict(set)
        module_import_to_tests: dict[str, set[str]] = defaultdict(set)
        attr_to_tests: dict[str, set[str]] = defaultdict(set)
        fixture_to_tests: dict[str, set[str]] = defaultdict(set)
        broken_test_files_set: set[str] = set()

        for rel, text in _read_files_ordered(test_files_list):
            t_mod, t_is_pkg = _rel_to_module_info(rel, root_prefixes)
            try:
                test_tree = ast.parse(text)
                refs = _extract_from_ast(test_tree, importer_mod=t_mod, is_package=t_is_pkg)
            except (SyntaxError, ValueError):
                broken_test_files_set.add(rel)
                refs = _extract_from_broken_source(text)
            for tok in refs.idents:
                ident_to_tests[tok].add(rel)
            for short_tok in refs.short_calls:
                short_call_to_tests[short_tok].add(rel)
            for pair in refs.dotted:
                dotted_to_tests[pair].add(rel)
            for attr_tok in refs.attr_idents:
                attr_to_tests[attr_tok].add(rel)
            for fix_tok in refs.fixture_requests:
                fixture_to_tests[fix_tok].add(rel)
            expanded_mods = _expand_module_refs(
                refs.imported_modules,
                refs.dotted,
                refs.patch_targets,
                pkg_reexports,
                known_modules,
                root_prefixes,
            )
            for mod in expanded_mods:
                module_import_to_tests[mod].add(rel)

        test_files_tuple = tuple(rel for rel, _ in test_files_list)

        # Phase 3: Index test helpers and conftest.py files with scope-aware fixture/autouse graphs.
        helper_ident_targets: dict[str, set[_HelperTarget]] = defaultdict(set)
        helper_short_call_targets: dict[str, set[_HelperTarget]] = defaultdict(set)
        helper_dotted_targets: dict[str, set[_HelperTarget]] = defaultdict(set)
        helper_module_targets: dict[str, set[_HelperTarget]] = defaultdict(set)
        helper_attr_targets: dict[str, set[_HelperTarget]] = defaultdict(set)
        conftest_scope_tests: dict[str, frozenset[str]] = {}
        conftest_toplevel_mod_scopes: dict[str, set[str]] = defaultdict(set)
        conftest_autouse_mod_scopes: dict[str, set[str]] = defaultdict(set)
        conftest_fixture_mod_targets: dict[str, set[tuple[str, str]]] = defaultdict(set)
        broken_helpers: list[str] = []

        for rel, text in _read_files_ordered(helper_files_list):
            aliases = _helper_module_aliases(rel)
            h_mod, h_is_pkg = _rel_to_module_info(rel, root_prefixes)
            is_conftest = PurePosixPath(rel).name == "conftest.py"
            try:
                tree = ast.parse(text)
            except (SyntaxError, ValueError):
                broken_helpers.append(rel)
                continue

            if is_conftest:
                parent_dir = PurePosixPath(rel).parent.as_posix()
                conftest_scope = "" if parent_dir in ("", ".") else parent_dir
                if conftest_scope not in conftest_scope_tests:
                    if conftest_scope == "":
                        conftest_scope_tests[conftest_scope] = frozenset(test_files_tuple)
                    else:
                        scope_pref = conftest_scope + "/"
                        conftest_scope_tests[conftest_scope] = frozenset(
                            tf for tf in test_files_tuple if tf.startswith(scope_pref)
                        )

                local_bindings, used_in_defs = _collect_conftest_local_bindings(
                    tree, h_mod, h_is_pkg, pkg_reexports, known_modules, root_prefixes
                )

                # Build primary target and intra-conftest def call graph so private helpers called by fixtures propagate
                fn_primary_target: dict[str, _HelperTarget] = {}
                fn_ref_names: dict[str, set[str]] = {}
                for stmt in tree.body:
                    if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        _, is_autouse, custom_name = _fixture_decorator_info(stmt)
                        is_pytest_hook = stmt.name.startswith("pytest_")
                        if is_autouse or is_pytest_hook:
                            t_fn = _HelperTarget(
                                helper_sym=stmt.name,
                                helper_mods=aliases,
                                conftest_scope=conftest_scope,
                                broadcast_conftest=True,
                            )
                        else:
                            fnames = (custom_name,) if custom_name else (stmt.name,)
                            t_fn = _HelperTarget(
                                helper_sym=stmt.name,
                                helper_mods=aliases,
                                conftest_scope=conftest_scope,
                                broadcast_conftest=False,
                                fixture_names=fnames,
                            )
                        fn_primary_target[stmt.name] = t_fn
                        if custom_name:
                            fn_primary_target[custom_name] = t_fn
                        fn_ref_names[stmt.name] = _ast_referenced_names(stmt)

                def_callers: dict[str, set[str]] = defaultdict(set)
                for caller_name, rnames in fn_ref_names.items():
                    for rname in rnames:
                        if rname != caller_name and rname in fn_primary_target:
                            def_callers[rname].add(caller_name)

                for stmt in tree.body:
                    if _is_docstring_stmt(stmt):
                        continue
                    refs = _extract_from_ast(stmt, importer_mod=h_mod, is_package=h_is_pkg)
                    stmt_mods = _expand_module_refs(
                        refs.imported_modules,
                        refs.dotted,
                        refs.patch_targets,
                        pkg_reexports,
                        known_modules,
                        root_prefixes,
                    )
                    for rname in _ast_referenced_names(stmt):
                        bound_mods = local_bindings.get(rname)
                        if bound_mods:
                            stmt_mods.update(bound_mods)

                    targets: list[_HelperTarget] = []
                    if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        _, is_autouse, custom_name = _fixture_decorator_info(stmt)
                        is_pytest_hook = stmt.name.startswith("pytest_")
                        primary = fn_primary_target[stmt.name]
                        targets.append(primary)
                        if is_autouse:
                            for mod in stmt_mods:
                                conftest_autouse_mod_scopes[mod].add(conftest_scope)
                        elif is_pytest_hook:
                            for mod in stmt_mods:
                                conftest_toplevel_mod_scopes[mod].add(conftest_scope)
                        else:
                            for mod in stmt_mods:
                                for fname in primary.fixture_names:
                                    conftest_fixture_mod_targets[mod].add((conftest_scope, fname))

                        # Propagate through intra-conftest callers (e.g. fixture calling private helper)
                        seen_callers: set[str] = {stmt.name}
                        caller_q: deque[str] = deque([stmt.name])
                        if custom_name and custom_name not in seen_callers:
                            seen_callers.add(custom_name)
                            caller_q.append(custom_name)
                        while caller_q:
                            cur_fn = caller_q.popleft()
                            for caller in def_callers.get(cur_fn, ()):
                                if caller not in seen_callers:
                                    seen_callers.add(caller)
                                    caller_q.append(caller)
                                    targets.append(fn_primary_target[caller])
                    elif isinstance(stmt, ast.ClassDef):
                        targets.append(
                            _HelperTarget(
                                helper_sym=stmt.name,
                                helper_mods=aliases,
                                conftest_scope=conftest_scope,
                                broadcast_conftest=False,
                            )
                        )
                    elif isinstance(stmt, (ast.Import, ast.ImportFrom)):
                        bound_names: list[str] = []
                        has_star = False
                        if isinstance(stmt, ast.Import):
                            for alias in stmt.names:
                                t_name = alias.name.strip()
                                if alias.asname:
                                    bound_names.append(alias.asname)
                                elif t_name:
                                    bound_names.append(t_name)
                                    if "." in t_name:
                                        bound_names.append(t_name.split(".", 1)[0])
                        else:
                            for alias in stmt.names:
                                if alias.name == "*":
                                    has_star = True
                                else:
                                    bound_names.append(alias.asname or alias.name)
                        is_side_effect_import = has_star or (
                            bool(bound_names) and not any(b in used_in_defs for b in bound_names)
                        )
                        if is_side_effect_import:
                            for mod in stmt_mods:
                                conftest_toplevel_mod_scopes[mod].add(conftest_scope)
                        targets.append(
                            _HelperTarget(
                                helper_sym=None,
                                helper_mods=aliases,
                                conftest_scope=conftest_scope,
                                broadcast_conftest=is_side_effect_import,
                            )
                        )
                    elif isinstance(stmt, ast.Assign):
                        names = [n for t in stmt.targets for n in _collect_assign_names(t)]
                        has_exec_mod = bool(stmt_mods)
                        if has_exec_mod:
                            for mod in stmt_mods:
                                conftest_toplevel_mod_scopes[mod].add(conftest_scope)
                        if names:
                            for name in names:
                                targets.append(
                                    _HelperTarget(
                                        helper_sym=name,
                                        helper_mods=aliases,
                                        conftest_scope=conftest_scope,
                                        broadcast_conftest=has_exec_mod,
                                    )
                                )
                        else:
                            targets.append(
                                _HelperTarget(
                                    helper_sym=None,
                                    helper_mods=aliases,
                                    conftest_scope=conftest_scope,
                                    broadcast_conftest=has_exec_mod,
                                )
                            )
                    elif isinstance(stmt, ast.AnnAssign):
                        names = _collect_assign_names(stmt.target)
                        has_exec_mod = bool(stmt_mods)
                        if has_exec_mod:
                            for mod in stmt_mods:
                                conftest_toplevel_mod_scopes[mod].add(conftest_scope)
                        if names:
                            for name in names:
                                targets.append(
                                    _HelperTarget(
                                        helper_sym=name,
                                        helper_mods=aliases,
                                        conftest_scope=conftest_scope,
                                        broadcast_conftest=has_exec_mod,
                                    )
                                )
                        else:
                            targets.append(
                                _HelperTarget(
                                    helper_sym=None,
                                    helper_mods=aliases,
                                    conftest_scope=conftest_scope,
                                    broadcast_conftest=has_exec_mod,
                                )
                            )
                    else:
                        for mod in stmt_mods:
                            conftest_toplevel_mod_scopes[mod].add(conftest_scope)
                        targets.append(
                            _HelperTarget(
                                helper_sym=None,
                                helper_mods=aliases,
                                conftest_scope=conftest_scope,
                                broadcast_conftest=True,
                            )
                        )

                    for target in targets:
                        for tok in refs.idents:
                            helper_ident_targets[tok].add(target)
                        for short_tok in refs.short_calls:
                            helper_short_call_targets[short_tok].add(target)
                        for pair in refs.dotted:
                            helper_dotted_targets[pair].add(target)
                        for attr_tok in refs.attr_idents:
                            helper_attr_targets[attr_tok].add(target)
                        for mod in stmt_mods:
                            helper_module_targets[mod].add(target)
                continue

            for stmt in tree.body:
                targets = []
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
                expanded_h_mods = _expand_module_refs(
                    refs.imported_modules,
                    refs.dotted,
                    refs.patch_targets,
                    pkg_reexports,
                    known_modules,
                    root_prefixes,
                )
                for target in targets:
                    for tok in refs.idents:
                        helper_ident_targets[tok].add(target)
                    for short_tok in refs.short_calls:
                        helper_short_call_targets[short_tok].add(target)
                    for pair in refs.dotted:
                        helper_dotted_targets[pair].add(target)
                    for attr_tok in refs.attr_idents:
                        helper_attr_targets[attr_tok].add(target)
                    for mod in expanded_h_mods:
                        helper_module_targets[mod].add(target)

        return cls(
            test_files=test_files_tuple,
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
            attr_to_tests=dict(attr_to_tests),
            helper_attr_targets=dict(helper_attr_targets),
            fixture_to_tests=dict(fixture_to_tests),
            broken_test_files=frozenset(broken_test_files_set),
            module_defined_scoped_symbols=module_defined_scoped_symbols,
            module_defined_class_method_symbols=module_defined_class_method_symbols,
            module_defined_class_symbols=module_defined_class_symbols,
            conftest_scope_tests=conftest_scope_tests,
            conftest_toplevel_mod_scopes=dict(conftest_toplevel_mod_scopes),
            conftest_autouse_mod_scopes=dict(conftest_autouse_mod_scopes),
            conftest_fixture_mod_targets=dict(conftest_fixture_mod_targets),
            pkg_reexports=pkg_reexports,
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

    def _tests_for_helper_target(self, target: _HelperTarget) -> set[str]:
        matched: set[str] = set()
        if target.conftest_scope is not None:
            scope_tests = self.conftest_scope_tests.get(target.conftest_scope, frozenset())
            if target.broadcast_conftest:
                matched.update(scope_tests)
            for fname in target.fixture_names:
                fix_hits = self.fixture_to_tests.get(fname)
                if fix_hits:
                    matched.update(fix_hits.intersection(scope_tests))
                if self.broken_test_files:
                    matched.update(
                        self._direct_tests_for_symbol(fname)
                        .intersection(self.broken_test_files)
                        .intersection(scope_tests)
                    )
            for h_mod in target.helper_mods:
                matched.update(self.module_import_to_tests.get(h_mod, ()))
            return matched
        if target.helper_sym is not None:
            matched.update(self._direct_tests_for_symbol(target.helper_sym))
        for h_mod in target.helper_mods:
            matched.update(self.module_import_to_tests.get(h_mod, ()))
        return matched

    def resolve_symbol(self, sym: str) -> set[str]:
        """Return all test files referencing ``sym`` directly or via 1-hop test helpers."""
        matched = self._direct_tests_for_symbol(sym)
        for target in self._helper_targets_for_symbol(sym):
            matched.update(self._tests_for_helper_target(target))
        return matched

    def resolve_module_qualified_symbol(self, src_mod: str, sym: str) -> set[str]:
        """Resolve ``src_mod.sym`` across imports, re-exports, patches, dotted refs, and helpers."""
        if not src_mod or not sym or "." in sym:
            return set()
        qualified = f"{src_mod}.{sym}"
        matched = self._direct_reachable_for_module(qualified)
        matched.update(self.resolve_symbol(qualified))
        return matched

    def resolve_module_scoped_symbol(
        self,
        sym: str,
        *,
        src_mod: str = "",
        reachable_tests: set[str] | frozenset[str] | None = None,
    ) -> set[str]:
        """Resolve a module-scoped symbol intersected with ``reachable_tests`` plus qualified short refs."""
        matched = self.resolve_symbol(sym)
        if reachable_tests is not None:
            matched = matched.intersection(reachable_tests)
        if src_mod and len(sym) < 4 and "." not in sym:
            qual_hits = self.resolve_module_qualified_symbol(src_mod, sym)
            if reachable_tests is not None:
                qual_hits = qual_hits.intersection(reachable_tests)
            matched.update(qual_hits)
        return matched

    def resolve_class_or_method_symbol(
        self,
        sym: str,
        *,
        is_class: bool = False,
        reachable_tests: set[str] | frozenset[str] | None = None,
        src_mod: str = "",
        src_stem: str | None = None,
    ) -> set[str]:
        """Resolve a class or method symbol while preserving duck-typed attribute/call recall."""
        if "." in sym or len(sym) < 4 or is_class:
            matched = self.resolve_symbol(sym)
            if is_class and reachable_tests is not None and src_stem and sym.startswith(f"{src_stem}."):
                matched = matched.intersection(reachable_tests)
            if is_class and src_mod and len(sym) < 4 and "." not in sym:
                matched.update(self.resolve_module_qualified_symbol(src_mod, sym))
            return matched
        matched = set(self.attr_to_tests.get(sym, ()))
        for target in self.helper_attr_targets.get(sym, ()):
            matched.update(self._tests_for_helper_target(target))
        if reachable_tests:
            matched.update(self.resolve_symbol(sym).intersection(reachable_tests))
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

    def _direct_reachable_for_module(self, mod_name: str) -> set[str]:
        matched = set(self.module_import_to_tests.get(mod_name, ()))
        for target in self.helper_module_targets.get(mod_name, ()):
            matched.update(self._tests_for_helper_target(target))
        for scope in self.conftest_toplevel_mod_scopes.get(mod_name, ()):
            matched.update(self.conftest_scope_tests.get(scope, ()))
        for scope in self.conftest_autouse_mod_scopes.get(mod_name, ()):
            matched.update(self.conftest_scope_tests.get(scope, ()))
        for scope, fname in self.conftest_fixture_mod_targets.get(mod_name, ()):
            scope_tests = self.conftest_scope_tests.get(scope, frozenset())
            fix_hits = self.fixture_to_tests.get(fname)
            if fix_hits:
                matched.update(fix_hits.intersection(scope_tests))
            if self.broken_test_files:
                matched.update(
                    self._direct_tests_for_symbol(fname)
                    .intersection(self.broken_test_files)
                    .intersection(scope_tests)
                )
        return matched

    def reachable_tests_for_module(
        self,
        mod_name: str,
        *,
        include_broken: bool = True,
    ) -> set[str]:
        """Return all test files that can reach ``mod_name`` directly, transitively, or via helpers/conftest."""
        if not mod_name:
            return set(self.broken_test_files) if include_broken else set()
        reachable: set[str] = set()
        for m in (mod_name, *self.transitive_dependents(mod_name)):
            reachable.update(self._direct_reachable_for_module(m))
        if include_broken:
            reachable.update(self.broken_test_files)
        return reachable

    def resolve_module(self, mod_name: str) -> set[str]:
        """Return test files reaching ``mod_name`` or referencing its scoped/class/method symbols."""
        if not mod_name:
            return set()
        matched = self._direct_reachable_for_module(mod_name)
        reachable = self.reachable_tests_for_module(mod_name, include_broken=True)
        has_split = (
            mod_name in self.module_defined_scoped_symbols
            or mod_name in self.module_defined_class_method_symbols
        )
        if has_split:
            mod_stem = mod_name.rsplit(".", 1)[-1]
            for sym in self.module_defined_scoped_symbols.get(mod_name, ()):
                matched.update(
                    self.resolve_module_scoped_symbol(sym, src_mod=mod_name, reachable_tests=reachable)
                )
            cls_names = self.module_defined_class_symbols.get(mod_name, frozenset())
            for sym in self.module_defined_class_method_symbols.get(mod_name, ()):
                matched.update(
                    self.resolve_class_or_method_symbol(
                        sym,
                        is_class=(sym in cls_names),
                        reachable_tests=reachable,
                        src_mod=mod_name,
                        src_stem=mod_stem,
                    )
                )
        else:
            for sym in self.module_defined_symbols.get(mod_name, ()):
                matched.update(self.resolve_symbol(sym).intersection(reachable))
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
    has_existing_module_semantic_changes = False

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
            helper_syms = changed_symbols(old_src, new_src, file_path=rel)
            all_changed_symbols.update(helper_syms)
            if "*" in helper_syms:
                full_suite = True
            else:
                aliases = _helper_module_aliases(rel)
                for sym in helper_syms:
                    for test_file in idx.resolve_symbol(sym):
                        reasons_map[test_file].add(sym)
                    for alias in aliases:
                        for test_file in idx.module_import_to_tests.get(alias, ()):
                            reasons_map[test_file].add(sym)
            continue

        if is_source_file(rel, cfg, target_root):
            diff = changed_symbols_detailed(old_src, new_src, file_path=rel)
            syms = diff.all_symbols
            semantic_change = bool(syms) or has_semantic_ast_change(old_src, new_src)
            if semantic_change:
                has_semantic_source_changes = True
                all_changed_symbols.update(syms)
                if "*" in syms:
                    full_suite = True
                else:
                    src_mod, _ = _rel_to_module_info(rel, root_prefixes)
                    src_stem = module_stem_for_path(rel)
                    if diff.is_new_module:
                        if src_mod:
                            reachable = idx.reachable_tests_for_module(src_mod, include_broken=False)
                            if reachable:
                                has_existing_module_semantic_changes = True
                                for sym in diff.module_scoped_symbols:
                                    for test_file in idx.resolve_module_scoped_symbol(
                                        sym, src_mod=src_mod, reachable_tests=reachable
                                    ):
                                        reasons_map[test_file].add(sym)
                                for sym in diff.class_and_method_symbols:
                                    cls_hits = idx.resolve_class_or_method_symbol(
                                        sym,
                                        is_class=(sym in diff.class_symbols),
                                        reachable_tests=reachable,
                                        src_mod=src_mod,
                                        src_stem=src_stem,
                                    )
                                    for test_file in cls_hits.intersection(reachable):
                                        reasons_map[test_file].add(sym)
                                for dep_mod in idx.transitive_dependents(src_mod):
                                    for test_file in idx.resolve_module(dep_mod):
                                        reasons_map[test_file].add(f"transitive:{dep_mod}")
                                if not syms:
                                    for test_file in idx.resolve_module(src_mod):
                                        reasons_map[test_file].add(f"module:{src_mod}")
                    else:
                        has_existing_module_semantic_changes = True
                        reachable_existing = (
                            idx.reachable_tests_for_module(src_mod, include_broken=True)
                            if src_mod
                            else None
                        )
                        for sym in diff.module_scoped_symbols:
                            matched_tests = idx.resolve_module_scoped_symbol(
                                sym,
                                src_mod=src_mod,
                                reachable_tests=reachable_existing,
                            )
                            for test_file in matched_tests:
                                reasons_map[test_file].add(sym)
                        for sym in diff.class_and_method_symbols:
                            matched_tests = idx.resolve_class_or_method_symbol(
                                sym,
                                is_class=(sym in diff.class_symbols),
                                reachable_tests=reachable_existing,
                                src_mod=src_mod,
                                src_stem=src_stem,
                            )
                            for test_file in matched_tests:
                                reasons_map[test_file].add(sym)
                        if src_mod:
                            for dep_mod in idx.transitive_dependents(src_mod):
                                for test_file in idx.resolve_module(dep_mod):
                                    reasons_map[test_file].add(f"transitive:{dep_mod}")
                            if not syms:
                                for test_file in idx.resolve_module(src_mod):
                                    reasons_map[test_file].add(f"module:{src_mod}")

    if has_existing_module_semantic_changes and not full_suite:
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
