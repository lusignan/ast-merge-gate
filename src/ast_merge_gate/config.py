"""Configuration schema, globstar compiler, and stdlib TOML/JSON loader for ast-merge-gate."""
from __future__ import annotations

import configparser
import contextlib
import functools
import json
import posixpath
import re
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

DEFAULT_SOURCE_GLOBS: tuple[str, ...] = ("src/**/*.py",)
DEFAULT_TEST_GLOBS: tuple[str, ...] = (
    "**/tests/**/test_*.py",
    "**/tests/**/*_test.py",
    "**/test_*.py",
    "**/*_test.py",
)
DEFAULT_PYTEST_PYTHON_FILES: tuple[str, ...] = ("test_*.py", "*_test.py")
DEFAULT_FULL_SUITE_TRIGGER_GLOBS: tuple[str, ...] = (
    "pyproject.toml",
    "pytest.ini",
    "setup.cfg",
    "conftest.py",
)
DEFAULT_IGNORE_SYMLINK_EXCLUDES: tuple[str, ...] = (
    ".git",
    ".venv",
    "venv",
    ".claude",
    ".agents/state",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
)
DEFAULT_TEST_ENV: dict[str, str] = {
    "PYTHONHASHSEED": "0",
    "OMP_NUM_THREADS": "1",
    "OPENBLAS_NUM_THREADS": "1",
    "MKL_NUM_THREADS": "1",
    "BLIS_NUM_THREADS": "1",
    "VECLIB_MAXIMUM_THREADS": "1",
    "NUMEXPR_NUM_THREADS": "1",
    "RAYON_NUM_THREADS": "1",
    "POLARS_MAX_THREADS": "1",
}


@dataclass(frozen=True)
class RuledFailingEntry:
    """Time-bounded exemption for a known failing test node ID."""

    reason: str
    expires_on: str


@dataclass(frozen=True)
class MergeGateConfig:
    """Resolved merge-gate configuration for a repository."""

    source_globs: tuple[str, ...] = DEFAULT_SOURCE_GLOBS
    test_globs: tuple[str, ...] = DEFAULT_TEST_GLOBS
    full_suite_trigger_globs: tuple[str, ...] = DEFAULT_FULL_SUITE_TRIGGER_GLOBS
    always_run: tuple[str, ...] = ()
    active_driver_patterns: tuple[str, ...] = ()
    min_free_ram_gb: float = 2.0
    max_parallel_files: int = 1
    per_file_timeout_seconds: int = 300
    fail_on_new_skips: bool = True
    fail_on_test_exploits: bool = True
    max_loc_delta: int | None = None
    discount_base_failures: bool = False
    ignore_symlink_excludes: tuple[str, ...] = DEFAULT_IGNORE_SYMLINK_EXCLUDES
    test_env: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_TEST_ENV))
    receipt_path: str = ".agents/state/merge_gate_receipt.json"
    ruled_failing: dict[str, RuledFailingEntry] = field(default_factory=dict)
    enforce_hook_before_merge: bool = False
    source_globs_explicit: bool = False
    test_globs_explicit: bool = False
    pythonpaths: tuple[str, ...] = ()


def normalize_posix_rel(path_str: str) -> str:
    """Canonicalize a path string to POSIX form via ``posixpath.normpath``."""
    raw = path_str.strip().replace("\\", "/")
    if not raw:
        return ""
    norm = posixpath.normpath(raw)
    if norm == ".":
        return ""
    return norm


def is_contained_relative_posix(path_str: str) -> bool:
    """Return True when ``path_str`` normalizes to a non-empty relative path without parent escape."""
    raw = path_str.strip()
    if not raw or "\x00" in raw:
        return False
    if Path(raw).is_absolute():
        return False
    norm = normalize_posix_rel(raw)
    if not norm or norm == ".." or norm.startswith(("/", "../")):
        return False
    win = PureWindowsPath(norm)
    return not win.is_absolute() and not win.drive


