"""Comment- and docstring-invariant structural Python AST differ."""
from __future__ import annotations

import ast
from collections import defaultdict
from pathlib import PurePosixPath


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
    posix = PurePosixPath(file_path.replace("\\", "/"))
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
