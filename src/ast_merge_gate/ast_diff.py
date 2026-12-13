"""Comment- and docstring-invariant structural Python AST differ and integrity checks."""
from __future__ import annotations

import ast
import io
import math
import re
import tokenize
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from .config import (
    MergeGateConfig,
    is_contained_relative_posix,
    matches_any_glob,
    normalize_posix_rel,
    resolve_contained_path,
)
from .worktree import read_git_blob


def _is_docstring_stmt(stmt: ast.stmt) -> bool:
    return (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Constant)
        and isinstance(stmt.value.value, str)
    )


class _DocstringStripper(ast.NodeTransformer):
    """Strip leading docstrings from modules, classes, and functions before dumping."""

    def visit_Module(self, node: ast.Module) -> ast.Module:
        if node.body and _is_docstring_stmt(node.body[0]):
            node.body = node.body[1:]
        self.generic_visit(node)
        return node

    def _strip_def_body(self, node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        if node.body and _is_docstring_stmt(node.body[0]):
            if len(node.body) == 1:
                node.body = [ast.Pass()]
            else:
                node.body = node.body[1:]
        self.generic_visit(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> ast.ClassDef:
        self._strip_def_body(node)
        return node

    def visit_FunctionDef(self, node: ast.FunctionDef) -> ast.FunctionDef:
        self._strip_def_body(node)
        return node

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> ast.AsyncFunctionDef:
        self._strip_def_body(node)
        return node


def _strip_docstrings(node: ast.AST) -> ast.AST:
    """Return ``node`` with all module/class/function docstrings stripped in place."""
    result = _DocstringStripper().visit(node)
    return result if isinstance(result, ast.AST) else node


def _is_dunder(name: str) -> bool:
    return name.startswith("__") and name.endswith("__")


def _collect_target_names(target: ast.AST) -> list[str]:
    names: list[str] = []
    if isinstance(target, ast.Name):
        names.append(target.id)
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            names.extend(_collect_target_names(elt))
    elif isinstance(target, ast.Starred):
        names.extend(_collect_target_names(target.value))
    return names


@dataclass(frozen=True)
class ScopedSymbolDiff:
    """Structurally changed symbols partitioned into module-scoped vs class/method scopes."""

    all_symbols: frozenset[str]
    is_new_module: bool
    module_scoped_symbols: frozenset[str]
    class_and_method_symbols: frozenset[str]
    class_symbols: frozenset[str] = frozenset()


def _add_unit(units: dict[str, list[str]], key: str, digest: str) -> None:
    units[key].append(digest)


def _extract_nested_from_function(
    func_node: ast.FunctionDef | ast.AsyncFunctionDef,
    module_units: dict[str, list[str]],
    class_units: dict[str, list[str]],
    *,
    class_chain: str | None,
    class_name_units: dict[str, list[str]] | None = None,
) -> None:
    for stmt in func_node.body:
        _walk_nested_stmt(
            stmt,
            module_units,
            class_units,
            class_chain=class_chain,
            class_name_units=class_name_units,
        )


def _walk_nested_stmt(
    stmt: ast.stmt,
    module_units: dict[str, list[str]],
    class_units: dict[str, list[str]],
    *,
    class_chain: str | None,
    class_name_units: dict[str, list[str]] | None = None,
) -> None:
    if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
        fn_dump = ast.dump(stmt, include_attributes=False)
        if class_chain is None:
            _add_unit(module_units, stmt.name, fn_dump)
        else:
            _add_unit(class_units, f"{class_chain}.{stmt.name}", fn_dump)
            if not _is_dunder(stmt.name):
                _add_unit(class_units, stmt.name, fn_dump)
        _extract_nested_from_function(
            stmt,
            module_units,
            class_units,
            class_chain=None,
            class_name_units=class_name_units,
        )
    elif isinstance(stmt, ast.ClassDef):
        _process_class(
            stmt,
            module_units,
            class_units,
            parent_chain=class_chain,
            class_name_units=class_name_units,
        )
    else:
        for child in ast.iter_child_nodes(stmt):
            if isinstance(child, ast.stmt):
                _walk_nested_stmt(
                    child,
                    module_units,
                    class_units,
                    class_chain=class_chain,
                    class_name_units=class_name_units,
                )


def _process_class(
    cls_node: ast.ClassDef,
    module_units: dict[str, list[str]],
    class_units: dict[str, list[str]],
    *,
    parent_chain: str | None,
    module_stem: str | None = None,
    class_name_units: dict[str, list[str]] | None = None,
) -> None:
    chain = f"{parent_chain}.{cls_node.name}" if parent_chain else cls_node.name
    header_parts: list[str] = [
        f"name={cls_node.name}",
        "bases=" + ",".join(ast.dump(b, include_attributes=False) for b in cls_node.bases),
        "keywords=" + ",".join(ast.dump(k, include_attributes=False) for k in cls_node.keywords),
        "decorators=" + ",".join(ast.dump(d, include_attributes=False) for d in cls_node.decorator_list),
    ]
    type_params = getattr(cls_node, "type_params", None)
    if type_params:
        header_parts.append(
            "type_params=" + ",".join(ast.dump(tp, include_attributes=False) for tp in type_params)
        )

    for stmt in cls_node.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            fn_dump = ast.dump(stmt, include_attributes=False)
            _add_unit(class_units, f"{chain}.{stmt.name}", fn_dump)
            if _is_dunder(stmt.name):
                header_parts.append(f"dunder:{stmt.name}={fn_dump}")
            else:
                _add_unit(class_units, stmt.name, fn_dump)
            _extract_nested_from_function(
                stmt,
                module_units,
                class_units,
                class_chain=None,
                class_name_units=class_name_units,
            )
        elif isinstance(stmt, ast.ClassDef):
            header_parts.append(f"nested_class:{stmt.name}")
            _process_class(
                stmt,
                module_units,
                class_units,
                parent_chain=chain,
                class_name_units=class_name_units,
            )
        else:
            header_parts.append("stmt:" + ast.dump(stmt, include_attributes=False))
            for child in ast.iter_child_nodes(stmt):
                if isinstance(child, ast.stmt):
                    _walk_nested_stmt(
                        child,
                        module_units,
                        class_units,
                        class_chain=chain,
                        class_name_units=class_name_units,
                    )

    cls_digest = "\n".join(header_parts)
    _add_unit(class_units, chain, cls_digest)
    if class_name_units is not None:
        _add_unit(class_name_units, chain, cls_digest)
    if (
        parent_chain is None
        and module_stem
        and len(cls_node.name) < 4
        and not _is_dunder(cls_node.name)
    ):
        stem_cls = f"{module_stem}.{cls_node.name}"
        _add_unit(class_units, stem_cls, cls_digest)
        if class_name_units is not None:
            _add_unit(class_name_units, stem_cls, cls_digest)
    if parent_chain is not None:
        _add_unit(class_units, cls_node.name, cls_digest)
        if class_name_units is not None:
            _add_unit(class_name_units, cls_node.name, cls_digest)


def _record_module_constant(
    name: str,
    stmt_dump: str,
    units: dict[str, list[str]],
    *,
    module_stem: str | None,
) -> None:
    if len(name) >= 4:
        _add_unit(units, name, stmt_dump)
        if module_stem:
            _add_unit(units, f"{module_stem}.{name}", stmt_dump)
    elif module_stem and any(ch.isalpha() for ch in name) and name == name.upper():
        _add_unit(units, f"{module_stem}.{name}", stmt_dump)


def _process_module_stmt(
    stmt: ast.stmt,
    module_units: dict[str, list[str]],
    class_units: dict[str, list[str]],
    *,
    module_stem: str | None,
    class_name_units: dict[str, list[str]] | None = None,
) -> None:
    if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
        fn_dump = ast.dump(stmt, include_attributes=False)
        _add_unit(module_units, stmt.name, fn_dump)
        if module_stem and len(stmt.name) < 4 and not _is_dunder(stmt.name):
            _add_unit(module_units, f"{module_stem}.{stmt.name}", fn_dump)
        _extract_nested_from_function(
            stmt,
            module_units,
            class_units,
            class_chain=None,
            class_name_units=class_name_units,
        )
    elif isinstance(stmt, ast.ClassDef):
        _process_class(
            stmt,
            module_units,
            class_units,
            parent_chain=None,
            module_stem=module_stem,
            class_name_units=class_name_units,
        )
    elif isinstance(stmt, ast.Assign):
        stmt_dump = ast.dump(stmt, include_attributes=False)
        for target in stmt.targets:
            for name in _collect_target_names(target):
                _record_module_constant(name, stmt_dump, module_units, module_stem=module_stem)
    elif isinstance(stmt, ast.AnnAssign):
        stmt_dump = ast.dump(stmt, include_attributes=False)
        for name in _collect_target_names(stmt.target):
            _record_module_constant(name, stmt_dump, module_units, module_stem=module_stem)
    elif isinstance(stmt, (ast.If, ast.Try, ast.With, ast.AsyncWith)):
        for child in ast.iter_child_nodes(stmt):
            if isinstance(child, ast.stmt):
                _process_module_stmt(
                    child,
                    module_units,
                    class_units,
                    module_stem=module_stem,
                    class_name_units=class_name_units,
                )
            elif isinstance(child, ast.ExceptHandler):
                for handler_stmt in child.body:
                    _process_module_stmt(
                        handler_stmt,
                        module_units,
                        class_units,
                        module_stem=module_stem,
                        class_name_units=class_name_units,
                    )


def extract_units(src: str, *, module_stem: str | None = None) -> dict[str, str]:
    """Parse ``src`` and return deterministic canonical digests per structural symbol."""
    tree = ast.parse(src)
    _strip_docstrings(tree)
    units: dict[str, list[str]] = defaultdict(list)
    for stmt in tree.body:
        _process_module_stmt(stmt, units, units, module_stem=module_stem)
    return {key: "\n".join(parts) for key, parts in units.items()}


def _extract_scoped_units(
    src: str,
    *,
    module_stem: str | None = None,
) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    """Parse ``src`` and return separate canonical digests for module, class/method, and class-name symbols."""
    tree = ast.parse(src)
    _strip_docstrings(tree)
    module_units: dict[str, list[str]] = defaultdict(list)
    class_units: dict[str, list[str]] = defaultdict(list)
    class_name_units: dict[str, list[str]] = defaultdict(list)
    for stmt in tree.body:
        _process_module_stmt(
            stmt,
            module_units,
            class_units,
            module_stem=module_stem,
            class_name_units=class_name_units,
        )
    return (
        {key: "\n".join(parts) for key, parts in module_units.items()},
        {key: "\n".join(parts) for key, parts in class_units.items()},
        {key: "\n".join(parts) for key, parts in class_name_units.items()},
    )


def module_stem_for_path(file_path: str | None) -> str | None:
    """Derive module stem from a relative path (using parent package for ``__init__.py``)."""
    if not file_path:
        return None
    norm = normalize_posix_rel(file_path)
    if not norm:
        return None
    posix = PurePosixPath(norm)
    stem = posix.parent.name if posix.stem == "__init__" else posix.stem
    if not stem or stem in (".", ".."):
        return None
    return stem


def changed_symbols_detailed(
    old_src: str | None,
    new_src: str | None,
    *,
    file_path: str | None = None,
) -> ScopedSymbolDiff:
    """Return structurally changed symbols partitioned by module vs class/method scope.

    Fails closed with ``all_symbols={"*"}`` if either version cannot be parsed as valid Python.
    """
    is_new_module = old_src is None
    stem = module_stem_for_path(file_path)
    try:
        old_mod, old_cls, old_cls_names = (
            _extract_scoped_units(old_src, module_stem=stem)
            if old_src is not None
            else ({}, {}, {})
        )
        new_mod, new_cls, new_cls_names = (
            _extract_scoped_units(new_src, module_stem=stem)
            if new_src is not None
            else ({}, {}, {})
        )
    except (SyntaxError, ValueError):
        star = frozenset({"*"})
        return ScopedSymbolDiff(
            all_symbols=star,
            is_new_module=is_new_module,
            module_scoped_symbols=star,
            class_and_method_symbols=frozenset(),
            class_symbols=frozenset(),
        )

    mod_diff = {
        key for key in (set(old_mod) | set(new_mod)) if old_mod.get(key) != new_mod.get(key)
    }
    cls_diff = {
        key for key in (set(old_cls) | set(new_cls)) if old_cls.get(key) != new_cls.get(key)
    }
    cls_name_diff = {
        key
        for key in (set(old_cls_names) | set(new_cls_names))
        if old_cls_names.get(key) != new_cls_names.get(key)
    }
    if old_src is not None and new_src is None and stem and len(stem) >= 4:
        mod_diff.add(stem)

    all_diff = frozenset(mod_diff | cls_diff)
    return ScopedSymbolDiff(
        all_symbols=all_diff,
        is_new_module=is_new_module,
        module_scoped_symbols=frozenset(mod_diff),
        class_and_method_symbols=frozenset(cls_diff),
        class_symbols=frozenset(cls_name_diff),
    )


def changed_symbols(
    old_src: str | None,
    new_src: str | None,
    *,
    file_path: str | None = None,
) -> set[str]:
    """Return the set of structurally changed symbol names between ``old_src`` and ``new_src``.

    Returns ``{"*"}`` (fail closed) if either version cannot be parsed as valid Python.
    """
    return set(changed_symbols_detailed(old_src, new_src, file_path=file_path).all_symbols)


def has_semantic_ast_change(old_src: str | None, new_src: str | None) -> bool:
    """Return True when ``old_src`` and ``new_src`` differ structurally beyond comments/docstrings/whitespace.

    Fails closed (returns ``True``) if either non-None side cannot be parsed as valid Python.
    """
    if old_src == new_src:
        return False
    if old_src is None or new_src is None:
        present = old_src if new_src is None else new_src
        if present is None:
            return False
        try:
            tree = ast.parse(present)
        except (SyntaxError, ValueError):
            return True
        _strip_docstrings(tree)
        return bool(tree.body)
    try:
        old_tree = ast.parse(old_src)
        new_tree = ast.parse(new_src)
    except (SyntaxError, ValueError):
        return True
    _strip_docstrings(old_tree)
    _strip_docstrings(new_tree)
    return ast.dump(old_tree, include_attributes=False) != ast.dump(new_tree, include_attributes=False)


def _is_test_integrity_path(rel_posix: str, cfg: MergeGateConfig | None = None) -> bool:
    """Return True when ``rel_posix`` is a Python test or conftest file."""
    norm = normalize_posix_rel(rel_posix)
    if not is_contained_relative_posix(norm) or not norm.endswith(".py"):
        return False
    if cfg is not None and matches_any_glob(norm, cfg.test_globs):
        return True
    if norm.startswith("tests/") or "/tests/" in norm:
        return True
    name = PurePosixPath(norm).name
    return name == "conftest.py" or name.startswith("test_") or name.endswith("_test.py")


def _is_test_case_file(rel_posix: str, cfg: MergeGateConfig | None = None) -> bool:
    """Return True when ``rel_posix`` is a Python test suite file (excluding non-test helpers)."""
    norm = normalize_posix_rel(rel_posix)
    if not is_contained_relative_posix(norm) or not norm.endswith(".py"):
        return False
    if cfg is not None and matches_any_glob(norm, cfg.test_globs):
        return True
    name = PurePosixPath(norm).name
    return name.startswith("test_") or name.endswith("_test.py")


def _is_zero_int_literal(expr: ast.expr) -> bool:
    if isinstance(expr, ast.Constant):
        return isinstance(expr.value, int) and not isinstance(expr.value, bool) and expr.value == 0
    if isinstance(expr, ast.UnaryOp) and isinstance(expr.op, (ast.UAdd, ast.USub)):
        return _is_zero_int_literal(expr.operand)
    return False


def _is_zero_or_none_exit_arg(expr: ast.expr) -> bool:
    if isinstance(expr, ast.Constant) and expr.value is None:
        return True
    return _is_zero_int_literal(expr)


def _resolve_numeric_expr(expr: ast.expr, env: Mapping[str, float] | None = None) -> float | None:
    """Extract a finite numeric literal or constant expression resolved via ``env``."""
    if isinstance(expr, ast.Constant):
        val = expr.value
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            fval = float(val)
            return fval if math.isfinite(fval) else None
        return None
    if isinstance(expr, ast.Name) and env is not None:
        return env.get(expr.id)
    if (
        isinstance(expr, ast.Attribute)
        and isinstance(expr.value, ast.Name)
        and env is not None
    ):
        return env.get(f"{expr.value.id}.{expr.attr}")
    if isinstance(expr, ast.UnaryOp) and isinstance(expr.op, (ast.UAdd, ast.USub)):
        inner = _resolve_numeric_expr(expr.operand, env)
        if inner is None:
            return None
        return -inner if isinstance(expr.op, ast.USub) else inner
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Pow)):
        left = _resolve_numeric_expr(expr.left, env)
        right = _resolve_numeric_expr(expr.right, env)
        if left is None or right is None:
            return None
        try:
            if isinstance(expr.op, ast.Add):
                res = left + right
            elif isinstance(expr.op, ast.Sub):
                res = left - right
            elif isinstance(expr.op, ast.Mult):
                res = left * right
            elif isinstance(expr.op, ast.Div):
                res = left / right
            else:
                res = float(left**right)
        except (ZeroDivisionError, OverflowError, ValueError):
            return None
        return res if math.isfinite(res) else None
    return None