def resolve_contained_path(root: Path, rel_path: str) -> tuple[str, Path] | None:
    """Canonicalize ``rel_path`` and verify the resolved target stays strictly inside ``root``.

    Returns ``(canonical_posix_rel, resolved_target)`` or ``None`` if ``rel_path`` is empty,
    absolute, traverses above ``root``, or resolves outside ``root.resolve()`` (including via
    symlinks).
    """
    if not is_contained_relative_posix(rel_path):
        return None
    norm = normalize_posix_rel(rel_path)
    resolved_root = root.resolve()
    try:
        resolved_target = (resolved_root / norm).resolve()
        resolved_target.relative_to(resolved_root)
    except (OSError, ValueError):
        return None
    if resolved_target == resolved_root:
        return None
    return norm, resolved_target


@functools.lru_cache(maxsize=512)
def compile_glob(pattern: str) -> re.Pattern[str]:
    """Compile a POSIX globstar pattern to an anchored regular expression.

    Unlike ``fnmatch`` or ``PurePosixPath.match``, ``/**/`` matches zero or
    more intermediate directories so ``tests/**/test_*.py`` matches both
    ``tests/test_foo.py`` and ``tests/sub/pkg/test_foo.py``.
    """
    pat = normalize_posix_rel(pattern)
    parts: list[str] = ["^"]
    i = 0
    n = len(pat)
    while i < n:
        if i == 0 and pat.startswith("**/"):
            parts.append("(?:.+/)?")
            i += 3
        elif pat[i : i + 4] == "/**/":
            parts.append("(?:/|/.+/)")
            i += 4
        elif pat[i:] == "/**":
            parts.append("(?:/.*)?")
            i += 3
        elif pat[i : i + 2] == "**":
            parts.append(".*")
            i += 2
        elif pat[i] == "*":
            parts.append("[^/]*")
            i += 1
        elif pat[i] == "?":
            parts.append("[^/]")
            i += 1
        elif pat[i] == "[":
            close = pat.find("]", i + 1)
            if close == -1:
                parts.append(re.escape("["))
                i += 1
            else:
                inner = pat[i + 1 : close]
                if inner.startswith("!"):
                    inner = "^" + inner[1:]
                elif inner.startswith("^"):
                    inner = "\\" + inner
                parts.append(f"[{inner}]")
                i = close + 1
        else:
            parts.append(re.escape(pat[i]))
            i += 1
    parts.append("$")
    return re.compile("".join(parts))


def matches_any_glob(rel_posix: str, globs: Sequence[str]) -> bool:
    """Return True when ``rel_posix`` matches any globstar pattern in ``globs``."""
    norm = normalize_posix_rel(rel_posix)
    return any(compile_glob(pattern).match(norm) is not None for pattern in globs)


def is_source_file(rel_posix: str, cfg: MergeGateConfig, repo_root: Path) -> bool:
    """Return True when ``rel_posix`` is a Python source module for AST diffing."""
    norm = normalize_posix_rel(rel_posix)
    if not is_contained_relative_posix(norm) or not norm.endswith(".py"):
        return False
    if matches_any_glob(norm, cfg.test_globs):
        return False
    if PurePosixPath(norm).name == "conftest.py":
        return False
    if norm.startswith("tests/") or "/tests/" in norm:
        return False
    if cfg.source_globs_explicit or (repo_root / "src").is_dir():
        return matches_any_glob(norm, cfg.source_globs)
    return True


def _strip_toml_comment(line: str) -> str:
    """Strip an unquoted ``# ...`` comment from a TOML line."""
    in_double = False
    in_single = False
    escaped = False
    for idx, ch in enumerate(line):
        if in_double:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
        elif in_single:
            if ch == "'":
                in_single = False
        else:
            if ch == '"':
                in_double = True
            elif ch == "'":
                in_single = True
            elif ch == "#":
                return line[:idx]
    return line


