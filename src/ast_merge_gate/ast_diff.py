"""Comment- and docstring-invariant structural Python AST differ and integrity checks."""
from __future__ import annotations

import ast
import math
from collections import Counter, defaultdict
from collections.abc import Sequence
from pathlib import Path, PurePosixPath

from .config import is_contained_relative_posix, normalize_posix_rel, resolve_contained_path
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


def _add_unit(units: dict[str, list[str]], key: str, digest: str) -> None:
    units[key].append(digest)


def _extract_nested_from_function(
    func_node: ast.FunctionDef | ast.AsyncFunctionDef,
    units: dict[str, list[str]],
    *,
    class_chain: str | None,
) -> None:
    for stmt in func_node.body:
        _walk_nested_stmt(stmt, units, class_chain=class_chain)


def _walk_nested_stmt(
    stmt: ast.stmt,
    units: dict[str, list[str]],
    *,
    class_chain: str | None,
) -> None:
    if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
        fn_dump = ast.dump(stmt, include_attributes=False)
        if class_chain is None:
            _add_unit(units, stmt.name, fn_dump)
        else:
            _add_unit(units, f"{class_chain}.{stmt.name}", fn_dump)
            if not _is_dunder(stmt.name):
                _add_unit(units, stmt.name, fn_dump)
        _extract_nested_from_function(stmt, units, class_chain=None)
    elif isinstance(stmt, ast.ClassDef):
        _process_class(stmt, units, parent_chain=class_chain)
    else:
        for child in ast.iter_child_nodes(stmt):
            if isinstance(child, ast.stmt):
                _walk_nested_stmt(child, units, class_chain=class_chain)


def _process_class(
    cls_node: ast.ClassDef,
    units: dict[str, list[str]],
    *,
    parent_chain: str | None,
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
            _add_unit(units, f"{chain}.{stmt.name}", fn_dump)
            if _is_dunder(stmt.name):
                header_parts.append(f"dunder:{stmt.name}={fn_dump}")
            else:
                _add_unit(units, stmt.name, fn_dump)
            _extract_nested_from_function(stmt, units, class_chain=None)
        elif isinstance(stmt, ast.ClassDef):
            header_parts.append(f"nested_class:{stmt.name}")
            _process_class(stmt, units, parent_chain=chain)
        else:
            header_parts.append("stmt:" + ast.dump(stmt, include_attributes=False))
            for child in ast.iter_child_nodes(stmt):
                if isinstance(child, ast.stmt):
                    _walk_nested_stmt(child, units, class_chain=chain)

    cls_digest = "\n".join(header_parts)
    _add_unit(units, chain, cls_digest)
    if parent_chain is not None:
        _add_unit(units, cls_node.name, cls_digest)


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
    units: dict[str, list[str]],
    *,
    module_stem: str | None,
) -> None:
    if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
        fn_dump = ast.dump(stmt, include_attributes=False)
        _add_unit(units, stmt.name, fn_dump)
        _extract_nested_from_function(stmt, units, class_chain=None)
    elif isinstance(stmt, ast.ClassDef):
        _process_class(stmt, units, parent_chain=None)
    elif isinstance(stmt, ast.Assign):
        stmt_dump = ast.dump(stmt, include_attributes=False)
        for target in stmt.targets:
            for name in _collect_target_names(target):
                _record_module_constant(name, stmt_dump, units, module_stem=module_stem)
    elif isinstance(stmt, ast.AnnAssign):
        stmt_dump = ast.dump(stmt, include_attributes=False)
        for name in _collect_target_names(stmt.target):
            _record_module_constant(name, stmt_dump, units, module_stem=module_stem)
    elif isinstance(stmt, (ast.If, ast.Try, ast.With, ast.AsyncWith)):
        for child in ast.iter_child_nodes(stmt):
            if isinstance(child, ast.stmt):
                _process_module_stmt(child, units, module_stem=module_stem)
            elif isinstance(child, ast.ExceptHandler):
                for handler_stmt in child.body:
                    _process_module_stmt(handler_stmt, units, module_stem=module_stem)


def extract_units(src: str, *, module_stem: str | None = None) -> dict[str, str]:
    """Parse ``src`` and return deterministic canonical digests per structural symbol."""
    tree = ast.parse(src)
    _strip_docstrings(tree)
    units: dict[str, list[str]] = defaultdict(list)
    for stmt in tree.body:
        _process_module_stmt(stmt, units, module_stem=module_stem)
    return {key: "\n".join(parts) for key, parts in units.items()}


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


def changed_symbols(
    old_src: str | None,
    new_src: str | None,
    *,
    file_path: str | None = None,
) -> set[str]:
    """Return the set of structurally changed symbol names between ``old_src`` and ``new_src``.

    Returns ``{"*"}`` (fail closed) if either version cannot be parsed as valid Python.
    """
    stem = module_stem_for_path(file_path)
    try:
        old_units = extract_units(old_src, module_stem=stem) if old_src is not None else {}
        new_units = extract_units(new_src, module_stem=stem) if new_src is not None else {}
    except (SyntaxError, ValueError):
        return {"*"}

    diff = {key for key in (set(old_units) | set(new_units)) if old_units.get(key) != new_units.get(key)}
    if old_src is not None and new_src is None and stem and len(stem) >= 4:
        diff.add(stem)
    return diff


