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
from .config import MergeGateConfig, compile_glob, is_source_file, matches_any_glob, normalize_posix_rel

_IDENT_RE = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]{3,}\b", re.ASCII)
_SHORT_CALL_RE = re.compile(r"\.([A-Za-z_][A-Za-z0-9_]{0,2})\s*\(", re.ASCII)
_DOTTED_RE = re.compile(
    r"\b([A-Za-z_][A-Za-z0-9_]*)(?=\.([A-Za-z_][A-Za-z0-9_]*)\b)",
    re.ASCII,
)
_FROM_HEADER_RE = re.compile(r"^from[ \t]+(\.*[A-Za-z_][A-Za-z0-9_.]*|\.+)[ \t]+import[ \t]+(.*)$")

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
class _HelperTarget:
    helper_sym: str | None
    helper_mods: tuple[str, ...]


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
                for idx in range(len(segs)):
                    imported_modules.add(".".join(segs[idx:]))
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
        for idx in range(len(mod_segs)):
            imported_modules.add(".".join(mod_segs[idx:]))
        mod_leaf = mod_segs[-1] if mod_segs else ""

        for comma_chunk in names_raw.split(","):
            chunk = comma_chunk.strip()
            if not chunk or chunk == "*":
                continue
            sym = chunk.split(" as ", 1)[0].strip()
            if not sym or not sym.isidentifier():
                continue
            if mod_clean:
                combined = f"{mod_clean}.{sym}"
                c_segs = combined.split(".")
                for idx in range(len(c_segs)):
                    imported_modules.add(".".join(c_segs[idx:]))
            else:
                imported_modules.add(sym)
            if mod_leaf:
                imported_dotted.add(f"{mod_leaf}.{sym}")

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
    """Single-pass inverted token & 1-hop helper graph index over a repository's test suite."""

    def __init__(
        self,
        *,
        test_files: tuple[str, ...],
        ident_to_tests: dict[str, set[str]],
        short_call_to_tests: dict[str, set[str]],
        dotted_to_tests: dict[str, set[str]],
        module_import_to_tests: dict[str, set[str]],
        test_contents: dict[str, str],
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
        self.test_contents = test_contents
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
        test_contents: dict[str, str] = {}

        for rel, text in _read_files_ordered(test_files_list):
            test_contents[rel] = text
            for tok in set(_IDENT_RE.findall(text)):
                ident_to_tests[tok].add(rel)
            if "(" in text and "." in text:
                for short_tok in set(_SHORT_CALL_RE.findall(text)):
                    short_call_to_tests[short_tok].add(rel)
            if "." in text:
                for left, right in set(_DOTTED_RE.findall(text)):
                    dotted_to_tests[f"{left}.{right}"].add(rel)
            if "import" in text:
                imp_mods, imp_dotted = _extract_imports(text)
                for mod in imp_mods:
                    module_import_to_tests[mod].add(rel)
                for pair in imp_dotted:
                    dotted_to_tests[pair].add(rel)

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

            lines = text.splitlines(keepends=True)
            for stmt in tree.body:
                start = max(0, (stmt.lineno - 1))
                end = stmt.end_lineno if stmt.end_lineno is not None else stmt.lineno
                snippet = "".join(lines[start:end])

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

                idents = set(_IDENT_RE.findall(snippet))
                short_calls = set(_SHORT_CALL_RE.findall(snippet))
                dotted_pairs = {f"{left}.{right}" for left, right in _DOTTED_RE.findall(snippet)}
                if "import" in snippet:
                    _, imp_dotted = _extract_imports(snippet)
                    dotted_pairs.update(imp_dotted)

                for target in targets:
                    for tok in idents:
                        helper_ident_targets[tok].add(target)
                    for short_tok in short_calls:
                        helper_short_call_targets[short_tok].add(target)
                    for pair in dotted_pairs:
                        helper_dotted_targets[pair].add(target)

        return cls(
            test_files=tuple(rel for rel, _ in test_files_list),
            ident_to_tests=dict(ident_to_tests),
            short_call_to_tests=dict(short_call_to_tests),
            dotted_to_tests=dict(dotted_to_tests),
            module_import_to_tests=dict(module_import_to_tests),
            test_contents=test_contents,
            helper_ident_targets=dict(helper_ident_targets),
            helper_short_call_targets=dict(helper_short_call_targets),
            helper_dotted_targets=dict(helper_dotted_targets),
            helper_files=tuple(rel for rel, _ in helper_files_list),
            broken_helpers=tuple(broken_helpers),
        )

    def _direct_tests_for_symbol(self, sym: str) -> set[str]:
        if "." in sym:
            parts = sym.split(".")
            if len(parts) == 2:
                return set(self.dotted_to_tests.get(sym, ()))
            tail_pair = f"{parts[-2]}.{parts[-1]}"
            candidates = self.dotted_to_tests.get(tail_pair, set())
            if not candidates:
                return set()
            exact_pat = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(sym)}(?![A-Za-z0-9_])")
            return {t for t in candidates if exact_pat.search(self.test_contents.get(t, "")) is not None}
        if len(sym) >= 4:
            return set(self.ident_to_tests.get(sym, ()))
        return set(self.short_call_to_tests.get(sym, ()))

    def _helper_targets_for_symbol(self, sym: str) -> set[_HelperTarget]:
        if "." in sym:
            parts = sym.split(".")
            key = sym if len(parts) == 2 else f"{parts[-2]}.{parts[-1]}"
            return set(self.helper_dotted_targets.get(key, ()))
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
        norm_rel = normalize_posix_rel(rel)
        if (target_root / norm_rel).is_file():
            reasons_map[norm_rel].add("always_run")
        else:
            missing_always_run.append(norm_rel)
            full_suite = True

    helper_set = set(idx.helper_files)

    for raw_path, (old_src, new_src) in sorted(file_diffs.items()):
        rel = normalize_posix_rel(raw_path)

        if matches_any_glob(rel, cfg.full_suite_trigger_globs):
            full_suite = True
            all_changed_symbols.add("*")
            continue

        if matches_any_glob(rel, cfg.test_globs):
            if new_src is not None and (target_root / rel).is_file():
                reasons_map[rel].add("test_modified")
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
        if (target_root / test_file).is_file():
            existing_reasons[test_file] = tuple(sorted(reasons_map[test_file]))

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
        norm_rel = normalize_posix_rel(rel)
        if (target_root / norm_rel).is_file():
            reasons_map[norm_rel].add("always_run")
        else:
            missing_always_run.append(norm_rel)
            full_suite = True

    if full_suite:
        for test_file in index.test_files:
            reasons_map[test_file].add("*")
    else:
        for sym in symbols:
            for test_file in index.resolve_symbol(sym):
                reasons_map[test_file].add(sym)

    existing_reasons = {
        tf: tuple(sorted(reasons))
        for tf, reasons in sorted(reasons_map.items())
        if (target_root / tf).is_file()
    }
    return SelectionPlan(
        selected=tuple(existing_reasons.keys()),
        reasons=existing_reasons,
        changed_files=(),
        changed_symbols=tuple(sorted(set(symbols) | ({"*"} if full_suite else set()))),
        full_suite_triggered=full_suite,
        missing_always_run=tuple(missing_always_run),
    )