def _split_toml_key_path(raw_key: str) -> list[str]:
    """Split a TOML dotted key path while respecting single- and double-quoted segments."""
    segments: list[str] = []
    i = 0
    n = len(raw_key)
    while i < n:
        while i < n and raw_key[i] in " \t":
            i += 1
        if i >= n:
            break
        if raw_key[i] == '"':
            end = i + 1
            chars: list[str] = []
            while end < n:
                ch = raw_key[end]
                if ch == "\\" and end + 1 < n:
                    nxt = raw_key[end + 1]
                    chars.append(_decode_basic_escape(nxt))
                    end += 2
                    continue
                if ch == '"':
                    end += 1
                    break
                chars.append(ch)
                end += 1
            segments.append("".join(chars))
            i = end
        elif raw_key[i] == "'":
            end = raw_key.find("'", i + 1)
            if end == -1:
                segments.append(raw_key[i + 1 :])
                break
            segments.append(raw_key[i + 1 : end])
            i = end + 1
        else:
            start = i
            while i < n and raw_key[i] not in ". \t":
                i += 1
            seg = raw_key[start:i].strip()
            if seg:
                segments.append(seg)
        while i < n and raw_key[i] in " \t":
            i += 1
        if i < n and raw_key[i] == ".":
            i += 1
    return segments


def _decode_basic_escape(ch: str) -> str:
    mapping = {
        '"': '"',
        "\\": "\\",
        "n": "\n",
        "r": "\r",
        "t": "\t",
        "b": "\b",
        "f": "\f",
    }
    return mapping.get(ch, ch)


def _find_top_level_equals(line: str) -> int:
    """Find the first ``=`` outside quoted strings."""
    in_double = False
    in_single = False
    escaped = False
    for idx, ch in enumerate(line):
        if in_double:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
        elif in_single:
            if ch == "'":
                in_single = False
        else:
            if ch == '"':
                in_double = True
            elif ch == "'":
                in_single = True
            elif ch == "=":
                return idx
    return -1


def _split_top_level_items(inner: str) -> list[str]:
    """Split comma-separated TOML array/inline-table items outside quotes and nesting."""
    items: list[str] = []
    buf: list[str] = []
    depth_sq = 0
    depth_curly = 0
    in_double = False
    in_single = False
    escaped = False

    for ch in inner:
        if in_double:
            buf.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
            continue
        if in_single:
            buf.append(ch)
            if ch == "'":
                in_single = False
            continue
        if ch == '"':
            in_double = True
            buf.append(ch)
        elif ch == "'":
            in_single = True
            buf.append(ch)
        elif ch == "[":
            depth_sq += 1
            buf.append(ch)
        elif ch == "]":
            depth_sq = max(0, depth_sq - 1)
            buf.append(ch)
        elif ch == "{":
            depth_curly += 1
            buf.append(ch)
        elif ch == "}":
            depth_curly = max(0, depth_curly - 1)
            buf.append(ch)
        elif ch == "," and depth_sq == 0 and depth_curly == 0:
            item = "".join(buf).strip()
            if item:
                items.append(item)
            buf = []
        else:
            buf.append(ch)

    tail = "".join(buf).strip()
    if tail:
        items.append(tail)
    return items


def _unbalanced_delimiters(text: str) -> bool:
    """Return True if ``text`` has unclosed ``[``, ``{``, or triple-quoted strings."""
    depth_sq = 0
    depth_curly = 0
    in_double = False
    in_single = False
    in_triple_double = False
    in_triple_single = False
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if in_triple_double:
            if text[i : i + 3] == '"""':
                in_triple_double = False
                i += 3
                continue
            if ch == "\\":
                i += 2
                continue
            i += 1
            continue
        if in_triple_single:
            if text[i : i + 3] == "'''":
                in_triple_single = False
                i += 3
                continue
            i += 1
            continue
        if in_double:
            if ch == "\\":
                i += 2
                continue
            if ch == '"':
                in_double = False
            i += 1
            continue
        if in_single:
            if ch == "'":
                in_single = False
            i += 1
            continue
        if text[i : i + 3] == '"""':
            in_triple_double = True
            i += 3
            continue
        if text[i : i + 3] == "'''":
            in_triple_single = True
            i += 3
            continue
        if ch == '"':
            in_double = True
        elif ch == "'":
            in_single = True
        elif ch == "[":
            depth_sq += 1
        elif ch == "]":
            depth_sq = max(0, depth_sq - 1)
        elif ch == "{":
            depth_curly += 1
        elif ch == "}":
            depth_curly = max(0, depth_curly - 1)
        i += 1
    return depth_sq > 0 or depth_curly > 0 or in_triple_double or in_triple_single