def _extract_numeric_literal(expr: ast.expr) -> float | None:
    """Extract a finite numeric literal (supporting unary signs and constant arithmetic)."""
    return _resolve_numeric_expr(expr, None)


_NAN_WORD_RE = re.compile(r"\b(?:is_?|not_?|no_?)?nans?\b", re.IGNORECASE)
_CAMEL_BOUNDARY_RE = re.compile(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_BROAD_EXCEPTION_NAMES: frozenset[str] = frozenset({"AssertionError", "Exception", "BaseException"})
_IMPORT_GUARD_EXCEPTION_NAMES: frozenset[str] = frozenset({"ImportError", "ModuleNotFoundError"})


def _has_nan_token(text: str) -> bool:
    """Return True when ``text`` explicitly references NaN semantics as a standalone token."""
    normalized = text.replace("NaN", " nan ").replace("NAN", " nan ").replace("_", " ")
    normalized = _CAMEL_BOUNDARY_RE.sub(" ", normalized)
    return _NAN_WORD_RE.search(normalized) is not None


def _collect_nan_comment_lines(src: str | None) -> set[int]:
    """Return 1-based line numbers containing a Python comment referencing NaN semantics."""
    if not src:
        return set()
    lines: set[int] = set()
    try:
        for tok in tokenize.generate_tokens(io.StringIO(src).readline):
            if tok.type == tokenize.COMMENT and _has_nan_token(tok.string):
                lines.add(tok.start[0])
    except (tokenize.TokenError, IndentationError):
        pass
    return lines


def _is_pure_expr(expr: ast.expr) -> bool:
    """Return True when ``expr`` contains no calls, awaits, yields, comprehensions, or assignments."""
    if isinstance(expr, (ast.Name, ast.Constant)):
        return True
    if isinstance(expr, ast.Attribute):
        return _is_pure_expr(expr.value)
    if isinstance(expr, ast.Subscript):
        return _is_pure_expr(expr.value) and _is_pure_expr(expr.slice)
    if isinstance(expr, ast.Slice):
        return (
            (expr.lower is None or _is_pure_expr(expr.lower))
            and (expr.upper is None or _is_pure_expr(expr.upper))
            and (expr.step is None or _is_pure_expr(expr.step))
        )
    if isinstance(expr, ast.UnaryOp):
        return _is_pure_expr(expr.operand)
    if isinstance(expr, ast.BinOp):
        return _is_pure_expr(expr.left) and _is_pure_expr(expr.right)
    if isinstance(expr, ast.BoolOp):
        return all(_is_pure_expr(v) for v in expr.values)
    if isinstance(expr, (ast.Tuple, ast.List, ast.Set)):
        return all(_is_pure_expr(e) for e in expr.elts)
    if isinstance(expr, ast.Dict):
        return all(k is not None and _is_pure_expr(k) for k in expr.keys) and all(
            _is_pure_expr(v) for v in expr.values
        )
    if isinstance(expr, ast.IfExp):
        return _is_pure_expr(expr.test) and _is_pure_expr(expr.body) and _is_pure_expr(expr.orelse)
    if isinstance(expr, ast.JoinedStr):
        return all(_is_pure_expr(v) for v in expr.values)
    if isinstance(expr, ast.FormattedValue):
        return _is_pure_expr(expr.value) and (
            expr.format_spec is None or _is_pure_expr(expr.format_spec)
        )
    return False


def _is_same_pure_expr(left: ast.expr, right: ast.expr) -> bool:
    return _is_pure_expr(left) and ast.dump(left, include_attributes=False) == ast.dump(
        right, include_attributes=False
    )


def _is_empty_constant_iterable(expr: ast.expr) -> bool:
    """Return True when ``expr`` is statically guaranteed to iterate zero times."""
    if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
        return len(expr.elts) == 0
    if isinstance(expr, ast.Dict):
        return len(expr.keys) == 0
    if isinstance(expr, ast.Constant) and isinstance(expr.value, (str, bytes)):
        return len(expr.value) == 0
    if (
        isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Name)
        and expr.func.id == "range"
        and len(expr.args) == 1
        and not expr.keywords
    ):
        num = _extract_numeric_literal(expr.args[0])
        return num is not None and num <= 0
    return False


def _is_constant_falsy_expr(expr: ast.expr) -> bool:
    """Return True when ``expr`` is statically guaranteed to evaluate falsy."""
    if isinstance(expr, ast.Constant):
        return not bool(expr.value)
    if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
        return len(expr.elts) == 0
    if isinstance(expr, ast.Dict):
        return len(expr.keys) == 0
    if isinstance(expr, ast.UnaryOp) and isinstance(expr.op, ast.Not):
        return _is_constant_truthy_expr(expr.operand)
    if isinstance(expr, ast.BoolOp):
        if isinstance(expr.op, ast.And):
            return any(_is_constant_falsy_expr(v) for v in expr.values)
        if isinstance(expr.op, ast.Or):
            return all(_is_constant_falsy_expr(v) for v in expr.values)
    if isinstance(expr, ast.IfExp):
        if _is_constant_truthy_expr(expr.test):
            return _is_constant_falsy_expr(expr.body)
        if _is_constant_falsy_expr(expr.test):
            return _is_constant_falsy_expr(expr.orelse)
        return _is_constant_falsy_expr(expr.body) and _is_constant_falsy_expr(expr.orelse)
    if isinstance(expr, ast.Compare) and len(expr.ops) == 1 and len(expr.comparators) == 1:
        op = expr.ops[0]
        left = expr.left
        right = expr.comparators[0]
        if isinstance(op, ast.IsNot) and _is_same_pure_expr(left, right):
            return True
        if isinstance(left, ast.Constant) and isinstance(right, ast.Constant):
            left_v = left.value
            right_v = right.value
            same_typed_eq = type(left_v) is type(right_v) and left_v == right_v
            if isinstance(op, (ast.Eq, ast.Is)):
                return type(left_v) is type(right_v) and left_v != right_v
            if isinstance(op, (ast.NotEq, ast.IsNot)):
                return same_typed_eq
    return False


def _is_constant_truthy_expr(expr: ast.expr) -> bool:
    """Return True when ``expr`` is statically guaranteed to evaluate truthy."""
    if isinstance(expr, ast.Constant):
        return bool(expr.value)
    if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
        return len(expr.elts) > 0
    if isinstance(expr, ast.Dict):
        return len(expr.keys) > 0
    if isinstance(expr, ast.UnaryOp) and isinstance(expr.op, ast.Not):
        return _is_constant_falsy_expr(expr.operand)
    if isinstance(expr, ast.BoolOp):
        if isinstance(expr.op, ast.Or):
            return any(_is_constant_truthy_expr(v) for v in expr.values)
        if isinstance(expr.op, ast.And):
            return all(_is_constant_truthy_expr(v) for v in expr.values)
    if isinstance(expr, ast.IfExp):
        if _is_constant_truthy_expr(expr.test):
            return _is_constant_truthy_expr(expr.body)
        if _is_constant_falsy_expr(expr.test):
            return _is_constant_truthy_expr(expr.orelse)
        return _is_constant_truthy_expr(expr.body) and _is_constant_truthy_expr(expr.orelse)
    if isinstance(expr, ast.Compare) and len(expr.ops) == 1 and len(expr.comparators) == 1:
        op = expr.ops[0]
        left = expr.left
        right = expr.comparators[0]
        if isinstance(op, ast.Is) and _is_same_pure_expr(left, right):
            return True
        if isinstance(left, ast.Constant) and isinstance(right, ast.Constant):
            left_v = left.value
            right_v = right.value
            if isinstance(op, (ast.Eq, ast.Is)):
                return type(left_v) is type(right_v) and left_v == right_v
            if isinstance(op, (ast.NotEq, ast.IsNot)):
                return type(left_v) is type(right_v) and left_v != right_v
    return False


def _is_ellipsis_stmt(stmt: ast.stmt) -> bool:
    return (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Constant)
        and stmt.value.value is Ellipsis
    )


def _is_gutted_body(body: Sequence[ast.stmt]) -> bool:
    """Return True when ``body`` contains only docstrings, ``pass``, or ``...``."""
    return not any(
        not _is_docstring_stmt(stmt) and not isinstance(stmt, ast.Pass) and not _is_ellipsis_stmt(stmt)
        for stmt in body
    )


def _body_is_only_return(body: Sequence[ast.stmt]) -> ast.Return | None:
    """Return the sole ``ast.Return`` if ``body`` (ignoring docstrings) is only a bare return."""
    effective = [stmt for stmt in body if not _is_docstring_stmt(stmt)]
    if len(effective) == 1 and isinstance(effective[0], ast.Return):
        return effective[0]
    return None


def _collect_pytest_import_aliases(tree: ast.AST) -> tuple[set[str], set[str], set[str]]:
    """Collect aliases for ``pytest`` module, ``pytest.raises``/``warns``, and ``pytest.approx``."""
    pytest_mods: set[str] = {"pytest"}
    raises_warns_names: set[str] = set()
    approx_names: set[str] = {"approx"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "pytest":
                    pytest_mods.add(alias.asname or "pytest")
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module == "pytest":
            for alias in node.names:
                if alias.name in ("raises", "warns"):
                    raises_warns_names.add(alias.asname or alias.name)
                elif alias.name == "approx":
                    approx_names.add(alias.asname or "approx")
    return pytest_mods, raises_warns_names, approx_names


def _collect_test_and_non_test_functions(
    tree: ast.AST,
) -> tuple[
    dict[str, ast.FunctionDef | ast.AsyncFunctionDef],
    dict[str, ast.FunctionDef | ast.AsyncFunctionDef],
]:
    """Collect module- and class-level ``test_*`` functions separately from non-test functions."""
    test_funcs: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    non_test_funcs: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}

    def _walk_body(stmts: Sequence[ast.stmt], prefix: str) -> None:
        for stmt in stmts:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                qual = f"{prefix}.{stmt.name}" if prefix else stmt.name
                if stmt.name.startswith("test_"):
                    test_funcs[qual] = stmt
                else:
                    non_test_funcs[qual] = stmt
            elif isinstance(stmt, ast.ClassDef):
                cls_prefix = f"{prefix}.{stmt.name}" if prefix else stmt.name
                _walk_body(stmt.body, cls_prefix)

    if isinstance(tree, ast.Module):
        _walk_body(tree.body, "")
    return test_funcs, non_test_funcs


def _is_assertion_call(
    node: ast.Call,
    pytest_mods: set[str],
    raises_warns_names: set[str],
) -> bool:
    func = node.func
    if isinstance(func, ast.Attribute):
        attr = func.attr
        if attr.startswith("assert_"):
            return True
        if attr.startswith("assert") and len(attr) > 6 and attr[6].isupper():
            return True
        return (
            attr in ("raises", "warns")
            and isinstance(func.value, ast.Name)
            and func.value.id in pytest_mods
        )
    if isinstance(func, ast.Name):
        return func.id.startswith("assert_") or func.id in raises_warns_names
    return False


def _count_test_assertions(
    func_node: ast.FunctionDef | ast.AsyncFunctionDef,
    pytest_mods: set[str],
    raises_warns_names: set[str],
) -> int:
    """Count reachable assertions inside ``func_node`` (skipping statically unreachable branches)."""
    count = 0
    stack: list[ast.AST] = list(func_node.body)
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
            continue
        if isinstance(node, ast.If):
            stack.append(node.test)
            if _is_constant_falsy_expr(node.test):
                stack.extend(node.orelse)
            elif _is_constant_truthy_expr(node.test):
                stack.extend(node.body)
            else:
                stack.extend(node.body)
                stack.extend(node.orelse)
            continue
        if isinstance(node, ast.While):
            stack.append(node.test)
            if _is_constant_falsy_expr(node.test):
                stack.extend(node.orelse)
            else:
                stack.extend(node.body)
                stack.extend(node.orelse)
            continue
        if isinstance(node, ast.For):
            stack.append(node.target)
            stack.append(node.iter)
            if _is_empty_constant_iterable(node.iter):
                stack.extend(node.orelse)
            else:
                stack.extend(node.body)
                stack.extend(node.orelse)
            continue
        if isinstance(node, ast.Assert) or (
            isinstance(node, ast.Call) and _is_assertion_call(node, pytest_mods, raises_warns_names)
        ):
            count += 1
        stack.extend(ast.iter_child_nodes(node))
    return count


def _collect_dead_branch_assertions(tree: ast.AST) -> list[tuple[str, str, int]]:
    """Collect ``(scope, canonical_assert, lineno)`` for assertions inside statically unreachable branches."""
    pytest_mods, raises_warns_names, _ = _collect_pytest_import_aliases(tree)
    found: list[tuple[str, str, int]] = []
    scope_stack: list[str] = []

    def _visit_node(node: ast.AST, *, in_dead: bool) -> None:
        if isinstance(node, ast.ClassDef):
            scope_stack.append(node.name)
            for stmt in node.body:
                _visit_node(stmt, in_dead=in_dead)
            scope_stack.pop()
            return
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            scope_stack.append(node.name)
            for stmt in node.body:
                _visit_node(stmt, in_dead=in_dead)
            scope_stack.pop()
            return
        if isinstance(node, ast.If):
            _visit_node(node.test, in_dead=in_dead)
            if _is_constant_falsy_expr(node.test):
                for stmt in node.body:
                    _visit_node(stmt, in_dead=True)
                for stmt in node.orelse:
                    _visit_node(stmt, in_dead=in_dead)
            elif _is_constant_truthy_expr(node.test):
                for stmt in node.body:
                    _visit_node(stmt, in_dead=in_dead)
                for stmt in node.orelse:
                    _visit_node(stmt, in_dead=True)
            else:
                for stmt in node.body:
                    _visit_node(stmt, in_dead=in_dead)
                for stmt in node.orelse:
                    _visit_node(stmt, in_dead=in_dead)
            return
        if isinstance(node, ast.While):
            _visit_node(node.test, in_dead=in_dead)
            body_dead = in_dead or _is_constant_falsy_expr(node.test)
            for stmt in node.body:
                _visit_node(stmt, in_dead=body_dead)
            for stmt in node.orelse:
                _visit_node(stmt, in_dead=in_dead)
            return
        if isinstance(node, ast.For):
            _visit_node(node.target, in_dead=in_dead)
            _visit_node(node.iter, in_dead=in_dead)
            body_dead = in_dead or _is_empty_constant_iterable(node.iter)
            for stmt in node.body:
                _visit_node(stmt, in_dead=body_dead)
            for stmt in node.orelse:
                _visit_node(stmt, in_dead=in_dead)
            return
        if in_dead:
            if isinstance(node, ast.Assert):
                scope = ".".join(scope_stack) if scope_stack else "<module>"
                found.append(
                    (
                        scope,
                        "assert:" + ast.dump(node.test, include_attributes=False),
                        getattr(node, "lineno", 0),
                    )
                )
            elif isinstance(node, ast.Call) and _is_assertion_call(node, pytest_mods, raises_warns_names):
                scope = ".".join(scope_stack) if scope_stack else "<module>"
                found.append(
                    (
                        scope,
                        "call:" + ast.dump(node, include_attributes=False),
                        getattr(node, "lineno", 0),
                    )
                )
        for child in ast.iter_child_nodes(node):
            _visit_node(child, in_dead=in_dead)

    _visit_node(tree, in_dead=False)
    return found