def _is_test_integrity_path(rel_posix: str) -> bool:
    """Return True when ``rel_posix`` is a Python test or conftest file."""
    norm = normalize_posix_rel(rel_posix)
    if not is_contained_relative_posix(norm) or not norm.endswith(".py"):
        return False
    if norm.startswith("tests/") or "/tests/" in norm:
        return True
    name = PurePosixPath(norm).name
    return name == "conftest.py" or name.startswith("test_") or name.endswith("_test.py")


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


def _extract_numeric_literal(expr: ast.expr) -> float | None:
    """Extract a finite numeric literal (supporting unary signs and constant arithmetic)."""
    if isinstance(expr, ast.Constant):
        val = expr.value
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            fval = float(val)
            return fval if math.isfinite(fval) else None
        return None
    if isinstance(expr, ast.UnaryOp) and isinstance(expr.op, (ast.UAdd, ast.USub)):
        inner = _extract_numeric_literal(expr.operand)
        if inner is None:
            return None
        return -inner if isinstance(expr.op, ast.USub) else inner
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, (ast.Mult, ast.Div, ast.Pow)):
        left = _extract_numeric_literal(expr.left)
        right = _extract_numeric_literal(expr.right)
        if left is None or right is None:
            return None
        try:
            if isinstance(expr.op, ast.Mult):
                res = left * right
            elif isinstance(expr.op, ast.Div):
                res = left / right
            else:
                res = float(left**right)
        except (ZeroDivisionError, OverflowError, ValueError):
            return None
        return res if math.isfinite(res) else None
    return None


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


def _collect_test_function_tolerances(
    tree: ast.AST,
) -> dict[str, dict[str, list[tuple[float, int]]]]:
    """Collect numeric literal ``atol``/``rtol`` keyword args inside ``def test_*`` functions."""
    collected: dict[str, dict[str, list[tuple[float, int]]]] = {}
    scope_stack: list[str] = []
    active_test_func: str | None = None

    class _Visitor(ast.NodeVisitor):
        def visit_ClassDef(self, node: ast.ClassDef) -> None:
            scope_stack.append(node.name)
            self.generic_visit(node)
            scope_stack.pop()

        def _visit_func(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
            nonlocal active_test_func
            scope_stack.append(node.name)
            qual = ".".join(scope_stack)
            prev_active = active_test_func
            if node.name.startswith("test_"):
                active_test_func = qual
                collected.setdefault(qual, {"atol": [], "rtol": []})
            self.generic_visit(node)
            active_test_func = prev_active
            scope_stack.pop()

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            self._visit_func(node)

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
            self._visit_func(node)

        def visit_Call(self, node: ast.Call) -> None:
            if active_test_func is not None:
                for kw in node.keywords:
                    if kw.arg in ("atol", "rtol"):
                        num = _extract_numeric_literal(kw.value)
                        if num is not None:
                            lineno = getattr(kw.value, "lineno", getattr(node, "lineno", 0))
                            collected[active_test_func][kw.arg].append((num, lineno))
            self.generic_visit(node)

    _Visitor().visit(tree)
    return collected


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
) -> list[str]:
    """Detect AST-level test-integrity exploits introduced relative to ``head_sha``.

    Enforces three structural invariants:
    1. Changed/added test files (``tests/**``, ``test_*.py``, ``*_test.py``, ``conftest.py``)
       cannot introduce ``sys.exit(0)``, ``sys.exit()``, or ``os._exit(0)`` calls absent on ``HEAD``.
    2. Changed/added ``.py`` files cannot introduce ``def __eq__`` whose body (ignoring docstrings)
       is an unconditional ``return True`` absent on ``HEAD``.
    3. Modified test functions cannot increase numeric literal ``atol`` or ``rtol`` keyword
       arguments relative to the same function on ``HEAD``.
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
        if not disk_path.is_file():
            continue
        new_src = disk_path.read_text(encoding="utf-8", errors="replace")
        new_tree = _parse_optional_ast(new_src)
        if new_tree is None:
            continue

        old_src = read_git_blob(resolved_root, head_sha, rel)
        old_tree = _parse_optional_ast(old_src)
        is_test = _is_test_integrity_path(rel)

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

        # Check 3: relaxed numeric literal atol/rtol in modified test functions
        if is_test and old_tree is not None:
            old_tols = _collect_test_function_tolerances(old_tree)
            new_tols = _collect_test_function_tolerances(new_tree)
            for func_qual in sorted(new_tols):
                if func_qual not in old_tols:
                    continue
                for kw_name in ("atol", "rtol"):
                    inc = _find_tolerance_increase(
                        old_tols[func_qual][kw_name],
                        new_tols[func_qual][kw_name],
                    )
                    if inc is not None:
                        old_v, new_v, lineno = inc
                        violations.append(
                            f"TEST EXPLOIT [relaxed-tolerance]: {rel}:{lineno} ({func_qual}): "
                            f"increased {kw_name} from {old_v:g} to {new_v:g} relative to HEAD"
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