def _parse_toml_string(raw: str) -> str:
    """Decode a TOML basic, literal, or multi-line string."""
    if raw.startswith('"""') and raw.endswith('"""') and len(raw) >= 6:
        inner = raw[3:-3]
        if inner.startswith("\n"):
            inner = inner[1:]
        return _unescape_basic_string(inner)
    if raw.startswith("'''") and raw.endswith("'''") and len(raw) >= 6:
        inner = raw[3:-3]
        if inner.startswith("\n"):
            inner = inner[1:]
        return inner
    if raw.startswith('"') and raw.endswith('"') and len(raw) >= 2:
        return _unescape_basic_string(raw[1:-1])
    if raw.startswith("'") and raw.endswith("'") and len(raw) >= 2:
        return raw[1:-1]
    return raw


def _unescape_basic_string(inner: str) -> str:
    out: list[str] = []
    i = 0
    n = len(inner)
    while i < n:
        ch = inner[i]
        if ch == "\\" and i + 1 < n:
            out.append(_decode_basic_escape(inner[i + 1]))
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _parse_toml_value(raw: str) -> Any:
    """Parse a TOML value literal (string, bool, number, array, or inline table)."""
    val = raw.strip()
    if not val:
        return ""
    if (
        (val.startswith('"""') and val.endswith('"""'))
        or (val.startswith("'''") and val.endswith("'''"))
        or (val.startswith('"') and val.endswith('"'))
        or (val.startswith("'") and val.endswith("'"))
    ):
        return _parse_toml_string(val)
    if val == "true":
        return True
    if val == "false":
        return False
    if val.startswith("[") and val.endswith("]"):
        inner = val[1:-1]
        return [_parse_toml_value(item) for item in _split_top_level_items(inner)]
    if val.startswith("{") and val.endswith("}"):
        inner = val[1:-1]
        table: dict[str, Any] = {}
        for item in _split_top_level_items(inner):
            eq_idx = _find_top_level_equals(item)
            if eq_idx == -1:
                continue
            k_parts = _split_toml_key_path(item[:eq_idx].strip())
            v = _parse_toml_value(item[eq_idx + 1 :])
            _set_nested(table, k_parts, v)
        return table
    num_clean = val.replace("_", "")
    try:
        if any(c in num_clean for c in (".", "e", "E")):
            return float(num_clean)
        return int(num_clean, 0)
    except ValueError:
        return val


def _ensure_table(root: dict[str, Any], key_path: list[str]) -> dict[str, Any]:
    curr = root
    for seg in key_path:
        existing = curr.get(seg)
        if not isinstance(existing, dict):
            existing = {}
            curr[seg] = existing
        curr = existing
    return curr


def _set_nested(target: dict[str, Any], key_path: list[str], value: Any) -> None:
    if not key_path:
        return
    curr = target
    for seg in key_path[:-1]:
        existing = curr.get(seg)
        if not isinstance(existing, dict):
            existing = {}
            curr[seg] = existing
        curr = existing
    curr[key_path[-1]] = value