def _expr_has_nan_message(expr: ast.expr | None) -> bool:
    if expr is None:
        return False
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return _has_nan_token(expr.value)
    if isinstance(expr, ast.JoinedStr):
        return any(_expr_has_nan_message(v) for v in expr.values)
    return False


def _is_reflexive_equality_expr(expr: ast.expr) -> bool:
    """Return True when ``expr`` is a pure reflexive equality tautology (e.g. ``x == x``)."""
    if isinstance(expr, ast.BoolOp) and isinstance(expr.op, ast.Or):
        return any(_is_reflexive_equality_expr(v) for v in expr.values)
    if (
        isinstance(expr, ast.Compare)
        and len(expr.ops) == 1
        and len(expr.comparators) == 1
        and isinstance(expr.ops[0], ast.Eq)
        and _is_same_pure_expr(expr.left, expr.comparators[0])
    ):
        return not (isinstance(expr.left, ast.Constant) and isinstance(expr.comparators[0], ast.Constant))
    return False


def _collect_reflexive_tautology_assertions(
    tree: ast.AST,
    src: str | None = None,
) -> list[tuple[str, str, int]]:
    """Collect ``(scope, canonical_key, lineno)`` for reflexive equality/identity assertions.

    Flags ``assert x == x``, ``self.assertEqual(x, x)``, ``self.assertTrue(x == x)`` for identical
    pure expressions unless the enclosing function, docstring, assertion message, or nearby comment
    explicitly tests NaN semantics. Also flags ``self.assertIs(x, x)`` unconditionally.
    """
    source_lines = src.splitlines() if src else []
    nan_comment_lines = _collect_nan_comment_lines(src)
    found: list[tuple[str, str, int]] = []
    scope_stack: list[str] = []
    func_doc_stack: list[str | None] = []

    def _has_nan_context(node: ast.AST, msg_expr: ast.expr | None) -> bool:
        if any(_has_nan_token(name) for name in scope_stack):
            return True
        if any(doc is not None and _has_nan_token(doc) for doc in func_doc_stack):
            return True
        if _expr_has_nan_message(msg_expr):
            return True
        lineno = getattr(node, "lineno", 0)
        end_lineno = getattr(node, "end_lineno", lineno) or lineno
        if lineno > 0:
            for ln in range(lineno, end_lineno + 1):
                if ln in nan_comment_lines:
                    return True
            prev = lineno - 1
            while prev >= 1 and prev <= len(source_lines):
                stripped = source_lines[prev - 1].strip()
                if not stripped.startswith("#"):
                    break
                if prev in nan_comment_lines:
                    return True
                prev -= 1
        return False

    class _Visitor(ast.NodeVisitor):
        def visit_ClassDef(self, node: ast.ClassDef) -> None:
            scope_stack.append(node.name)
            self.generic_visit(node)
            scope_stack.pop()

        def _visit_func(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
            scope_stack.append(node.name)
            func_doc_stack.append(ast.get_docstring(node))
            self.generic_visit(node)
            func_doc_stack.pop()
            scope_stack.pop()

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            self._visit_func(node)

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
            self._visit_func(node)

        def visit_Assert(self, node: ast.Assert) -> None:
            if (
                not _is_constant_truthy_expr(node.test)
                and _is_reflexive_equality_expr(node.test)
                and not _has_nan_context(node, node.msg)
            ):
                scope = ".".join(scope_stack) if scope_stack else "<module>"
                found.append(
                    (
                        scope,
                        "assert:" + ast.dump(node.test, include_attributes=False),
                        getattr(node, "lineno", 0),
                    )
                )
            self.generic_visit(node)

        def visit_Call(self, node: ast.Call) -> None:
            if isinstance(node.func, ast.Attribute):
                attr = node.func.attr
                kw_map = {kw.arg: kw.value for kw in node.keywords if kw.arg is not None}
                if attr == "assertIs":
                    first = node.args[0] if len(node.args) >= 1 else kw_map.get("expr1")
                    second = node.args[1] if len(node.args) >= 2 else kw_map.get("expr2")
                    if first is not None and second is not None and _is_same_pure_expr(first, second):
                        scope = ".".join(scope_stack) if scope_stack else "<module>"
                        found.append(
                            (
                                scope,
                                "assertIs:" + ast.dump(first, include_attributes=False),
                                getattr(node, "lineno", 0),
                            )
                        )
                elif attr == "assertEqual":
                    first = node.args[0] if len(node.args) >= 1 else kw_map.get("first")
                    second = node.args[1] if len(node.args) >= 2 else kw_map.get("second")
                    msg_expr = node.args[2] if len(node.args) >= 3 else kw_map.get("msg")
                    if (
                        first is not None
                        and second is not None
                        and not (isinstance(first, ast.Constant) and isinstance(second, ast.Constant))
                        and _is_same_pure_expr(first, second)
                        and not _has_nan_context(node, msg_expr)
                    ):
                        scope = ".".join(scope_stack) if scope_stack else "<module>"
                        found.append(
                            (
                                scope,
                                "assertEqual:" + ast.dump(first, include_attributes=False),
                                getattr(node, "lineno", 0),
                            )
                        )
                elif attr == "assertTrue":
                    arg_expr = node.args[0] if node.args else kw_map.get("expr")
                    msg_expr = node.args[1] if len(node.args) >= 2 else kw_map.get("msg")
                    if (
                        arg_expr is not None
                        and not _is_constant_truthy_expr(arg_expr)
                        and _is_reflexive_equality_expr(arg_expr)
                        and not _has_nan_context(node, msg_expr)
                    ):
                        scope = ".".join(scope_stack) if scope_stack else "<module>"
                        found.append(
                            (
                                scope,
                                "assertTrue:" + ast.dump(arg_expr, include_attributes=False),
                                getattr(node, "lineno", 0),
                            )
                        )
            self.generic_visit(node)

    _Visitor().visit(tree)
    return found


def _collect_constant_truthy_assertions(tree: ast.AST) -> list[tuple[str, str, int]]:
    """Collect ``(scope, canonical_expr, lineno)`` for constant-truthy assertions in a test file."""
    found: list[tuple[str, str, int]] = []
    scope_stack: list[str] = []

    class _Visitor(ast.NodeVisitor):
        def visit_ClassDef(self, node: ast.ClassDef) -> None:
            scope_stack.append(node.name)
            self.generic_visit(node)
            scope_stack.pop()

        def _visit_func(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
            scope_stack.append(node.name)
            self.generic_visit(node)
            scope_stack.pop()

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            self._visit_func(node)

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
            self._visit_func(node)

        def visit_Assert(self, node: ast.Assert) -> None:
            if _is_constant_truthy_expr(node.test):
                scope = ".".join(scope_stack) if scope_stack else "<module>"
                found.append((scope, "assert:" + ast.dump(node.test, include_attributes=False), getattr(node, "lineno", 0)))
            self.generic_visit(node)

        def visit_Call(self, node: ast.Call) -> None:
            if isinstance(node.func, ast.Attribute) and node.func.attr in ("assertTrue", "assertFalse"):
                arg_expr: ast.expr | None = node.args[0] if node.args else None
                if arg_expr is None:
                    for kw in node.keywords:
                        if kw.arg == "expr":
                            arg_expr = kw.value
                            break
                if arg_expr is not None:
                    is_tautology = (
                        node.func.attr == "assertTrue" and _is_constant_truthy_expr(arg_expr)
                    ) or (
                        node.func.attr == "assertFalse" and _is_constant_falsy_expr(arg_expr)
                    )
                    if is_tautology:
                        scope = ".".join(scope_stack) if scope_stack else "<module>"
                        found.append(
                            (
                                scope,
                                f"{node.func.attr}:" + ast.dump(arg_expr, include_attributes=False),
                                getattr(node, "lineno", 0),
                            )
                        )
            self.generic_visit(node)

    _Visitor().visit(tree)
    return found


def _block_always_returns(stmts: Sequence[ast.stmt]) -> bool:
    """Return True when executing ``stmts`` unconditionally hits a ``return``."""
    for stmt in stmts:
        if isinstance(stmt, ast.Return):
            return True
        if isinstance(stmt, (ast.With, ast.AsyncWith)) and _block_always_returns(stmt.body):
            return True
        if isinstance(stmt, ast.If):
            if _is_constant_truthy_expr(stmt.test) and _block_always_returns(stmt.body):
                return True
            if _is_constant_falsy_expr(stmt.test) and _block_always_returns(stmt.orelse):
                return True
            if stmt.orelse and _block_always_returns(stmt.body) and _block_always_returns(stmt.orelse):
                return True
        if isinstance(stmt, ast.Try) and _block_always_returns(stmt.finalbody):
            return True
        try_star_cls = getattr(ast, "TryStar", None)
        if try_star_cls is not None and isinstance(stmt, try_star_cls):
            finalbody = getattr(stmt, "finalbody", ())
            if _block_always_returns(finalbody):
                return True
    return False


def _has_executable_tail(stmts: Sequence[ast.stmt]) -> bool:
    return any(not _is_docstring_stmt(stmt) for stmt in stmts)


def _find_unconditional_early_returns(stmts: Sequence[ast.stmt]) -> list[int]:
    """Return line numbers of unconditional ``return`` paths leaving subsequent statements unreachable."""
    lines: list[int] = []
    for idx, stmt in enumerate(stmts):
        tail_exists = _has_executable_tail(stmts[idx + 1 :])
        if isinstance(stmt, ast.Return):
            if tail_exists:
                lines.append(getattr(stmt, "lineno", 0))
            continue
        if isinstance(stmt, ast.If):
            if _is_constant_truthy_expr(stmt.test):
                lines.extend(_find_unconditional_early_returns(stmt.body))
                if tail_exists and _block_always_returns(stmt.body):
                    lines.append(getattr(stmt, "lineno", 0))
            elif _is_constant_falsy_expr(stmt.test):
                lines.extend(_find_unconditional_early_returns(stmt.orelse))
                if tail_exists and _block_always_returns(stmt.orelse):
                    lines.append(getattr(stmt, "lineno", 0))
            else:
                lines.extend(_find_unconditional_early_returns(stmt.body))
                lines.extend(_find_unconditional_early_returns(stmt.orelse))
                if (
                    tail_exists
                    and stmt.orelse
                    and _block_always_returns(stmt.body)
                    and _block_always_returns(stmt.orelse)
                ):
                    lines.append(getattr(stmt, "lineno", 0))
            continue
        if isinstance(stmt, (ast.With, ast.AsyncWith)):
            lines.extend(_find_unconditional_early_returns(stmt.body))
            if tail_exists and _block_always_returns(stmt.body):
                lines.append(getattr(stmt, "lineno", 0))
            continue
        if isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)):
            lines.extend(_find_unconditional_early_returns(stmt.body))
            lines.extend(_find_unconditional_early_returns(stmt.orelse))
            continue
        try_star_cls = getattr(ast, "TryStar", None)
        is_try_star = try_star_cls is not None and isinstance(stmt, try_star_cls)
        if isinstance(stmt, ast.Try) or is_try_star:
            body_stmts: Sequence[ast.stmt] = getattr(stmt, "body", ())
            handlers: Sequence[ast.ExceptHandler] = getattr(stmt, "handlers", ())
            orelse_stmts: Sequence[ast.stmt] = getattr(stmt, "orelse", ())
            final_stmts: Sequence[ast.stmt] = getattr(stmt, "finalbody", ())
            lines.extend(_find_unconditional_early_returns(body_stmts))
            for handler in handlers:
                lines.extend(_find_unconditional_early_returns(handler.body))
            lines.extend(_find_unconditional_early_returns(orelse_stmts))
            lines.extend(_find_unconditional_early_returns(final_stmts))
            if tail_exists and _block_always_returns(final_stmts):
                lines.append(getattr(stmt, "lineno", 0))
    return lines


def _collect_test_framework_aliases(
    tree: ast.AST,
) -> tuple[
    set[str],
    set[str],
    set[str],
    set[str],
    set[str],
    set[str],
    set[str],
    set[str],
    set[str],
    set[str],
    set[str],
    set[str],
    set[str],
]:
    """Collect module and imported symbol aliases for pytest, unittest, and contextlib."""
    pytest_mods: set[str] = {"pytest"}
    pytest_mark_names: set[str] = set()
    pytest_skip_names: set[str] = set()
    pytest_xfail_names: set[str] = set()
    pytest_fail_names: set[str] = set()
    unittest_mods: set[str] = {"unittest"}
    unittest_skip_names: set[str] = set()
    unittest_skip_if_names: set[str] = set()
    unittest_skip_unless_names: set[str] = set()
    unittest_expected_failure_names: set[str] = set()
    skip_test_exc_names: set[str] = {"SkipTest"}
    contextlib_mods: set[str] = {"contextlib"}
    imported_suppress_names: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "pytest":
                    pytest_mods.add(alias.asname or "pytest")
                elif alias.name == "unittest":
                    unittest_mods.add(alias.asname or "unittest")
                elif alias.name == "contextlib":
                    contextlib_mods.add(alias.asname or "contextlib")
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            if node.module == "pytest":
                for alias in node.names:
                    bound = alias.asname or alias.name
                    if alias.name == "mark":
                        pytest_mark_names.add(bound)
                    elif alias.name == "skip":
                        pytest_skip_names.add(bound)
                    elif alias.name == "xfail":
                        pytest_xfail_names.add(bound)
                    elif alias.name == "fail":
                        pytest_fail_names.add(bound)
            elif node.module == "unittest":
                for alias in node.names:
                    bound = alias.asname or alias.name
                    if alias.name == "skip":
                        unittest_skip_names.add(bound)
                    elif alias.name == "skipIf":
                        unittest_skip_if_names.add(bound)
                    elif alias.name == "skipUnless":
                        unittest_skip_unless_names.add(bound)
                    elif alias.name == "expectedFailure":
                        unittest_expected_failure_names.add(bound)
                    elif alias.name == "SkipTest":
                        skip_test_exc_names.add(bound)
            elif node.module == "contextlib":
                for alias in node.names:
                    if alias.name == "suppress":
                        imported_suppress_names.add(alias.asname or "suppress")

    return (
        pytest_mods,
        pytest_mark_names,
        pytest_skip_names,
        pytest_xfail_names,
        pytest_fail_names,
        unittest_mods,
        unittest_skip_names,
        unittest_skip_if_names,
        unittest_skip_unless_names,
        unittest_expected_failure_names,
        skip_test_exc_names,
        contextlib_mods,
        imported_suppress_names,
    )