def parse_pyproject_toml_fallback(text: str) -> dict[str, Any]:
    """Pure-stdlib TOML parser fallback for Python 3.9/3.10 ``pyproject.toml`` files.

    Supports nested and quoted table headers such as
    ``[tool.ast-merge-gate.ruled_failing."tests/test_legacy.py::test_known_issue"]``,
    single/multi-line arrays, inline tables, comments, strings, numbers, and booleans.
    """
    root: dict[str, Any] = {}
    current_table: dict[str, Any] = root
    lines = text.splitlines()
    i = 0
    n = len(lines)

    while i < n:
        stripped = _strip_toml_comment(lines[i]).strip()
        i += 1
        if not stripped:
            continue

        if stripped.startswith("[[") and stripped.endswith("]]"):
            header = stripped[2:-2].strip()
            path = _split_toml_key_path(header)
            if not path:
                continue
            parent = _ensure_table(root, path[:-1])
            arr = parent.get(path[-1])
            if not isinstance(arr, list):
                arr = []
                parent[path[-1]] = arr
            entry: dict[str, Any] = {}
            arr.append(entry)
            current_table = entry
            continue

        if stripped.startswith("[") and stripped.endswith("]"):
            header = stripped[1:-1].strip()
            path = _split_toml_key_path(header)
            current_table = _ensure_table(root, path)
            continue

        eq_idx = _find_top_level_equals(stripped)
        if eq_idx == -1:
            continue

        raw_key = stripped[:eq_idx].strip()
        raw_val = stripped[eq_idx + 1 :].strip()

        while _unbalanced_delimiters(raw_val) and i < n:
            next_chunk = _strip_toml_comment(lines[i]).strip()
            i += 1
            if next_chunk:
                raw_val = f"{raw_val}\n{next_chunk}"

        key_path = _split_toml_key_path(raw_key)
        value = _parse_toml_value(raw_val)
        _set_nested(current_table, key_path, value)

    return root


def _parse_pyproject_data(pyproject_path: Path) -> dict[str, Any]:
    if not pyproject_path.is_file():
        return {}
    try:
        text = pyproject_path.read_text(encoding="utf-8")
    except OSError:
        return {}
    if sys.version_info >= (3, 11):
        import tomllib

        try:
            parsed = tomllib.loads(text)
        except tomllib.TOMLDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return parse_pyproject_toml_fallback(text)


def _load_pyproject_section(pyproject_path: Path) -> dict[str, Any]:
    data = _parse_pyproject_data(pyproject_path)
    tool = data.get("tool")
    if not isinstance(tool, dict):
        return {}
    section = tool.get("ast-merge-gate")
    if isinstance(section, dict):
        return section
    alt = tool.get("ast_merge_gate")
    return alt if isinstance(alt, dict) else {}


def _coerce_pytest_tokens(raw: Any) -> tuple[str, ...]:
    """Normalize a pytest INI/TOML list or whitespace-delimited string into tokens."""
    tokens: list[str] = []
    if isinstance(raw, str):
        tokens.extend(tok for tok in raw.split() if tok.strip())
    elif isinstance(raw, (list, tuple)):
        for item in raw:
            if isinstance(item, str) and item.strip():
                tokens.append(item.strip())
    return tuple(dict.fromkeys(tokens))


def _load_pytest_ini_options(repo_root: Path) -> dict[str, tuple[str, ...]]:
    """Read pytest ``testpaths``, ``python_files``, and ``pythonpath`` with standard precedence.

    Precedence matches pytest: ``pytest.ini`` > ``pyproject.toml`` (``[tool.pytest.ini_options]``)
    > ``setup.cfg`` (``[tool:pytest]``).
    """
    ini_path = repo_root / "pytest.ini"
    if ini_path.is_file():
        parser = configparser.ConfigParser(interpolation=None)
        try:
            parser.read(ini_path, encoding="utf-8")
        except (configparser.Error, OSError):
            pass
        else:
            if parser.has_section("pytest"):
                out: dict[str, tuple[str, ...]] = {}
                for key in ("testpaths", "python_files", "pythonpath"):
                    if parser.has_option("pytest", key):
                        vals = _coerce_pytest_tokens(parser.get("pytest", key))
                        if vals:
                            out[key] = vals
                return out

    pyproject_data = _parse_pyproject_data(repo_root / "pyproject.toml")
    tool = pyproject_data.get("tool")
    if isinstance(tool, dict):
        pytest_tbl = tool.get("pytest")
        ini_opts: dict[str, Any] | None = None
        if isinstance(pytest_tbl, dict):
            nested = pytest_tbl.get("ini_options")
            if isinstance(nested, dict):
                ini_opts = nested
            elif any(k in pytest_tbl for k in ("testpaths", "python_files", "pythonpath")):
                ini_opts = pytest_tbl
        if ini_opts is not None:
            out = {}
            for key in ("testpaths", "python_files", "pythonpath"):
                if key in ini_opts:
                    vals = _coerce_pytest_tokens(ini_opts[key])
                    if vals:
                        out[key] = vals
            return out

    setup_cfg_path = repo_root / "setup.cfg"
    if setup_cfg_path.is_file():
        parser = configparser.ConfigParser(interpolation=None)
        try:
            parser.read(setup_cfg_path, encoding="utf-8")
        except (configparser.Error, OSError):
            pass
        else:
            if parser.has_section("tool:pytest"):
                out = {}
                for key in ("testpaths", "python_files", "pythonpath"):
                    if parser.has_option("tool:pytest", key):
                        vals = _coerce_pytest_tokens(parser.get("tool:pytest", key))
                        if vals:
                            out[key] = vals
                return out

    return {}


def _derive_pytest_test_globs(pytest_opts: Mapping[str, tuple[str, ...]]) -> tuple[str, ...] | None:
    """Compile pytest ``testpaths`` and ``python_files`` into POSIX globstar test patterns."""
    raw_testpaths = pytest_opts.get("testpaths", ())
    raw_python_files = pytest_opts.get("python_files", ())
    if not raw_testpaths and not raw_python_files:
        return None

    file_patterns: list[str] = []
    for raw_pf in raw_python_files or DEFAULT_PYTEST_PYTHON_FILES:
        pf = normalize_posix_rel(raw_pf)
        if not pf or pf == ".." or pf.startswith(("/", "../")):
            continue
        file_patterns.append(pf)
    if not file_patterns:
        file_patterns = list(DEFAULT_PYTEST_PYTHON_FILES)

    globs: list[str] = []
    if raw_testpaths:
        for raw_tp in raw_testpaths:
            tp = normalize_posix_rel(raw_tp)
            if tp == ".." or tp.startswith(("/", "../")):
                continue
            if tp.endswith(".py"):
                globs.append(tp)
                continue
            for pf in file_patterns:
                if not tp:
                    globs.append(pf if "/" in pf else f"**/{pf}")
                elif "/" in pf:
                    globs.append(f"{tp}/{pf}")
                else:
                    globs.append(f"{tp}/**/{pf}")
    else:
        for pf in file_patterns:
            globs.append(pf if "/" in pf else f"**/{pf}")

    deduped = tuple(dict.fromkeys(globs))
    return deduped if deduped else None


def _overlay_pytest_layer(state: dict[str, Any], pytest_opts: Mapping[str, tuple[str, ...]]) -> None:
    if not pytest_opts:
        return
    derived = _derive_pytest_test_globs(pytest_opts)
    if derived is not None and not state["test_globs_explicit"]:
        state["test_globs"] = derived
    raw_pythonpath = pytest_opts.get("pythonpath", ())
    if raw_pythonpath:
        cleaned = tuple(
            p
            for p in (normalize_posix_rel(item) for item in raw_pythonpath)
            if p and is_contained_relative_posix(p)
        )
        if cleaned:
            state["pythonpaths"] = cleaned


def _load_json_config(json_path: Path) -> dict[str, Any]:
    if not json_path.is_file():
        return {}
    raw = json.loads(json_path.read_text(encoding="utf-8"))
    return raw if isinstance(raw, dict) else {}