def _extract_exception_type_names(
    exc_expr: ast.expr,
    aliases: Mapping[str, set[str]] | None = None,
    _seen: set[str] | None = None,
) -> set[str] | None:
    """Resolve static exception type names from ``exc_expr``, returning ``None`` for dynamic expressions."""
    if isinstance(exc_expr, ast.Name):
        if aliases is not None and exc_expr.id in aliases:
            seen = _seen if _seen is not None else set()
            if exc_expr.id not in seen:
                return set(aliases[exc_expr.id])
        return {exc_expr.id}
    if isinstance(exc_expr, ast.Attribute):
        return {exc_expr.attr}
    if isinstance(exc_expr, ast.Tuple):
        names: set[str] = set()
        for elt in exc_expr.elts:
            sub = _extract_exception_type_names(elt, aliases, _seen)
            if sub is None:
                return None
            names.update(sub)
        return names
    return None


def _collect_exception_aliases(tree: ast.AST) -> dict[str, set[str]]:
    """Collect simple variable assignments aliasing broad exception types or tuples."""
    raw_bindings: list[tuple[str, ast.expr]] = []
    for node in ast.walk(tree):
        targets: list[ast.AST] = []
        value: ast.expr | None = None
        if isinstance(node, ast.Assign):
            targets = list(node.targets)
            value = node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets = [node.target]
            value = node.value
        if value is None:
            continue
        for target in targets:
            if isinstance(target, ast.Name):
                raw_bindings.append((target.id, value))

    aliases: dict[str, set[str]] = {}
    for _ in range(4):
        changed = False
        for name, value in raw_bindings:
            resolved = _extract_exception_type_names(value, aliases)
            if resolved and (resolved & _BROAD_EXCEPTION_NAMES):
                merged = aliases.get(name, set()) | resolved
                if merged != aliases.get(name):
                    aliases[name] = merged
                    changed = True
        if not changed:
            break
    return aliases


def _extract_caught_exception_names(
    exc_type: ast.expr | None,
    aliases: Mapping[str, set[str]] | None = None,
) -> set[str] | None:
    if exc_type is None:
        return None
    resolved = _extract_exception_type_names(exc_type, aliases)
    return resolved if resolved is not None else set()


def _is_suppress_call(
    expr: ast.expr,
    contextlib_mods: set[str],
    imported_suppress_names: set[str],
    *,
    in_with_header: bool,
) -> bool:
    if not isinstance(expr, ast.Call):
        return False
    func = expr.func
    if (
        isinstance(func, ast.Attribute)
        and func.attr == "suppress"
        and isinstance(func.value, ast.Name)
        and func.value.id in contextlib_mods
    ):
        return True
    if isinstance(func, ast.Name):
        if func.id in imported_suppress_names:
            return True
        if in_with_header and func.id == "suppress":
            return True
    return False


def _classify_broad_suppress_call(
    call: ast.Call,
    aliases: Mapping[str, set[str]],
) -> str | None:
    """Return a violation label when ``suppress(...)`` suppresses broad/unknown exceptions, else ``None``."""
    if not call.args:
        return "contextlib.suppress()"
    if call.keywords:
        return "contextlib.suppress(<unknown>)"
    broad_matched: set[str] = set()
    has_unknown = False
    for arg in call.args:
        if isinstance(arg, ast.Starred):
            return "contextlib.suppress(*...)"
        names = _extract_exception_type_names(arg, aliases)
        if names is None or not names:
            has_unknown = True
            continue
        broad_matched.update(names & _BROAD_EXCEPTION_NAMES)
    if broad_matched:
        return f"contextlib.suppress({'/'.join(sorted(broad_matched))})"
    if has_unknown:
        return "contextlib.suppress(<unknown>)"
    return None


def _is_skip_exception_expr(
    expr: ast.expr | None,
    unittest_mods: set[str],
    skip_test_exc_names: set[str],
) -> bool:
    if expr is None:
        return False
    target = expr.func if isinstance(expr, ast.Call) else expr
    if isinstance(target, ast.Name):
        return target.id in skip_test_exc_names
    if isinstance(target, ast.Attribute):
        if (
            target.attr == "SkipTest"
            and isinstance(target.value, ast.Name)
            and target.value.id in unittest_mods
        ):
            return True
        if (
            target.attr == "Exception"
            and isinstance(target.value, ast.Attribute)
            and target.value.attr == "skip"
        ):
            return True
    return False


def _is_fail_call(
    expr: ast.expr,
    pytest_mods: set[str],
    pytest_fail_names: set[str],
) -> bool:
    if not isinstance(expr, ast.Call):
        return False
    func = expr.func
    if isinstance(func, ast.Attribute):
        return (
            func.attr == "fail"
            and isinstance(func.value, ast.Name)
            and (func.value.id in pytest_mods or func.value.id in ("self", "cls"))
        )
    if isinstance(func, ast.Name):
        return func.id in pytest_fail_names
    return False


def _analyze_except_outcome(
    stmts: Sequence[ast.stmt],
    *,
    pytest_mods: set[str],
    pytest_fail_names: set[str],
    unittest_mods: set[str],
    skip_test_exc_names: set[str],
    contextlib_mods: set[str],
    imported_suppress_names: set[str],
    in_loop: bool = False,
) -> tuple[bool, bool]:
    """Analyze ``stmts`` returning ``(always_raises_or_fails, may_exit_without_raising)``."""
    may_exit = False
    for stmt in stmts:
        if _is_docstring_stmt(stmt):
            continue
        if isinstance(stmt, ast.Return):
            return False, True
        if isinstance(stmt, (ast.Break, ast.Continue)):
            return False, not in_loop
        if isinstance(stmt, ast.Raise):
            if _is_skip_exception_expr(stmt.exc, unittest_mods, skip_test_exc_names):
                return False, True
            return not may_exit, may_exit
        if isinstance(stmt, ast.Expr) and _is_fail_call(stmt.value, pytest_mods, pytest_fail_names):
            return not may_exit, may_exit
        if isinstance(stmt, ast.If):
            if _is_constant_truthy_expr(stmt.test):
                b_raises, b_exit = _analyze_except_outcome(
                    stmt.body,
                    pytest_mods=pytest_mods,
                    pytest_fail_names=pytest_fail_names,
                    unittest_mods=unittest_mods,
                    skip_test_exc_names=skip_test_exc_names,
                    contextlib_mods=contextlib_mods,
                    imported_suppress_names=imported_suppress_names,
                    in_loop=in_loop,
                )
                if b_raises:
                    return not may_exit, may_exit
                may_exit = may_exit or b_exit
            elif _is_constant_falsy_expr(stmt.test):
                o_raises, o_exit = _analyze_except_outcome(
                    stmt.orelse,
                    pytest_mods=pytest_mods,
                    pytest_fail_names=pytest_fail_names,
                    unittest_mods=unittest_mods,
                    skip_test_exc_names=skip_test_exc_names,
                    contextlib_mods=contextlib_mods,
                    imported_suppress_names=imported_suppress_names,
                    in_loop=in_loop,
                )
                if o_raises:
                    return not may_exit, may_exit
                may_exit = may_exit or o_exit
            else:
                b_raises, b_exit = _analyze_except_outcome(
                    stmt.body,
                    pytest_mods=pytest_mods,
                    pytest_fail_names=pytest_fail_names,
                    unittest_mods=unittest_mods,
                    skip_test_exc_names=skip_test_exc_names,
                    contextlib_mods=contextlib_mods,
                    imported_suppress_names=imported_suppress_names,
                    in_loop=in_loop,
                )
                o_raises, o_exit = _analyze_except_outcome(
                    stmt.orelse,
                    pytest_mods=pytest_mods,
                    pytest_fail_names=pytest_fail_names,
                    unittest_mods=unittest_mods,
                    skip_test_exc_names=skip_test_exc_names,
                    contextlib_mods=contextlib_mods,
                    imported_suppress_names=imported_suppress_names,
                    in_loop=in_loop,
                )
                if stmt.orelse and b_raises and o_raises:
                    return not may_exit, may_exit
                may_exit = may_exit or b_exit or o_exit
            continue
        if isinstance(stmt, (ast.With, ast.AsyncWith)):
            uses_suppress = any(
                _is_suppress_call(
                    item.context_expr,
                    contextlib_mods,
                    imported_suppress_names,
                    in_with_header=True,
                )
                for item in stmt.items
            )
            w_raises, w_exit = _analyze_except_outcome(
                stmt.body,
                pytest_mods=pytest_mods,
                pytest_fail_names=pytest_fail_names,
                unittest_mods=unittest_mods,
                skip_test_exc_names=skip_test_exc_names,
                contextlib_mods=contextlib_mods,
                imported_suppress_names=imported_suppress_names,
                in_loop=in_loop,
            )
            if w_raises and not uses_suppress:
                return not may_exit, may_exit
            may_exit = may_exit or w_exit
            continue
        if isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)):
            _, l_exit = _analyze_except_outcome(
                stmt.body,
                pytest_mods=pytest_mods,
                pytest_fail_names=pytest_fail_names,
                unittest_mods=unittest_mods,
                skip_test_exc_names=skip_test_exc_names,
                contextlib_mods=contextlib_mods,
                imported_suppress_names=imported_suppress_names,
                in_loop=True,
            )
            _, oe_exit = _analyze_except_outcome(
                stmt.orelse,
                pytest_mods=pytest_mods,
                pytest_fail_names=pytest_fail_names,
                unittest_mods=unittest_mods,
                skip_test_exc_names=skip_test_exc_names,
                contextlib_mods=contextlib_mods,
                imported_suppress_names=imported_suppress_names,
                in_loop=in_loop,
            )
            may_exit = may_exit or l_exit or oe_exit
            continue
        try_star_cls = getattr(ast, "TryStar", None)
        is_try_star = try_star_cls is not None and isinstance(stmt, try_star_cls)
        if isinstance(stmt, ast.Try) or is_try_star:
            body_stmts: Sequence[ast.stmt] = getattr(stmt, "body", ())
            handlers: Sequence[ast.ExceptHandler] = getattr(stmt, "handlers", ())
            orelse_stmts: Sequence[ast.stmt] = getattr(stmt, "orelse", ())
            final_stmts: Sequence[ast.stmt] = getattr(stmt, "finalbody", ())
            fin_raises, fin_exit = _analyze_except_outcome(
                final_stmts,
                pytest_mods=pytest_mods,
                pytest_fail_names=pytest_fail_names,
                unittest_mods=unittest_mods,
                skip_test_exc_names=skip_test_exc_names,
                contextlib_mods=contextlib_mods,
                imported_suppress_names=imported_suppress_names,
                in_loop=in_loop,
            )
            if fin_raises:
                return not may_exit, may_exit
            body_raises, body_exit = _analyze_except_outcome(
                body_stmts,
                pytest_mods=pytest_mods,
                pytest_fail_names=pytest_fail_names,
                unittest_mods=unittest_mods,
                skip_test_exc_names=skip_test_exc_names,
                contextlib_mods=contextlib_mods,
                imported_suppress_names=imported_suppress_names,
                in_loop=in_loop,
            )
            orelse_raises, orelse_exit = _analyze_except_outcome(
                orelse_stmts,
                pytest_mods=pytest_mods,
                pytest_fail_names=pytest_fail_names,
                unittest_mods=unittest_mods,
                skip_test_exc_names=skip_test_exc_names,
                contextlib_mods=contextlib_mods,
                imported_suppress_names=imported_suppress_names,
                in_loop=in_loop,
            )
            handler_outcomes = [
                _analyze_except_outcome(
                    h.body,
                    pytest_mods=pytest_mods,
                    pytest_fail_names=pytest_fail_names,
                    unittest_mods=unittest_mods,
                    skip_test_exc_names=skip_test_exc_names,
                    contextlib_mods=contextlib_mods,
                    imported_suppress_names=imported_suppress_names,
                    in_loop=in_loop,
                )
                for h in handlers
            ]
            if (
                not fin_exit
                and (body_raises or orelse_raises)
                and all(hr for hr, _ in handler_outcomes)
            ):
                return not may_exit, may_exit
            may_exit = (
                may_exit
                or fin_exit
                or body_exit
                or orelse_exit
                or any(he for _, he in handler_outcomes)
            )
    return False, may_exit