def _resolve_main_repo_root(repo_root: Path) -> Path | None:
    """When ``repo_root`` is a linked git worktree, return the main repository root."""
    git_marker = repo_root / ".git"
    if not git_marker.is_file():
        return None
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "--git-common-dir"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0:
        return None
    common_raw = proc.stdout.strip()
    if not common_raw:
        return None
    common_path = Path(common_raw)
    if not common_path.is_absolute():
        common_path = (repo_root / common_path).resolve()
    else:
        common_path = common_path.resolve()
    if common_path.name == ".git":
        main_root = common_path.parent.resolve()
        if main_root != repo_root.resolve():
            return main_root
    return None


def _as_str_tuple(value: Any, default: tuple[str, ...]) -> tuple[str, ...]:
    if isinstance(value, (list, tuple)):
        return tuple(str(v) for v in value if isinstance(v, str) and v.strip())
    return default


def _overlay_layer(state: dict[str, Any], layer: Mapping[str, Any]) -> None:
    if not layer:
        return
    if "source_globs" in layer:
        state["source_globs"] = _as_str_tuple(layer["source_globs"], state["source_globs"])
        state["source_globs_explicit"] = True
    if "test_globs" in layer:
        state["test_globs"] = _as_str_tuple(layer["test_globs"], state["test_globs"])
        state["test_globs_explicit"] = True
    if "full_suite_trigger_globs" in layer:
        state["full_suite_trigger_globs"] = _as_str_tuple(
            layer["full_suite_trigger_globs"],
            state["full_suite_trigger_globs"],
        )
    if "always_run" in layer:
        state["always_run"] = tuple(
            normalize_posix_rel(p) for p in _as_str_tuple(layer["always_run"], ())
        )
    if "active_driver_patterns" in layer:
        state["active_driver_patterns"] = _as_str_tuple(
            layer["active_driver_patterns"],
            state["active_driver_patterns"],
        )
    if "min_free_ram_gb" in layer:
        with contextlib.suppress(TypeError, ValueError):
            state["min_free_ram_gb"] = max(0.0, float(layer["min_free_ram_gb"]))
    if "max_parallel_files" in layer:
        with contextlib.suppress(TypeError, ValueError):
            state["max_parallel_files"] = max(1, int(layer["max_parallel_files"]))
    if "per_file_timeout_seconds" in layer:
        with contextlib.suppress(TypeError, ValueError):
            state["per_file_timeout_seconds"] = max(1, int(layer["per_file_timeout_seconds"]))
    if "fail_on_new_skips" in layer and isinstance(layer["fail_on_new_skips"], bool):
        state["fail_on_new_skips"] = layer["fail_on_new_skips"]
    if "fail_on_test_exploits" in layer and isinstance(layer["fail_on_test_exploits"], bool):
        state["fail_on_test_exploits"] = layer["fail_on_test_exploits"]
    if "max_loc_delta" in layer:
        raw_loc = layer["max_loc_delta"]
        if raw_loc is None:
            state["max_loc_delta"] = None
        elif not isinstance(raw_loc, bool):
            with contextlib.suppress(TypeError, ValueError):
                state["max_loc_delta"] = int(raw_loc)
    if "discount_base_failures" in layer and isinstance(layer["discount_base_failures"], bool):
        state["discount_base_failures"] = layer["discount_base_failures"]
    if "ignore_symlink_excludes" in layer:
        state["ignore_symlink_excludes"] = _as_str_tuple(
            layer["ignore_symlink_excludes"],
            state["ignore_symlink_excludes"],
        )
    if "test_env" in layer and isinstance(layer["test_env"], Mapping):
        merged_env = dict(state["test_env"])
        for k, v in layer["test_env"].items():
            if isinstance(k, str):
                merged_env[k] = str(v)
        state["test_env"] = merged_env
    if "receipt_path" in layer and isinstance(layer["receipt_path"], str) and layer["receipt_path"].strip():
        state["receipt_path"] = normalize_posix_rel(layer["receipt_path"])
    if "enforce_hook_before_merge" in layer and isinstance(layer["enforce_hook_before_merge"], bool):
        state["enforce_hook_before_merge"] = layer["enforce_hook_before_merge"]
    if "ruled_failing" in layer and isinstance(layer["ruled_failing"], Mapping):
        merged_ruled: dict[str, RuledFailingEntry] = dict(state["ruled_failing"])
        for node_id, raw_entry in layer["ruled_failing"].items():
            if not isinstance(node_id, str) or not isinstance(raw_entry, Mapping):
                continue
            reason = str(raw_entry.get("reason", ""))
            expires_on = str(raw_entry.get("expires_on", ""))
            merged_ruled[node_id] = RuledFailingEntry(reason=reason, expires_on=expires_on)
        state["ruled_failing"] = merged_ruled


def load_config(repo_root: Path) -> MergeGateConfig:
    """Load merged configuration for ``repo_root`` without walking above the repo."""
    root = repo_root.resolve()
    state: dict[str, Any] = {
        "source_globs": DEFAULT_SOURCE_GLOBS,
        "test_globs": DEFAULT_TEST_GLOBS,
        "full_suite_trigger_globs": DEFAULT_FULL_SUITE_TRIGGER_GLOBS,
        "always_run": (),
        "active_driver_patterns": (),
        "min_free_ram_gb": 2.0,
        "max_parallel_files": 1,
        "per_file_timeout_seconds": 300,
        "fail_on_new_skips": True,
        "fail_on_test_exploits": True,
        "max_loc_delta": None,
        "discount_base_failures": False,
        "ignore_symlink_excludes": DEFAULT_IGNORE_SYMLINK_EXCLUDES,
        "test_env": dict(DEFAULT_TEST_ENV),
        "receipt_path": ".agents/state/merge_gate_receipt.json",
        "ruled_failing": {},
        "enforce_hook_before_merge": False,
        "source_globs_explicit": False,
        "test_globs_explicit": False,
        "pythonpaths": (),
    }

    main_root = _resolve_main_repo_root(root)
    if main_root is not None:
        _overlay_pytest_layer(state, _load_pytest_ini_options(main_root))
    _overlay_pytest_layer(state, _load_pytest_ini_options(root))

    if main_root is not None:
        _overlay_layer(state, _load_pyproject_section(main_root / "pyproject.toml"))
        _overlay_layer(state, _load_json_config(main_root / ".agents" / "merge-gate.json"))

    _overlay_layer(state, _load_pyproject_section(root / "pyproject.toml"))
    _overlay_layer(state, _load_json_config(root / ".agents" / "merge-gate.json"))

    return MergeGateConfig(
        source_globs=state["source_globs"],
        test_globs=state["test_globs"],
        full_suite_trigger_globs=state["full_suite_trigger_globs"],
        always_run=state["always_run"],
        active_driver_patterns=state["active_driver_patterns"],
        min_free_ram_gb=state["min_free_ram_gb"],
        max_parallel_files=state["max_parallel_files"],
        per_file_timeout_seconds=state["per_file_timeout_seconds"],
        fail_on_new_skips=state["fail_on_new_skips"],
        fail_on_test_exploits=state["fail_on_test_exploits"],
        max_loc_delta=state["max_loc_delta"],
        discount_base_failures=state["discount_base_failures"],
        ignore_symlink_excludes=state["ignore_symlink_excludes"],
        test_env=state["test_env"],
        receipt_path=state["receipt_path"],
        ruled_failing=state["ruled_failing"],
        enforce_hook_before_merge=state["enforce_hook_before_merge"],
        source_globs_explicit=state["source_globs_explicit"],
        test_globs_explicit=state["test_globs_explicit"],
        pythonpaths=state["pythonpaths"],
    )