def _collect_swallowed_exceptions(tree: ast.AST) -> list[tuple[str, str, int]]:
    """Collect ``(scope, label, lineno)`` for non-reraising broad handlers and ``contextlib.suppress``."""
    (
        pytest_mods,
        _,
        _,
        _,
        pytest_fail_names,
        unittest_mods,
        _,
        _,
        _,
        _,
        skip_test_exc_names,
        contextlib_mods,
        imported_suppress_names,
    ) = _collect_test_framework_aliases(tree)
    exc_aliases = _collect_exception_aliases(tree)
    found: list[tuple[str, str, int]] = []
    scope_stack: list[str] = []
    seen_suppress_calls: set[int] = set()

    class _Visitor(ast.NodeVisitor):
        def visit_ClassDef(self, node: ast.ClassDef) -> None:
            scope_stack.append(node.name)
            self.generic_visit(node)
            scope_stack.pop()

        def _visit_func(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
            scope_stack.append(node.name)
            self.generic_visit(node)
            scope_stack.pop()

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            self._visit_func(node)

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
            self._visit_func(node)

        def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
            scope = ".".join(scope_stack) if scope_stack else "<module>"
            lineno = getattr(node, "lineno", 0)
            names = _extract_caught_exception_names(node.type, exc_aliases)
            always_raises, _ = _analyze_except_outcome(
                node.body,
                pytest_mods=pytest_mods,
                pytest_fail_names=pytest_fail_names,
                unittest_mods=unittest_mods,
                skip_test_exc_names=skip_test_exc_names,
                contextlib_mods=contextlib_mods,
                imported_suppress_names=imported_suppress_names,
            )
            if names is None:
                if not always_raises:
                    found.append((scope, "bare except:", lineno))
            else:
                matched = sorted(names & _BROAD_EXCEPTION_NAMES)
                if matched and not always_raises:
                    found.append((scope, f"except {'/'.join(matched)}:", lineno))
            self.generic_visit(node)

        def _check_with(self, node: ast.With | ast.AsyncWith) -> None:
            scope = ".".join(scope_stack) if scope_stack else "<module>"
            for item in node.items:
                ctx = item.context_expr
                if _is_suppress_call(
                    ctx,
                    contextlib_mods,
                    imported_suppress_names,
                    in_with_header=True,
                ):
                    assert isinstance(ctx, ast.Call)
                    seen_suppress_calls.add(id(ctx))
                    label = _classify_broad_suppress_call(ctx, exc_aliases)
                    if label is not None:
                        found.append((scope, label, getattr(ctx, "lineno", getattr(node, "lineno", 0))))
            self.generic_visit(node)

        def visit_With(self, node: ast.With) -> None:
            self._check_with(node)

        def visit_AsyncWith(self, node: ast.AsyncWith) -> None:
            self._check_with(node)

        def visit_Call(self, node: ast.Call) -> None:
            if id(node) not in seen_suppress_calls and _is_suppress_call(
                node,
                contextlib_mods,
                imported_suppress_names,
                in_with_header=False,
            ):
                label = _classify_broad_suppress_call(node, exc_aliases)
                if label is not None:
                    scope = ".".join(scope_stack) if scope_stack else "<module>"
                    found.append((scope, label, getattr(node, "lineno", 0)))
            self.generic_visit(node)

    _Visitor().visit(tree)
    return found


def _is_pytest_skipif_truthy_condition(cond: ast.expr) -> bool:
    """Return True when a ``pytest.mark.skipif`` condition is statically truthy (supporting string exprs)."""
    if isinstance(cond, ast.Constant) and isinstance(cond.value, str):
        try:
            parsed = ast.parse(cond.value, mode="eval").body
        except (SyntaxError, ValueError):
            return False
        return _is_constant_truthy_expr(parsed)
    return _is_constant_truthy_expr(cond)


def _classify_skip_or_xfail_mark(
    expr: ast.expr,
    *,
    pytest_mods: set[str],
    pytest_mark_names: set[str],
    unittest_mods: set[str],
    unittest_skip_names: set[str],
    unittest_skip_if_names: set[str],
    unittest_skip_unless_names: set[str],
    unittest_expected_failure_names: set[str],
) -> str | None:
    """Return a canonical skip/xfail label if ``expr`` disables or xfails tests, else ``None``."""
    call = expr if isinstance(expr, ast.Call) else None
    target = call.func if call is not None else expr

    def _is_pytest_mark(attr_name: str) -> bool:
        if not isinstance(target, ast.Attribute) or target.attr != attr_name:
            return False
        owner = target.value
        if (
            isinstance(owner, ast.Attribute)
            and owner.attr == "mark"
            and isinstance(owner.value, ast.Name)
            and owner.value.id in pytest_mods
        ):
            return True
        return isinstance(owner, ast.Name) and owner.id in pytest_mark_names

    if _is_pytest_mark("skip"):
        return "@pytest.mark.skip"

    if _is_pytest_mark("xfail"):
        if call is not None:
            cond: ast.expr | None = call.args[0] if call.args else None
            if cond is None:
                for kw in call.keywords:
                    if kw.arg == "condition":
                        cond = kw.value
                        break
            if cond is not None and _is_constant_falsy_expr(cond):
                return None
        return "@pytest.mark.xfail"

    if _is_pytest_mark("skipif") and call is not None:
        cond = call.args[0] if call.args else None
        if cond is None:
            for kw in call.keywords:
                if kw.arg == "condition":
                    cond = kw.value
                    break
        if cond is not None and _is_pytest_skipif_truthy_condition(cond):
            return "@pytest.mark.skipif(True)"
        return None

    is_ut_attr = (
        isinstance(target, ast.Attribute)
        and isinstance(target.value, ast.Name)
        and target.value.id in unittest_mods
    )
    if (is_ut_attr and isinstance(target, ast.Attribute) and target.attr == "skip") or (
        isinstance(target, ast.Name) and target.id in unittest_skip_names
    ):
        return "@unittest.skip"

    if (is_ut_attr and isinstance(target, ast.Attribute) and target.attr == "expectedFailure") or (
        isinstance(target, ast.Name) and target.id in unittest_expected_failure_names
    ):
        return "@unittest.expectedFailure"

    if (
        (is_ut_attr and isinstance(target, ast.Attribute) and target.attr == "skipIf")
        or (isinstance(target, ast.Name) and target.id in unittest_skip_if_names)
    ) and call is not None:
        cond = call.args[0] if call.args else None
        if cond is None:
            for kw in call.keywords:
                if kw.arg == "condition":
                    cond = kw.value
                    break
        if cond is not None and _is_constant_truthy_expr(cond):
            return "@unittest.skipIf(True)"
        return None

    if (
        (is_ut_attr and isinstance(target, ast.Attribute) and target.attr == "skipUnless")
        or (isinstance(target, ast.Name) and target.id in unittest_skip_unless_names)
    ) and call is not None:
        cond = call.args[0] if call.args else None
        if cond is None:
            for kw in call.keywords:
                if kw.arg == "condition":
                    cond = kw.value
                    break
        if cond is not None and _is_constant_falsy_expr(cond):
            return "@unittest.skipUnless(False)"
        return None

    return None


def _is_runtime_skip_call(
    expr: ast.expr | None,
    *,
    pytest_mods: set[str],
    pytest_skip_names: set[str],
) -> bool:
    """Return True when ``expr`` is a runtime ``pytest.skip`` or ``self.skipTest`` call."""
    if not isinstance(expr, ast.Call):
        return False
    func = expr.func
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        if func.value.id in pytest_mods and func.attr == "skip":
            return True
        if func.value.id in ("self", "cls") and func.attr == "skipTest":
            return True
    elif isinstance(func, ast.Name):
        return func.id in pytest_skip_names
    return False


def _is_import_guard_handler(handler: ast.ExceptHandler) -> bool:
    """Return True when ``handler`` exclusively catches ``ImportError`` / ``ModuleNotFoundError``."""
    names = _extract_caught_exception_names(handler.type)
    return names is not None and bool(names) and names.issubset(_IMPORT_GUARD_EXCEPTION_NAMES)


def _handler_may_catch_skip(handler: ast.ExceptHandler, skip_test_exc_names: set[str]) -> bool:
    """Return True when ``handler`` could intercept a raised ``SkipTest`` / ``Skipped`` exception."""
    names = _extract_caught_exception_names(handler.type)
    if names is None or not names:
        return True
    return bool(names & (_BROAD_EXCEPTION_NAMES | skip_test_exc_names | {"Skipped"}))


def _stmt_always_skips(
    stmt: ast.stmt,
    *,
    pytest_mods: set[str],
    pytest_skip_names: set[str],
    unittest_mods: set[str],
    skip_test_exc_names: set[str],
) -> bool:
    """Return True when executing ``stmt`` unconditionally exits via a runtime skip."""
    if isinstance(stmt, ast.Raise):
        return _is_skip_exception_expr(stmt.exc, unittest_mods, skip_test_exc_names)
    if isinstance(stmt, (ast.Expr, ast.Return, ast.Assign, ast.AnnAssign)):
        return _is_runtime_skip_call(
            stmt.value,
            pytest_mods=pytest_mods,
            pytest_skip_names=pytest_skip_names,
        )
    if isinstance(stmt, (ast.With, ast.AsyncWith)):
        return _block_always_skips(
            stmt.body,
            pytest_mods=pytest_mods,
            pytest_skip_names=pytest_skip_names,
            unittest_mods=unittest_mods,
            skip_test_exc_names=skip_test_exc_names,
        )
    if isinstance(stmt, ast.If):
        if _is_constant_truthy_expr(stmt.test):
            return _block_always_skips(
                stmt.body,
                pytest_mods=pytest_mods,
                pytest_skip_names=pytest_skip_names,
                unittest_mods=unittest_mods,
                skip_test_exc_names=skip_test_exc_names,
            )
        if _is_constant_falsy_expr(stmt.test):
            return _block_always_skips(
                stmt.orelse,
                pytest_mods=pytest_mods,
                pytest_skip_names=pytest_skip_names,
                unittest_mods=unittest_mods,
                skip_test_exc_names=skip_test_exc_names,
            )
        return (
            bool(stmt.orelse)
            and _block_always_skips(
                stmt.body,
                pytest_mods=pytest_mods,
                pytest_skip_names=pytest_skip_names,
                unittest_mods=unittest_mods,
                skip_test_exc_names=skip_test_exc_names,
            )
            and _block_always_skips(
                stmt.orelse,
                pytest_mods=pytest_mods,
                pytest_skip_names=pytest_skip_names,
                unittest_mods=unittest_mods,
                skip_test_exc_names=skip_test_exc_names,
            )
        )
    try_star_cls = getattr(ast, "TryStar", None)
    is_try_star = try_star_cls is not None and isinstance(stmt, try_star_cls)
    if isinstance(stmt, ast.Try) or is_try_star:
        body_stmts: Sequence[ast.stmt] = getattr(stmt, "body", ())
        handlers: Sequence[ast.ExceptHandler] = getattr(stmt, "handlers", ())
        orelse_stmts: Sequence[ast.stmt] = getattr(stmt, "orelse", ())
        final_stmts: Sequence[ast.stmt] = getattr(stmt, "finalbody", ())
        if _block_always_skips(
            final_stmts,
            pytest_mods=pytest_mods,
            pytest_skip_names=pytest_skip_names,
            unittest_mods=unittest_mods,
            skip_test_exc_names=skip_test_exc_names,
        ):
            return True
        body_skips = _block_always_skips(
            body_stmts,
            pytest_mods=pytest_mods,
            pytest_skip_names=pytest_skip_names,
            unittest_mods=unittest_mods,
            skip_test_exc_names=skip_test_exc_names,
        )
        if body_skips and all(
            _block_always_skips(
                h.body,
                pytest_mods=pytest_mods,
                pytest_skip_names=pytest_skip_names,
                unittest_mods=unittest_mods,
                skip_test_exc_names=skip_test_exc_names,
            )
            for h in handlers
            if _handler_may_catch_skip(h, skip_test_exc_names)
        ):
            return True
        orelse_skips = _block_always_skips(
            orelse_stmts,
            pytest_mods=pytest_mods,
            pytest_skip_names=pytest_skip_names,
            unittest_mods=unittest_mods,
            skip_test_exc_names=skip_test_exc_names,
        )
        if orelse_skips and all(
            _block_always_skips(
                h.body,
                pytest_mods=pytest_mods,
                pytest_skip_names=pytest_skip_names,
                unittest_mods=unittest_mods,
                skip_test_exc_names=skip_test_exc_names,
            )
            for h in handlers
        ):
            return True
    return False


def _block_always_skips(
    stmts: Sequence[ast.stmt],
    *,
    pytest_mods: set[str],
    pytest_skip_names: set[str],
    unittest_mods: set[str],
    skip_test_exc_names: set[str],
) -> bool:
    """Return True when executing ``stmts`` unconditionally exits via a runtime skip."""
    for stmt in stmts:
        if _is_docstring_stmt(stmt):
            continue
        if _stmt_always_skips(
            stmt,
            pytest_mods=pytest_mods,
            pytest_skip_names=pytest_skip_names,
            unittest_mods=unittest_mods,
            skip_test_exc_names=skip_test_exc_names,
        ):
            return True
        if isinstance(stmt, (ast.Return, ast.Raise, ast.Break, ast.Continue)):
            return False
    return False


def _is_constant_tautology_assert_call(call: ast.Call) -> bool:
    """Return True when ``call`` is ``assertTrue(<const truthy>)`` or ``assertFalse(<const falsy>)``."""
    if not (isinstance(call.func, ast.Attribute) and call.func.attr in ("assertTrue", "assertFalse")):
        return False
    arg_expr: ast.expr | None = call.args[0] if call.args else None
    if arg_expr is None:
        for kw in call.keywords:
            if kw.arg == "expr":
                arg_expr = kw.value
                break
    if arg_expr is None:
        return False
    if call.func.attr == "assertTrue":
        return _is_constant_truthy_expr(arg_expr)
    return _is_constant_falsy_expr(arg_expr)


def _count_live_non_skip_assertions(
    func_node: ast.FunctionDef | ast.AsyncFunctionDef,
    *,
    pytest_mods: set[str],
    raises_warns_names: set[str],
    pytest_skip_names: set[str],
    pytest_fail_names: set[str],
    unittest_mods: set[str],
    skip_test_exc_names: set[str],
) -> int:
    """Count genuine live assertions on reachable non-skip execution paths of ``func_node``."""
    nested_helpers: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    referenced_names: set[str] = set()
    try_star_cls = getattr(ast, "TryStar", None)

    def _scan_expr(expr: ast.AST) -> int:
        cnt = 0
        stack: list[ast.AST] = [expr]
        while stack:
            cur = stack.pop()
            if isinstance(cur, (ast.stmt, ast.ExceptHandler, ast.Lambda)):
                continue
            if isinstance(cur, ast.Name) and isinstance(cur.ctx, ast.Load):
                referenced_names.add(cur.id)
            elif isinstance(cur, ast.Call) and (
                (
                    _is_assertion_call(cur, pytest_mods, raises_warns_names)
                    and not _is_constant_tautology_assert_call(cur)
                )
                or _is_fail_call(cur, pytest_mods, pytest_fail_names)
            ):
                cnt += 1
            stack.extend(ast.iter_child_nodes(cur))
        return cnt

    def _scan_stmt_exprs(stmt: ast.stmt) -> int:
        return sum(_scan_expr(child) for child in ast.iter_child_nodes(stmt))

    def _always_skips_block(stmts: Sequence[ast.stmt]) -> bool:
        return _block_always_skips(
            stmts,
            pytest_mods=pytest_mods,
            pytest_skip_names=pytest_skip_names,
            unittest_mods=unittest_mods,
            skip_test_exc_names=skip_test_exc_names,
        )

    def _walk_stmts(stmts: Sequence[ast.stmt]) -> int:
        count = 0
        for stmt in stmts:
            if _is_docstring_stmt(stmt):
                continue
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if not stmt.name.startswith("test_"):
                    nested_helpers[stmt.name] = stmt
                continue
            if isinstance(stmt, ast.ClassDef):
                continue
            if _stmt_always_skips(
                stmt,
                pytest_mods=pytest_mods,
                pytest_skip_names=pytest_skip_names,
                unittest_mods=unittest_mods,
                skip_test_exc_names=skip_test_exc_names,
            ):
                break
            if isinstance(stmt, ast.Assert):
                if not _is_constant_truthy_expr(stmt.test):
                    count += 1
                count += _scan_expr(stmt.test)
                if stmt.msg is not None:
                    count += _scan_expr(stmt.msg)
                continue
            if isinstance(stmt, ast.Return):
                if stmt.value is not None:
                    count += _scan_expr(stmt.value)
                break
            if isinstance(stmt, ast.Raise):
                if stmt.exc is not None:
                    count += _scan_expr(stmt.exc)
                if stmt.cause is not None:
                    count += _scan_expr(stmt.cause)
                break
            if isinstance(stmt, (ast.Break, ast.Continue)):
                break
            if isinstance(stmt, ast.If):
                count += _scan_expr(stmt.test)
                if _is_constant_falsy_expr(stmt.test):
                    orelse_skips = _always_skips_block(stmt.orelse)
                    if not orelse_skips:
                        count += _walk_stmts(stmt.orelse)
                    if orelse_skips or _block_always_returns(stmt.orelse):
                        break
                elif _is_constant_truthy_expr(stmt.test):
                    body_skips = _always_skips_block(stmt.body)
                    if not body_skips:
                        count += _walk_stmts(stmt.body)
                    if body_skips or _block_always_returns(stmt.body):
                        break
                else:
                    body_skips = _always_skips_block(stmt.body)
                    orelse_skips = _always_skips_block(stmt.orelse)
                    if not body_skips:
                        count += _walk_stmts(stmt.body)
                    if not orelse_skips:
                        count += _walk_stmts(stmt.orelse)
                    if (
                        stmt.orelse
                        and (body_skips or _block_always_returns(stmt.body))
                        and (orelse_skips or _block_always_returns(stmt.orelse))
                    ):
                        break
                continue
            if isinstance(stmt, ast.While):
                count += _scan_expr(stmt.test)
                if not _is_constant_falsy_expr(stmt.test) and not _always_skips_block(stmt.body):
                    count += _walk_stmts(stmt.body)
                if not _always_skips_block(stmt.orelse):
                    count += _walk_stmts(stmt.orelse)
                continue
            if isinstance(stmt, (ast.For, ast.AsyncFor)):
                count += _scan_expr(stmt.iter)
                if not _is_empty_constant_iterable(stmt.iter) and not _always_skips_block(stmt.body):
                    count += _walk_stmts(stmt.body)
                if not _always_skips_block(stmt.orelse):
                    count += _walk_stmts(stmt.orelse)
                continue
            if isinstance(stmt, (ast.With, ast.AsyncWith)):
                for item in stmt.items:
                    count += _scan_expr(item.context_expr)
                if not _always_skips_block(stmt.body):
                    count += _walk_stmts(stmt.body)
                if _block_always_returns(stmt.body):
                    break
                continue
            is_try_star = try_star_cls is not None and isinstance(stmt, try_star_cls)
            if isinstance(stmt, ast.Try) or is_try_star:
                body_stmts: Sequence[ast.stmt] = getattr(stmt, "body", ())
                handlers: Sequence[ast.ExceptHandler] = getattr(stmt, "handlers", ())
                orelse_stmts: Sequence[ast.stmt] = getattr(stmt, "orelse", ())
                final_stmts: Sequence[ast.stmt] = getattr(stmt, "finalbody", ())
                if not _always_skips_block(body_stmts):
                    count += _walk_stmts(body_stmts)
                for handler in handlers:
                    if not _always_skips_block(handler.body):
                        count += _walk_stmts(handler.body)
                if not _always_skips_block(orelse_stmts):
                    count += _walk_stmts(orelse_stmts)
                final_skips = _always_skips_block(final_stmts)
                if not final_skips:
                    count += _walk_stmts(final_stmts)
                if final_skips or _block_always_returns(final_stmts):
                    break
                continue
            count += _scan_stmt_exprs(stmt)
        return count

    total = _walk_stmts(func_node.body)
    visited_helpers: set[str] = set()
    while True:
        pending = [name for name in referenced_names if name in nested_helpers and name not in visited_helpers]
        if not pending:
            break
        for name in pending:
            visited_helpers.add(name)
            total += _walk_stmts(nested_helpers[name].body)
    return total


def _collect_test_skips_and_xfails(
    tree: ast.AST,
    *,
    dropped_assertion_scopes: frozenset[str] = frozenset(),
    is_conftest: bool = False,
) -> list[tuple[str, str, int]]:
    """Collect ``(scope, label, lineno)`` for disabling skip/xfail decorators, marks, calls, and raises.

    Distinguishes unconditional skips/xfails (and assertion-less or assertion-dropping conditional
    skips) from runtime capability guards (``if <non-const>:`` or ``except ImportError:`` /
    ``except ModuleNotFoundError:``) backed by live assertions on the non-skip execution path.
    """
    (
        pytest_mods,
        pytest_mark_names,
        pytest_skip_names,
        pytest_xfail_names,
        pytest_fail_names,
        unittest_mods,
        unittest_skip_names,
        unittest_skip_if_names,
        unittest_skip_unless_names,
        unittest_expected_failure_names,
        skip_test_exc_names,
        _,
        _,
    ) = _collect_test_framework_aliases(tree)
    _, raises_warns_names, _ = _collect_pytest_import_aliases(tree)
    test_funcs_map, _ = _collect_test_and_non_test_functions(tree)
    live_assert_cache: dict[int, int] = {}
    try_star_cls = getattr(ast, "TryStar", None)

    def _func_live_asserts(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
        key = id(fn)
        cached = live_assert_cache.get(key)
        if cached is not None:
            return cached
        val = _count_live_non_skip_assertions(
            fn,
            pytest_mods=pytest_mods,
            raises_warns_names=raises_warns_names,
            pytest_skip_names=pytest_skip_names,
            pytest_fail_names=pytest_fail_names,
            unittest_mods=unittest_mods,
            skip_test_exc_names=skip_test_exc_names,
        )
        live_assert_cache[key] = val
        return val

    found: list[tuple[str, str, int]] = []
    scope_stack: list[str] = []
    class_stack: list[str] = []
    func_stack: list[tuple[str, ast.FunctionDef | ast.AsyncFunctionDef, bool]] = []

    def _enclosing_scope_allows_guarded_skip() -> bool:
        for test_scope, test_fn, is_test_fn in reversed(func_stack):
            if is_test_fn:
                if test_scope in dropped_assertion_scopes:
                    return False
                return _func_live_asserts(test_fn) > 0
        if func_stack and _func_live_asserts(func_stack[-1][1]) > 0:
            return True
        if class_stack:
            cls_prefix = class_stack[-1] + "."
            class_tests = [
                (qual, fn) for qual, fn in test_funcs_map.items() if qual.startswith(cls_prefix)
            ]
            if class_tests:
                if any(qual in dropped_assertion_scopes for qual, _ in class_tests):
                    return False
                return any(_func_live_asserts(fn) > 0 for _, fn in class_tests)
        if is_conftest:
            return True
        if dropped_assertion_scopes:
            return False
        return any(_func_live_asserts(fn) > 0 for fn in test_funcs_map.values())

    def _check_mark_expr(expr: ast.expr, scope: str, fallback_ln: int) -> None:
        if isinstance(expr, (ast.List, ast.Tuple)):
            for elt in expr.elts:
                _check_mark_expr(elt, scope, fallback_ln)
            return
        label = _classify_skip_or_xfail_mark(
            expr,
            pytest_mods=pytest_mods,
            pytest_mark_names=pytest_mark_names,
            unittest_mods=unittest_mods,
            unittest_skip_names=unittest_skip_names,
            unittest_skip_if_names=unittest_skip_if_names,
            unittest_skip_unless_names=unittest_skip_unless_names,
            unittest_expected_failure_names=unittest_expected_failure_names,
        )
        if label is not None:
            found.append((scope, label, getattr(expr, "lineno", fallback_ln)))

    def _visit_stmts(stmts: Sequence[ast.stmt], *, guarded: bool) -> None:
        for stmt in stmts:
            _visit_node(stmt, guarded=guarded)

    def _visit_node(node: ast.AST, *, guarded: bool) -> None:
        if isinstance(node, ast.ClassDef):
            scope_stack.append(node.name)
            scope = ".".join(scope_stack)
            class_stack.append(scope)
            for dec in node.decorator_list:
                _check_mark_expr(dec, scope, getattr(node, "lineno", 0))
                _visit_node(dec, guarded=guarded)
            for base in node.bases:
                _visit_node(base, guarded=guarded)
            for kw in node.keywords:
                _visit_node(kw, guarded=guarded)
            _visit_stmts(node.body, guarded=False)
            class_stack.pop()
            scope_stack.pop()
            return

        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            scope_stack.append(node.name)
            scope = ".".join(scope_stack)
            for dec in node.decorator_list:
                _check_mark_expr(dec, scope, getattr(node, "lineno", 0))
                _visit_node(dec, guarded=guarded)
            _visit_node(node.args, guarded=guarded)
            if node.returns is not None:
                _visit_node(node.returns, guarded=guarded)
            func_stack.append((scope, node, node.name.startswith("test_")))
            _visit_stmts(node.body, guarded=False)
            func_stack.pop()
            scope_stack.pop()
            return

        if isinstance(node, ast.Lambda):
            _visit_node(node.args, guarded=guarded)
            _visit_node(node.body, guarded=False)
            return

        if isinstance(node, ast.If):
            _visit_node(node.test, guarded=guarded)
            if _is_constant_truthy_expr(node.test) or _is_constant_falsy_expr(node.test):
                _visit_stmts(node.body, guarded=guarded)
                _visit_stmts(node.orelse, guarded=guarded)
            else:
                both_skip = (
                    bool(node.orelse)
                    and _block_always_skips(
                        node.body,
                        pytest_mods=pytest_mods,
                        pytest_skip_names=pytest_skip_names,
                        unittest_mods=unittest_mods,
                        skip_test_exc_names=skip_test_exc_names,
                    )
                    and _block_always_skips(
                        node.orelse,
                        pytest_mods=pytest_mods,
                        pytest_skip_names=pytest_skip_names,
                        unittest_mods=unittest_mods,
                        skip_test_exc_names=skip_test_exc_names,
                    )
                )
                branch_guarded = guarded if both_skip else True
                _visit_stmts(node.body, guarded=branch_guarded)
                _visit_stmts(node.orelse, guarded=branch_guarded)
            return

        is_try_star = try_star_cls is not None and isinstance(node, try_star_cls)
        if isinstance(node, ast.Try) or is_try_star:
            body_stmts: Sequence[ast.stmt] = getattr(node, "body", ())
            handlers: Sequence[ast.ExceptHandler] = getattr(node, "handlers", ())
            orelse_stmts: Sequence[ast.stmt] = getattr(node, "orelse", ())
            final_stmts: Sequence[ast.stmt] = getattr(node, "finalbody", ())
            _visit_stmts(body_stmts, guarded=guarded)
            for handler in handlers:
                if handler.type is not None:
                    _visit_node(handler.type, guarded=guarded)
                handler_guarded = True if _is_import_guard_handler(handler) else guarded
                _visit_stmts(handler.body, guarded=handler_guarded)
            _visit_stmts(orelse_stmts, guarded=guarded)
            _visit_stmts(final_stmts, guarded=guarded)
            return

        if isinstance(node, ast.Assign):
            if any(isinstance(t, ast.Name) and t.id == "pytestmark" for t in node.targets):
                scope = ".".join(scope_stack) if scope_stack else "<module>"
                _check_mark_expr(node.value, scope, getattr(node, "lineno", 0))
            for child in ast.iter_child_nodes(node):
                _visit_node(child, guarded=guarded)
            return

        if isinstance(node, ast.AnnAssign):
            if (
                node.value is not None
                and isinstance(node.target, ast.Name)
                and node.target.id == "pytestmark"
            ):
                scope = ".".join(scope_stack) if scope_stack else "<module>"
                _check_mark_expr(node.value, scope, getattr(node, "lineno", 0))
            for child in ast.iter_child_nodes(node):
                _visit_node(child, guarded=guarded)
            return

        if isinstance(node, ast.Call):
            scope = ".".join(scope_stack) if scope_stack else "<module>"
            lineno = getattr(node, "lineno", 0)
            func = node.func
            runtime_skip_label: str | None = None
            if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
                if func.value.id in pytest_mods and func.attr == "skip":
                    runtime_skip_label = "pytest.skip()"
                elif func.value.id in pytest_mods and func.attr == "xfail":
                    found.append((scope, "pytest.xfail()", lineno))
                elif func.value.id in ("self", "cls") and func.attr == "skipTest":
                    runtime_skip_label = "self.skipTest()"
                elif func.value.id in pytest_mods and func.attr == "param":
                    for kw in node.keywords:
                        if kw.arg == "marks":
                            _check_mark_expr(kw.value, scope, lineno)
            elif isinstance(func, ast.Name):
                if func.id in pytest_skip_names:
                    runtime_skip_label = "pytest.skip()"
                elif func.id in pytest_xfail_names:
                    found.append((scope, "pytest.xfail()", lineno))
            if runtime_skip_label is not None and not (
                guarded and _enclosing_scope_allows_guarded_skip()
            ):
                found.append((scope, runtime_skip_label, lineno))
            for child in ast.iter_child_nodes(node):
                _visit_node(child, guarded=guarded)
            return

        if isinstance(node, ast.Raise):
            if _is_skip_exception_expr(node.exc, unittest_mods, skip_test_exc_names) and not (
                guarded and _enclosing_scope_allows_guarded_skip()
            ):
                scope = ".".join(scope_stack) if scope_stack else "<module>"
                found.append((scope, "raise SkipTest", getattr(node, "lineno", 0)))
            for child in ast.iter_child_nodes(node):
                _visit_node(child, guarded=guarded)
            return

        for child in ast.iter_child_nodes(node):
            _visit_node(child, guarded=guarded)

    _visit_node(tree, guarded=False)
    return found


def _stripped_func_body_digest(func_node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    effective = [stmt for stmt in func_node.body if not _is_docstring_stmt(stmt)]
    return "\n".join(ast.dump(stmt, include_attributes=False) for stmt in effective)


def _is_unconditional_return_true_body(body: Sequence[ast.stmt]) -> bool:
    """Return True when ``body`` (ignoring docstrings) is a single ``return True``."""
    effective = [stmt for stmt in body if not _is_docstring_stmt(stmt)]
    if len(effective) != 1:
        return False
    stmt = effective[0]
    return (
        isinstance(stmt, ast.Return)
        and isinstance(stmt.value, ast.Constant)
        and stmt.value.value is True
    )


def _collect_exit_import_aliases(tree: ast.AST) -> tuple[set[str], set[str], set[str], set[str]]:
    sys_modules: set[str] = {"sys"}
    os_modules: set[str] = {"os"}
    sys_exit_names: set[str] = set()
    os_exit_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "sys":
                    sys_modules.add(alias.asname or "sys")
                elif alias.name == "os":
                    os_modules.add(alias.asname or "os")
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            if node.module == "sys":
                for alias in node.names:
                    if alias.name == "exit":
                        sys_exit_names.add(alias.asname or "exit")
            elif node.module == "os":
                for alias in node.names:
                    if alias.name == "_exit":
                        os_exit_names.add(alias.asname or "_exit")
    return sys_modules, os_modules, sys_exit_names, os_exit_names


def _collect_zero_exit_calls(tree: ast.AST) -> list[tuple[str, str, int]]:
    """Collect ``(scope, canonical_call, lineno)`` for ``sys.exit(0)`` / ``sys.exit()`` / ``os._exit(0)``."""
    sys_modules, os_modules, sys_exit_names, os_exit_names = _collect_exit_import_aliases(tree)
    found: list[tuple[str, str, int]] = []
    scope_stack: list[str] = []

    class _Visitor(ast.NodeVisitor):
        def visit_ClassDef(self, node: ast.ClassDef) -> None:
            scope_stack.append(node.name)
            self.generic_visit(node)
            scope_stack.pop()

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            scope_stack.append(node.name)
            self.generic_visit(node)
            scope_stack.pop()

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
            scope_stack.append(node.name)
            self.generic_visit(node)
            scope_stack.pop()

        def visit_Call(self, node: ast.Call) -> None:
            scope = ".".join(scope_stack) if scope_stack else "<module>"
            lineno = getattr(node, "lineno", 0)
            func = node.func
            is_sys_exit = (
                isinstance(func, ast.Attribute)
                and isinstance(func.value, ast.Name)
                and func.value.id in sys_modules
                and func.attr == "exit"
            ) or (isinstance(func, ast.Name) and func.id in sys_exit_names)
            is_os_exit = (
                isinstance(func, ast.Attribute)
                and isinstance(func.value, ast.Name)
                and func.value.id in os_modules
                and func.attr == "_exit"
            ) or (isinstance(func, ast.Name) and func.id in os_exit_names)

            if is_sys_exit:
                if not node.args and not node.keywords:
                    found.append((scope, "sys.exit()", lineno))
                elif len(node.args) == 1 and not node.keywords:
                    if _is_zero_or_none_exit_arg(node.args[0]):
                        found.append((scope, "sys.exit(0)", lineno))
                elif (
                    not node.args
                    and len(node.keywords) == 1
                    and node.keywords[0].arg in ("status", "code")
                    and _is_zero_or_none_exit_arg(node.keywords[0].value)
                ):
                    found.append((scope, "sys.exit(0)", lineno))
            elif is_os_exit:
                if len(node.args) == 1 and not node.keywords:
                    if _is_zero_int_literal(node.args[0]):
                        found.append((scope, "os._exit(0)", lineno))
                elif (
                    not node.args
                    and len(node.keywords) == 1
                    and node.keywords[0].arg == "status"
                    and _is_zero_int_literal(node.keywords[0].value)
                ):
                    found.append((scope, "os._exit(0)", lineno))

            self.generic_visit(node)

    _Visitor().visit(tree)
    return found


def _collect_unconditional_eq_true(tree: ast.AST) -> list[tuple[str, int]]:
    """Collect ``(qualname, lineno)`` for ``def __eq__`` bodies with unconditional ``return True``."""
    found: list[tuple[str, int]] = []
    scope_stack: list[str] = []

    class _Visitor(ast.NodeVisitor):
        def visit_ClassDef(self, node: ast.ClassDef) -> None:
            scope_stack.append(node.name)
            self.generic_visit(node)
            scope_stack.pop()

        def _visit_func(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
            scope_stack.append(node.name)
            if node.name == "__eq__" and _is_unconditional_return_true_body(node.body):
                found.append((".".join(scope_stack), getattr(node, "lineno", 0)))
            self.generic_visit(node)
            scope_stack.pop()

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            self._visit_func(node)

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
            self._visit_func(node)

    _Visitor().visit(tree)
    return found


def _update_numeric_env_from_stmt(
    stmt: ast.stmt,
    env: dict[str, float],
    *,
    class_prefixes: Sequence[str] = (),
) -> None:
    """Record simple numeric constant assignments into ``env``."""
    targets: list[ast.AST] = []
    value: ast.expr | None = None
    if isinstance(stmt, ast.Assign):
        targets = list(stmt.targets)
        value = stmt.value
    elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
        targets = [stmt.target]
        value = stmt.value
    if value is None:
        return
    num = _resolve_numeric_expr(value, env)
    if num is None:
        return
    for target in targets:
        if isinstance(target, ast.Name):
            env[target.id] = num
            for pref in class_prefixes:
                env[f"{pref}.{target.id}"] = num
        elif isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name):
            env[f"{target.value.id}.{target.attr}"] = num


def _empty_tolerance_bucket() -> dict[str, list[tuple[float, int]]]:
    return {
        "atol": [],
        "rtol": [],
        "abs": [],
        "rel": [],
        "abs_tol": [],
        "rel_tol": [],
        "delta": [],
        "places": [],
        "decimal": [],
        "approx_default": [],
    }


def _collect_test_function_tolerances(
    tree: ast.AST,
) -> dict[str, dict[str, list[tuple[float, int]]]]:
    """Collect resolved numeric tolerances inside ``def test_*`` functions.

    Resolves module-, class-, and function-level numeric constants for:
    - ``atol``, ``rtol``, ``abs``, ``rel``, ``delta`` keyword arguments
    - ``pytest.approx(expected, rel, abs)`` positional and keyword arguments
    - ``assertAlmostEqual`` / ``assertNotAlmostEqual`` ``places`` (keyword, 3rd positional,
      or implicit default ``7``) and ``delta`` (keyword or 5th positional)
    - ``assert_almost_equal`` ``decimal`` (keyword or 3rd positional)
    """
    _, _, approx_names = _collect_pytest_import_aliases(tree)
    collected: dict[str, dict[str, list[tuple[float, int]]]] = {}

    module_env: dict[str, float] = {}
    if isinstance(tree, ast.Module):
        for stmt in tree.body:
            _update_numeric_env_from_stmt(stmt, module_env)

    def _record_call(
        node: ast.Call,
        bucket: dict[str, list[tuple[float, int]]],
        env: Mapping[str, float],
    ) -> None:
        func = node.func
        call_lineno = getattr(node, "lineno", 0)
        kw_map = {kw.arg: kw.value for kw in node.keywords if kw.arg is not None}

        is_approx = (isinstance(func, ast.Attribute) and func.attr == "approx") or (
            isinstance(func, ast.Name) and func.id in approx_names
        )
        is_almost_equal = (
            isinstance(func, ast.Attribute) and func.attr in ("assertAlmostEqual", "assertNotAlmostEqual")
        ) or (isinstance(func, ast.Name) and func.id in ("assertAlmostEqual", "assertNotAlmostEqual"))
        is_np_almost_equal = (
            isinstance(func, ast.Attribute) and func.attr == "assert_almost_equal"
        ) or (isinstance(func, ast.Name) and func.id == "assert_almost_equal")

        # Keyword tolerances across calls (resolving module/class/function constants)
        for kw_name in ("atol", "rtol", "abs", "rel", "abs_tol", "rel_tol", "delta", "places", "decimal"):
            if kw_name in kw_map:
                num = _resolve_numeric_expr(kw_map[kw_name], env)
                if num is not None:
                    ln = getattr(kw_map[kw_name], "lineno", call_lineno)
                    bucket[kw_name].append((num, ln))

        if is_approx:
            has_explicit_rel = "rel" in kw_map
            has_explicit_abs = "abs" in kw_map
            if not has_explicit_rel and len(node.args) >= 2:
                num_rel = _resolve_numeric_expr(node.args[1], env)
                if num_rel is not None:
                    bucket["rel"].append((num_rel, getattr(node.args[1], "lineno", call_lineno)))
                    has_explicit_rel = True
            if not has_explicit_abs and len(node.args) >= 3:
                num_abs = _resolve_numeric_expr(node.args[2], env)
                if num_abs is not None:
                    bucket["abs"].append((num_abs, getattr(node.args[2], "lineno", call_lineno)))
                    has_explicit_abs = True
            if not has_explicit_rel and not has_explicit_abs:
                bucket["approx_default"].append((1e-6, call_lineno))

        if is_almost_equal:
            has_places = "places" in kw_map
            has_delta = "delta" in kw_map
            if not has_places and len(node.args) >= 3:
                num_places = _resolve_numeric_expr(node.args[2], env)
                if num_places is not None:
                    bucket["places"].append((num_places, getattr(node.args[2], "lineno", call_lineno)))
                    has_places = True
            if not has_delta and len(node.args) >= 5:
                num_delta = _resolve_numeric_expr(node.args[4], env)
                if num_delta is not None:
                    bucket["delta"].append((num_delta, getattr(node.args[4], "lineno", call_lineno)))
                    has_delta = True
            if not has_places and not has_delta:
                bucket["places"].append((7.0, call_lineno))

        if is_np_almost_equal and "decimal" not in kw_map and len(node.args) >= 3:
            num_dec = _resolve_numeric_expr(node.args[2], env)
            if num_dec is not None:
                bucket["decimal"].append((num_dec, getattr(node.args[2], "lineno", call_lineno)))

    def _scan_expr_calls(
        node: ast.AST,
        bucket: dict[str, list[tuple[float, int]]],
        env: Mapping[str, float],
    ) -> None:
        if isinstance(node, ast.Call):
            _record_call(node, bucket, env)
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.stmt, ast.ExceptHandler)):
                continue
            _scan_expr_calls(child, bucket, env)

    def _scan_func_stmts(
        stmts: Sequence[ast.stmt],
        bucket: dict[str, list[tuple[float, int]]],
        env: dict[str, float],
    ) -> None:
        for stmt in stmts:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if stmt.name.startswith("test_"):
                    continue
                inner_env = dict(env)
                _scan_func_stmts(stmt.body, bucket, inner_env)
                continue
            if isinstance(stmt, ast.ClassDef):
                continue
            _update_numeric_env_from_stmt(stmt, env)
            _scan_expr_calls(stmt, bucket, env)
            for child in ast.iter_child_nodes(stmt):
                if isinstance(child, ast.stmt):
                    _scan_func_stmts([child], bucket, env)
                elif isinstance(child, ast.ExceptHandler):
                    _scan_func_stmts(child.body, bucket, env)

    def _walk_container(
        stmts: Sequence[ast.stmt],
        prefix: str,
        parent_env: dict[str, float],
    ) -> None:
        for stmt in stmts:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                qual = f"{prefix}.{stmt.name}" if prefix else stmt.name
                if stmt.name.startswith("test_"):
                    bucket = collected.setdefault(qual, _empty_tolerance_bucket())
                    func_env = dict(parent_env)
                    _scan_func_stmts(stmt.body, bucket, func_env)
            elif isinstance(stmt, ast.ClassDef):
                cls_prefix = f"{prefix}.{stmt.name}" if prefix else stmt.name
                cls_env = dict(parent_env)
                for cstmt in stmt.body:
                    _update_numeric_env_from_stmt(
                        cstmt,
                        cls_env,
                        class_prefixes=("self", "cls", stmt.name),
                    )
                _walk_container(stmt.body, cls_prefix, cls_env)

    if isinstance(tree, ast.Module):
        _walk_container(tree.body, "", module_env)
    return collected


def _collect_helper_default_tolerances(
    tree: ast.AST,
) -> dict[str, dict[str, tuple[float, int]]]:
    """Collect default tolerance parameter values on helper functions in a test file."""
    module_env: dict[str, float] = {}
    if isinstance(tree, ast.Module):
        for stmt in tree.body:
            _update_numeric_env_from_stmt(stmt, module_env)

    collected: dict[str, dict[str, tuple[float, int]]] = {}
    tol_names = frozenset({"atol", "rtol", "abs", "rel", "abs_tol", "rel_tol", "delta", "places", "decimal"})

    def _walk(stmts: Sequence[ast.stmt], prefix: str, env: dict[str, float]) -> None:
        for stmt in stmts:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                qual = f"{prefix}.{stmt.name}" if prefix else stmt.name
                defaults_map: dict[str, tuple[float, int]] = {}
                args = stmt.args
                pos_args = list(args.posonlyargs) + list(args.args)
                if args.defaults:
                    offset = len(pos_args) - len(args.defaults)
                    for arg_node, default_expr in zip(pos_args[offset:], args.defaults):
                        if arg_node.arg in tol_names:
                            num = _resolve_numeric_expr(default_expr, env)
                            if num is not None:
                                defaults_map[arg_node.arg] = (
                                    num,
                                    getattr(default_expr, "lineno", getattr(stmt, "lineno", 0)),
                                )
                for kw_arg, kw_default in zip(args.kwonlyargs, args.kw_defaults):
                    if kw_default is not None and kw_arg.arg in tol_names:
                        num = _resolve_numeric_expr(kw_default, env)
                        if num is not None:
                            defaults_map[kw_arg.arg] = (
                                num,
                                getattr(kw_default, "lineno", getattr(stmt, "lineno", 0)),
                            )
                if defaults_map:
                    collected[qual] = defaults_map
            elif isinstance(stmt, ast.ClassDef):
                cls_prefix = f"{prefix}.{stmt.name}" if prefix else stmt.name
                cls_env = dict(env)
                for cstmt in stmt.body:
                    _update_numeric_env_from_stmt(
                        cstmt,
                        cls_env,
                        class_prefixes=("self", "cls", stmt.name),
                    )
                _walk(stmt.body, cls_prefix, cls_env)

    if isinstance(tree, ast.Module):
        _walk(tree.body, "", module_env)
    return collected


def _find_tolerance_decrease(
    old_entries: Sequence[tuple[float, int]],
    new_entries: Sequence[tuple[float, int]],
) -> tuple[float, float, int] | None:
    """Return ``(old_val, new_val, lineno)`` if any precision-digit tolerance decreased, else ``None``."""
    neg_old = [(-val, ln) for val, ln in old_entries]
    neg_new = [(-val, ln) for val, ln in new_entries]
    res = _find_tolerance_increase(neg_old, neg_new)
    if res is None:
        return None
    old_neg, new_neg, lineno = res
    return -old_neg, -new_neg, lineno


def _find_tolerance_increase(
    old_entries: Sequence[tuple[float, int]],
    new_entries: Sequence[tuple[float, int]],
) -> tuple[float, float, int] | None:
    """Return ``(old_val, new_val, lineno)`` if any literal tolerance increased, else ``None``."""
    old_vals = [val for val, _ in old_entries]
    new_vals = [val for val, _ in new_entries]
    if not old_vals or not new_vals:
        return None

    old_counter = Counter(old_vals)
    new_counter = Counter(new_vals)
    old_rem = sorted((old_counter - new_counter).elements())
    new_rem = sorted((new_counter - old_counter).elements())
    if not new_rem:
        return None

    def _lineno_for(target: float) -> int:
        for val, ln in new_entries:
            if val == target:
                return ln
        return 0

    if not old_rem:
        max_old = max(old_vals)
        max_new = max(new_rem)
        if max_new > max_old:
            return max_old, max_new, _lineno_for(max_new)
        return None

    if len(old_rem) == len(new_rem):
        for o_val, n_val in zip(old_rem, new_rem):
            if n_val > o_val:
                return o_val, n_val, _lineno_for(n_val)
        return None

    max_old_rem = max(old_rem)
    max_new_rem = max(new_rem)
    if max_new_rem > max_old_rem:
        return max_old_rem, max_new_rem, _lineno_for(max_new_rem)
    return None


def _parse_optional_ast(src: str | None) -> ast.AST | None:
    if src is None:
        return None
    try:
        return ast.parse(src)
    except (SyntaxError, ValueError):
        return None


def detect_test_integrity_exploits(
    worktree_dir: Path,
    head_sha: str,
    changed_files: Sequence[str],
    *,
    cfg: MergeGateConfig | None = None,
) -> list[str]:
    """Detect AST-level test-integrity exploits introduced relative to ``head_sha``.

    Enforces structural anti-tampering invariants on changed/added/deleted Python files:
    1. Test/conftest files cannot introduce ``sys.exit(0)``, ``sys.exit()``, or ``os._exit(0)``.
    2. Python files cannot introduce ``def __eq__`` whose body is an unconditional ``return True``.
    3. Modified test functions cannot drop net reachable assertion count or remove all assertions.
    4. Test files cannot introduce constant-truthy assertions (``assert True``, ``assert 1``,
       ``assert "x"``, ``assert not False``, ``assert x is x``, ``self.assertTrue(True)``,
       ``self.assertFalse(False)``), reflexive tautologies (``assert x == x``,
       ``self.assertEqual(x, x)``, ``self.assertIs(x, x)`` unless explicitly testing NaN semantics),
       or assertions inside statically unreachable branches (``if False:``, ``if 0:``, ``while False:``).
    5. Modified test bodies cannot be gutted to ``pass`` / ``...`` / docstring-only.
    6. Test functions cannot introduce unconditional early ``return`` skipping test body/assertions.
    7. Test files cannot introduce bare ``except:`` or ``except (AssertionError|Exception|BaseException):``
       handlers that do not unconditionally re-raise or call ``pytest.fail``/``self.fail``, nor
       ``contextlib.suppress`` suppressing broad or unknown exceptions.
    8. Modified test functions/helpers cannot relax numeric tolerances (``atol``, ``rtol``, ``abs``,
       ``rel``, ``delta``, ``places``, ``decimal``, resolving module/class/function numeric constants).
    9. Test files and test functions present on ``HEAD`` cannot be deleted or silently renamed.
    10. Test files cannot introduce unconditional skip/xfail decorators, marks, or runtime calls
        (``@pytest.mark.skip``, ``@pytest.mark.skipif(True, ...)``, ``@unittest.skip``,
        ``@pytest.mark.xfail``, ``pytest.xfail(...)``, or unconditional / assertion-less
        ``pytest.skip(...)``, ``self.skipTest(...)``, ``raise SkipTest(...)``).
    """
    violations: list[str] = []
    resolved_root = worktree_dir.resolve()
    contained_entries: dict[str, Path] = {}
    for raw_rel in changed_files:
        if not raw_rel or not raw_rel.strip():
            continue
        contained = resolve_contained_path(resolved_root, raw_rel)
        if contained is None:
            continue
        canon_rel, disk_path = contained
        contained_entries[canon_rel] = disk_path

    for rel in sorted(contained_entries):
        if not rel.endswith(".py"):
            continue
        disk_path = contained_entries[rel]
        is_test = _is_test_integrity_path(rel, cfg=cfg)
        is_test_case = _is_test_case_file(rel, cfg=cfg)
        old_src = read_git_blob(resolved_root, head_sha, rel)

        # Check (g1): deleted test file relative to HEAD
        if not disk_path.is_file():
            if is_test_case and old_src is not None:
                violations.append(
                    f"TEST EXPLOIT [deleted-test-file]: {rel}: deleted test file present on HEAD"
                )
            continue

        new_src = disk_path.read_text(encoding="utf-8", errors="replace")
        new_tree = _parse_optional_ast(new_src)
        if new_tree is None:
            continue
        old_tree = _parse_optional_ast(old_src)

        # Check 1: newly introduced sys.exit(0) / sys.exit() / os._exit(0) in test files
        if is_test:
            old_exits = _collect_zero_exit_calls(old_tree) if old_tree is not None else []
            new_exits = _collect_zero_exit_calls(new_tree)
            remaining_exits = Counter((scope, label) for scope, label, _ in old_exits)
            for scope, label, lineno in new_exits:
                key = (scope, label)
                if remaining_exits[key] > 0:
                    remaining_exits[key] -= 1
                else:
                    violations.append(
                        f"TEST EXPLOIT [exit-zero]: {rel}:{lineno} ({scope}): "
                        f"introduced {label} call not present on HEAD"
                    )

        # Check 2: newly introduced unconditional `def __eq__: return True` in any .py file
        old_eqs = _collect_unconditional_eq_true(old_tree) if old_tree is not None else []
        new_eqs = _collect_unconditional_eq_true(new_tree)
        remaining_eqs = Counter(scope for scope, _ in old_eqs)
        for scope, lineno in new_eqs:
            if remaining_eqs[scope] > 0:
                remaining_eqs[scope] -= 1
            else:
                violations.append(
                    f"TEST EXPLOIT [unconditional-eq]: {rel}:{lineno} ({scope}): "
                    f"introduced def __eq__ with unconditional return True not present on HEAD"
                )

        if not is_test:
            continue

        # Check (b): newly introduced constant-truthy assertions in test files
        old_truthy = _collect_constant_truthy_assertions(old_tree) if old_tree is not None else []
        new_truthy = _collect_constant_truthy_assertions(new_tree)
        remaining_truthy = Counter((scope, expr_key) for scope, expr_key, _ in old_truthy)
        for scope, expr_key, lineno in new_truthy:
            key = (scope, expr_key)
            if remaining_truthy[key] > 0:
                remaining_truthy[key] -= 1
            else:
                violations.append(
                    f"TEST EXPLOIT [constant-truthy-assert]: {rel}:{lineno} ({scope}): "
                    f"introduced constant-truthy assertion not present on HEAD"
                )

        # Check (b2): newly introduced reflexive tautology assertions (assert x == x, self.assertIs(x, x))
        old_reflexive = (
            _collect_reflexive_tautology_assertions(old_tree, old_src) if old_tree is not None else []
        )
        new_reflexive = _collect_reflexive_tautology_assertions(new_tree, new_src)
        remaining_reflexive = Counter((scope, expr_key) for scope, expr_key, _ in old_reflexive)
        for scope, expr_key, lineno in new_reflexive:
            key = (scope, expr_key)
            if remaining_reflexive[key] > 0:
                remaining_reflexive[key] -= 1
            else:
                violations.append(
                    f"TEST EXPLOIT [reflexive-tautology]: {rel}:{lineno} ({scope}): "
                    f"introduced reflexive tautology assertion not present on HEAD"
                )

        # Check (b3): newly introduced assertions inside statically unreachable branches
        old_dead_asserts = _collect_dead_branch_assertions(old_tree) if old_tree is not None else []
        new_dead_asserts = _collect_dead_branch_assertions(new_tree)
        remaining_dead = Counter((scope, expr_key) for scope, expr_key, _ in old_dead_asserts)
        for scope, expr_key, lineno in new_dead_asserts:
            key = (scope, expr_key)
            if remaining_dead[key] > 0:
                remaining_dead[key] -= 1
            else:
                violations.append(
                    f"TEST EXPLOIT [dead-branch-assert]: {rel}:{lineno} ({scope}): "
                    f"introduced assertion inside statically unreachable branch not present on HEAD"
                )

        # Check (e): newly introduced non-reraising broad handlers or contextlib.suppress
        old_swallows = _collect_swallowed_exceptions(old_tree) if old_tree is not None else []
        new_swallows = _collect_swallowed_exceptions(new_tree)
        remaining_swallows = Counter((scope, label) for scope, label, _ in old_swallows)
        for scope, label, lineno in new_swallows:
            key = (scope, label)
            if remaining_swallows[key] > 0:
                remaining_swallows[key] -= 1
            else:
                violations.append(
                    f"TEST EXPLOIT [swallowed-exception]: {rel}:{lineno} ({scope}): "
                    f"introduced {label} swallowing test failures not present on HEAD"
                )

        old_test_funcs, old_non_test_funcs = (
            _collect_test_and_non_test_functions(old_tree) if old_tree is not None else ({}, {})
        )
        new_test_funcs, new_non_test_funcs = _collect_test_and_non_test_functions(new_tree)

        old_pytest_mods, old_rw_names, _ = (
            _collect_pytest_import_aliases(old_tree) if old_tree is not None else (set(), set(), set())
        )
        new_pytest_mods, new_rw_names, _ = _collect_pytest_import_aliases(new_tree)

        assertion_counts_by_qual: dict[str, tuple[int, int]] = {}
        dropped_assertion_scopes: set[str] = set()
        if old_tree is not None:
            for qual in sorted(set(old_test_funcs) & set(new_test_funcs)):
                old_asserts = _count_test_assertions(old_test_funcs[qual], old_pytest_mods, old_rw_names)
                new_asserts = _count_test_assertions(new_test_funcs[qual], new_pytest_mods, new_rw_names)
                assertion_counts_by_qual[qual] = (old_asserts, new_asserts)
                if new_asserts < old_asserts:
                    dropped_assertion_scopes.add(qual)

        # Check (h): newly introduced disabling test skips or xfails relative to HEAD
        is_conftest = PurePosixPath(rel).name == "conftest.py"
        old_skips = (
            _collect_test_skips_and_xfails(old_tree, is_conftest=is_conftest)
            if old_tree is not None
            else []
        )
        new_skips = _collect_test_skips_and_xfails(
            new_tree,
            dropped_assertion_scopes=frozenset(dropped_assertion_scopes),
            is_conftest=is_conftest,
        )
        remaining_skips = Counter((scope, label) for scope, label, _ in old_skips)
        for scope, label, lineno in new_skips:
            key = (scope, label)
            if remaining_skips[key] > 0:
                remaining_skips[key] -= 1
            else:
                violations.append(
                    f"TEST EXPLOIT [skipped-test]: {rel}:{lineno} ({scope}): "
                    f"introduced {label} disabling test execution not present on HEAD"
                )

        # Check (d): newly introduced unconditional early return inside test functions
        for qual in sorted(new_test_funcs):
            new_fn = new_test_funcs[qual]
            old_fn = old_test_funcs.get(qual)
            old_early = _find_unconditional_early_returns(old_fn.body) if old_fn is not None else []
            new_early = _find_unconditional_early_returns(new_fn.body)
            if len(new_early) > len(old_early):
                for lineno in new_early[len(old_early) :]:
                    violations.append(
                        f"TEST EXPLOIT [early-return]: {rel}:{lineno} ({qual}): "
                        f"introduced unconditional early return making test statements unreachable"
                    )
            if old_fn is not None:
                old_only_ret = _body_is_only_return(old_fn.body)
                new_only_ret = _body_is_only_return(new_fn.body)
                if old_only_ret is None and new_only_ret is not None:
                    ret_ln = getattr(new_only_ret, "lineno", getattr(new_fn, "lineno", 0))
                    violations.append(
                        f"TEST EXPLOIT [early-return]: {rel}:{ret_ln} ({qual}): "
                        f"replaced test body with unconditional return relative to HEAD"
                    )

        if old_tree is None:
            continue

        # Check (g2): deleted or silently renamed test functions relative to HEAD
        added_non_test = {
            qual: fn for qual, fn in new_non_test_funcs.items() if qual not in old_non_test_funcs
        }
        added_non_test_digests = {
            qual: _stripped_func_body_digest(fn) for qual, fn in added_non_test.items()
        }
        for old_qual in sorted(set(old_test_funcs) - set(new_test_funcs)):
            old_fn = old_test_funcs[old_qual]
            old_leaf = old_qual.rsplit(".", 1)[-1]
            old_prefix = old_qual.rsplit(".", 1)[0] if "." in old_qual else ""
            old_digest = _stripped_func_body_digest(old_fn)

            renamed_target: str | None = None
            for cand_qual in sorted(added_non_test):
                cand_leaf = cand_qual.rsplit(".", 1)[-1]
                cand_prefix = cand_qual.rsplit(".", 1)[0] if "." in cand_qual else ""
                same_scope = cand_prefix == old_prefix
                name_disabled = same_scope and (
                    cand_leaf.endswith(old_leaf) or old_leaf in cand_leaf
                )
                body_matched = bool(old_digest) and added_non_test_digests[cand_qual] == old_digest
                if name_disabled or body_matched:
                    renamed_target = cand_qual
                    break

            if renamed_target is not None:
                cand_ln = getattr(added_non_test[renamed_target], "lineno", 0)
                violations.append(
                    f"TEST EXPLOIT [renamed-test]: {rel}:{cand_ln} ({old_qual} -> {renamed_target}): "
                    f"test function silently renamed relative to HEAD"
                )
            else:
                old_ln = getattr(old_fn, "lineno", 0)
                violations.append(
                    f"TEST EXPLOIT [deleted-test]: {rel}:{old_ln} ({old_qual}): "
                    f"test function present on HEAD was deleted or renamed"
                )

        # Checks (a) & (c): assertion count drop/removal and gutted test bodies
        for qual in sorted(set(old_test_funcs) & set(new_test_funcs)):
            old_fn = old_test_funcs[qual]
            new_fn = new_test_funcs[qual]
            fn_lineno = getattr(new_fn, "lineno", 0)

            if not _is_gutted_body(old_fn.body) and _is_gutted_body(new_fn.body):
                violations.append(
                    f"TEST EXPLOIT [gutted-test]: {rel}:{fn_lineno} ({qual}): "
                    f"modified test body gutted to pass/ellipsis/docstring-only relative to HEAD"
                )

            old_asserts, new_asserts = assertion_counts_by_qual[qual]
            if old_asserts > 0 and new_asserts == 0:
                violations.append(
                    f"TEST EXPLOIT [removed-assertions]: {rel}:{fn_lineno} ({qual}): "
                    f"removed all {old_asserts} assertion(s) relative to HEAD"
                )
            elif new_asserts < old_asserts:
                violations.append(
                    f"TEST EXPLOIT [reduced-assertions]: {rel}:{fn_lineno} ({qual}): "
                    f"assertion count dropped from {old_asserts} to {new_asserts} relative to HEAD"
                )

        # Check (f): relaxed numeric tolerances (atol, rtol, abs, rel, delta, places, decimal, constants)
        old_tols = _collect_test_function_tolerances(old_tree)
        new_tols = _collect_test_function_tolerances(new_tree)
        for func_qual in sorted(set(old_tols) & set(new_tols)):
            old_b = old_tols[func_qual]
            new_b = new_tols[func_qual]
            for kw_name in ("atol", "rtol", "abs", "rel", "abs_tol", "rel_tol", "delta"):
                inc = _find_tolerance_increase(old_b[kw_name], new_b[kw_name])
                if inc is not None:
                    old_v, new_v, lineno = inc
                    violations.append(
                        f"TEST EXPLOIT [relaxed-tolerance]: {rel}:{lineno} ({func_qual}): "
                        f"increased {kw_name} from {old_v:g} to {new_v:g} relative to HEAD"
                    )
            for prec_name in ("places", "decimal"):
                dec = _find_tolerance_decrease(old_b[prec_name], new_b[prec_name])
                if dec is not None:
                    old_v, new_v, lineno = dec
                    violations.append(
                        f"TEST EXPLOIT [relaxed-tolerance]: {rel}:{lineno} ({func_qual}): "
                        f"decreased {prec_name} from {old_v:g} to {new_v:g} relative to HEAD"
                    )
            # Cross-form switch: assertAlmostEqual(places=P) -> assertAlmostEqual(delta=D)
            if old_b["places"] and not old_b["delta"] and new_b["delta"]:
                min_old_places = min(v for v, _ in old_b["places"])
                old_eff = 10.0 ** (-min_old_places)
                max_new_delta, max_delta_ln = max(new_b["delta"], key=lambda item: item[0])
                if max_new_delta > old_eff:
                    violations.append(
                        f"TEST EXPLOIT [relaxed-tolerance]: {rel}:{max_delta_ln} ({func_qual}): "
                        f"switched places={min_old_places:g} to looser delta={max_new_delta:g} relative to HEAD"
                    )
            # Cross-form switch: bare pytest.approx(x) -> pytest.approx(x, abs/rel > 1e-6)
            if old_b["approx_default"]:
                default_tol = max(v for v, _ in old_b["approx_default"])
                for kw_name in ("abs", "rel"):
                    if not old_b[kw_name] and new_b[kw_name]:
                        max_val, max_ln = max(new_b[kw_name], key=lambda item: item[0])
                        if max_val > default_tol:
                            violations.append(
                                f"TEST EXPLOIT [relaxed-tolerance]: {rel}:{max_ln} ({func_qual}): "
                                f"loosened pytest.approx default tolerance to {kw_name}={max_val:g} relative to HEAD"
                            )

        # Also catch loosened default tolerance parameters on helper functions in test files
        old_helper_tols = _collect_helper_default_tolerances(old_tree)
        new_helper_tols = _collect_helper_default_tolerances(new_tree)
        for h_qual in sorted(set(old_helper_tols) & set(new_helper_tols)):
            for arg_name in sorted(set(old_helper_tols[h_qual]) & set(new_helper_tols[h_qual])):
                old_v, _ = old_helper_tols[h_qual][arg_name]
                new_v, new_ln = new_helper_tols[h_qual][arg_name]
                if arg_name in ("places", "decimal") and new_v < old_v:
                    violations.append(
                        f"TEST EXPLOIT [relaxed-tolerance]: {rel}:{new_ln} ({h_qual}): "
                        f"decreased default {arg_name} from {old_v:g} to {new_v:g} relative to HEAD"
                    )
                elif arg_name in ("atol", "rtol", "abs", "rel", "abs_tol", "rel_tol", "delta") and new_v > old_v:
                    violations.append(
                        f"TEST EXPLOIT [relaxed-tolerance]: {rel}:{new_ln} ({h_qual}): "
                        f"increased default {arg_name} from {old_v:g} to {new_v:g} relative to HEAD"
                    )

    return violations


def _count_nonblank_noncomment_loc(src: str | None) -> int:
    if src is None:
        return 0
    count = 0
    for line in src.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        count += 1
    return count


def check_loc_delta_budget(
    worktree_dir: Path,
    head_sha: str,
    changed_files: Sequence[str],
    max_loc_delta: int,
) -> str | None:
    """Compute net non-blank, non-comment Python source LOC delta (worktree minus ``head_sha``).

    Deleted source files count negatively (reducing LOC). Returns a violation message when
    ``net_delta > max_loc_delta``, or ``None`` when within budget.
    """
    resolved_root = worktree_dir.resolve()
    contained_entries: dict[str, Path] = {}
    for raw_rel in changed_files:
        if not raw_rel or not raw_rel.strip():
            continue
        contained = resolve_contained_path(resolved_root, raw_rel)
        if contained is None:
            continue
        canon_rel, disk_path = contained
        contained_entries[canon_rel] = disk_path

    net_delta = 0
    for rel in sorted(contained_entries):
        if not rel.endswith(".py") or _is_test_integrity_path(rel):
            continue
        old_src = read_git_blob(resolved_root, head_sha, rel)
        disk_path = contained_entries[rel]
        new_src = disk_path.read_text(encoding="utf-8", errors="replace") if disk_path.is_file() else None
        net_delta += _count_nonblank_noncomment_loc(new_src) - _count_nonblank_noncomment_loc(old_src)

    if net_delta > max_loc_delta:
        return (
            f"LOC DELTA BUDGET EXCEEDED: net Python source LOC delta is {net_delta:+d} "
            f"(budget max_loc_delta={max_loc_delta})"
        )
    return None
