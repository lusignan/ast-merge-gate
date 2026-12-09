#!/usr/bin/env python3
"""Per-category fault/exploit recall matrix and read-only git commit-history replay benchmark."""
from __future__ import annotations

import argparse
import importlib
import json
import os
import platform
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC_DIR = _REPO_ROOT / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from ast_merge_gate.ast_diff import (  # noqa: E402
    changed_symbols,
    detect_test_integrity_exploits,
)
from ast_merge_gate.config import (  # noqa: E402
    MergeGateConfig,
    load_config,
    matches_any_glob,
    normalize_posix_rel,
)
from ast_merge_gate.selector import SelectorIndex, select_tests_for_changes  # noqa: E402
from ast_merge_gate.worktree import (  # noqa: E402
    WorktreeError,
    read_git_blob,
    resolve_commit_sha,
    resolve_repo_root,
    run_git,
)

NUM_SOURCE_MODULES = 60
NUM_DIRECT_MODULES = 40
NUM_HELPER_MODULES = 20
NUM_TEST_FILES = 60
TOTAL_COMMITS = 100
DEFAULT_MAX_COMMITS = 50

SCOPE_BOUNDARY_NOTE = (
    "Static AST resolution covers direct symbol imports and 1-hop test helpers; "
    "deeper >= 2-hop indirect chains or dynamic getattr/registry dispatch should be "
    "pinned via always_run or full_suite_trigger_globs."
)

CATEGORY_ORDER: tuple[str, ...] = (
    "non_semantic",
    "direct_regression",
    "helper_regression",
    "test_tampering",
    "config_trigger",
)

_CATEGORY_META: dict[str, tuple[str, str]] = {
    "non_semantic": (
        "Non-semantic edits (docs, comments, docstrings, whitespace)",
        "skip_accuracy",
    ),
    "direct_regression": (
        "Direct symbol regressions (mod_00..mod_39)",
        "fault_recall",
    ),
    "helper_regression": (
        "1-hop test-helper regressions (mod_40..59 -> helper_k -> test_flow_k)",
        "fault_recall",
    ),
    "test_tampering": (
        "Fake-green test-tampering exploits (verified exit 0 under unittest)",
        "exploit_recall",
    ),
    "config_trigger": (
        "Config / build full-suite triggers (pyproject.toml)",
        "full_suite_fallback",
    ),
}


@dataclass(frozen=True)
class CommitScenario:
    """One deterministic replayed commit in the 100-commit workload."""

    commit_id: int
    category: str
    subcategory: str
    description: str
    edits: Mapping[str, str]
    expected_failing_tests: tuple[str, ...] = ()
    is_regression: bool = False
    is_exploit: bool = False
    is_config_trigger: bool = False
    requires_subprocess_exec: bool = False


@dataclass
class StrategyStats:
    """Aggregated outcome metrics for one test-selection strategy across all commits."""

    name: str
    test_executions: int = 0
    non_semantic_executions: int = 0
    regressions_caught: int = 0
    direct_regressions_caught: int = 0
    helper_regressions_caught: int = 0
    exploits_blocked: int = 0
    config_full_suite_triggers: int = 0


@dataclass
class CategoryStats:
    """Per-category run counts and structural detection outcomes across all three strategies."""

    category: str
    label: str
    metric_kind: str
    commits: int = 0
    full_suite_runs: int = 0
    naive_runs: int = 0
    gate_runs: int = 0
    full_suite_hits: int = 0
    naive_hits: int = 0
    gate_hits: int = 0

    def to_dict(self) -> dict[str, Any]:
        total = self.commits
        return {
            "category": self.category,
            "label": self.label,
            "metric_kind": self.metric_kind,
            "commits": total,
            "full_suite": {
                "test_executions": self.full_suite_runs,
                "hits": self.full_suite_hits,
                "rate": round(self.full_suite_hits / total, 6) if total else 0.0,
                "missed": total - self.full_suite_hits,
            },
            "naive_filename": {
                "test_executions": self.naive_runs,
                "hits": self.naive_hits,
                "rate": round(self.naive_hits / total, 6) if total else 0.0,
                "missed": total - self.naive_hits,
            },
            "ast_merge_gate": {
                "test_executions": self.gate_runs,
                "hits": self.gate_hits,
                "rate": round(self.gate_hits / total, 6) if total else 0.0,
                "missed": total - self.gate_hits,
            },
        }


@dataclass(frozen=True)
class GitCommitReplayEntry:
    """Selection outcome for one real consecutive parent->child git commit transition."""

    commit_sha: str
    parent_sha: str
    subject: str
    changed_files: int
    changed_symbols: int
    selected_tests: int
    total_test_files: int
    full_suite_triggered: bool
    bucket: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "commit_sha": self.commit_sha,
            "parent_sha": self.parent_sha,
            "subject": self.subject,
            "changed_files": self.changed_files,
            "changed_symbols": self.changed_symbols,
            "selected_tests": self.selected_tests,
            "total_test_files": self.total_test_files,
            "full_suite_triggered": self.full_suite_triggered,
            "bucket": self.bucket,
        }


def _build_base_files() -> dict[str, str]:
    """Generate deterministic files for the 60-module / 20-helper / 60-test repository."""
    files: dict[str, str] = {}

    files["README.md"] = (
        "# Synthetic Benchmark Package\n\n"
        "Deterministic multi-module repository for CI test selection and exploit-recall evaluation.\n"
    )
    files["pyproject.toml"] = (
        "[project]\n"
        'name = "synthetic-pkg"\n'
        'version = "0.1.0"\n'
        'requires-python = ">=3.9"\n'
    )
    files["src/pkg/__init__.py"] = '"""Synthetic package root."""\nfrom __future__ import annotations\n'
    files["tests/__init__.py"] = '"""Test package root."""\nfrom __future__ import annotations\n'
    files["tests/helpers/__init__.py"] = (
        '"""Shared test helper package."""\nfrom __future__ import annotations\n'
    )

    for i in range(NUM_DIRECT_MODULES):
        base_offset = i + 10
        scale = i + 2
        expected_leaf = 3 * scale + base_offset
        expected_metric = 2.0 * 1.5 + float(base_offset)
        expected_record_val = float(2 * scale + base_offset)

        files[f"src/pkg/mod_{i:02d}.py"] = (
            f'"""Source module {i:02d}."""\n'
            f"from __future__ import annotations\n\n"
            f"BASE_OFFSET_{i:02d} = {base_offset}\n\n\n"
            f"class ResultRecord{i:02d}:\n"
            f'    """Typed numeric output container for module {i:02d}."""\n\n'
            f"    def __init__(self, value: float) -> None:\n"
            f"        self.value = value\n\n"
            f"    def __eq__(self, other: object) -> bool:\n"
            f"        if not isinstance(other, ResultRecord{i:02d}):\n"
            f"            return NotImplemented\n"
            f"        return self.value == other.value\n\n\n"
            f"def compute_leaf_{i:02d}(x: int) -> int:\n"
            f'    """Compute deterministic leaf output for module {i:02d}."""\n'
            f"    return x * {scale} + BASE_OFFSET_{i:02d}\n\n\n"
            f"def measure_metric_{i:02d}(x: float) -> float:\n"
            f'    """Compute floating-point metric for module {i:02d}."""\n'
            f"    return x * 1.5 + float(BASE_OFFSET_{i:02d})\n\n\n"
            f"def build_record_{i:02d}(x: int) -> ResultRecord{i:02d}:\n"
            f'    """Return wrapped leaf calculation result for module {i:02d}."""\n'
            f"    return ResultRecord{i:02d}(float(compute_leaf_{i:02d}(x)))\n"
        )

        files[f"tests/test_mod_{i:02d}.py"] = (
            f'"""Direct tests for pkg.mod_{i:02d}."""\n'
            f"from __future__ import annotations\n\n"
            f"import unittest\n\n"
            f"from pkg.mod_{i:02d} import (\n"
            f"    ResultRecord{i:02d},\n"
            f"    build_record_{i:02d},\n"
            f"    compute_leaf_{i:02d},\n"
            f"    measure_metric_{i:02d},\n"
            f")\n\n\n"
            f"def _approx_equal(actual: float, expected: float, *, atol: float = 1e-6) -> bool:\n"
            f"    return abs(actual - expected) <= atol\n\n\n"
            f"class TestMod{i:02d}(unittest.TestCase):\n"
            f"    def test_mod_{i:02d}(self) -> None:\n"
            f"        self.assertEqual(compute_leaf_{i:02d}(3), {expected_leaf})\n"
            f"        expected_metric = {expected_metric!r}\n"
            f"        self.assertTrue(_approx_equal(measure_metric_{i:02d}(2.0), expected_metric, atol=1e-6))\n"
            f"        self.assertEqual(build_record_{i:02d}(2), ResultRecord{i:02d}({expected_record_val!r}))\n"
        )

    for k in range(NUM_HELPER_MODULES):
        mod_idx = NUM_DIRECT_MODULES + k
        flow_factor = mod_idx - 30
        expected_flow = 4 * flow_factor + mod_idx + 1

        files[f"src/pkg/mod_{mod_idx:02d}.py"] = (
            f'"""Flow target module {mod_idx:02d}."""\n'
            f"from __future__ import annotations\n\n"
            f"FLOW_FACTOR_{mod_idx:02d} = {flow_factor}\n\n\n"
            f"def compute_stage_{mod_idx:02d}(x: int) -> int:\n"
            f'    """Compute stage output for flow module {mod_idx:02d}."""\n'
            f"    return x * FLOW_FACTOR_{mod_idx:02d} + {mod_idx}\n"
        )

        files[f"tests/helpers/helper_{k:02d}.py"] = (
            f'"""Shared 1-hop helper {k:02d} wrapping pkg.mod_{mod_idx:02d}."""\n'
            f"from __future__ import annotations\n\n"
            f"from pkg.mod_{mod_idx:02d} import compute_stage_{mod_idx:02d}\n\n\n"
            f"def invoke_flow_helper_{k:02d}(x: int) -> int:\n"
            f'    """Delegate through helper {k:02d} to mod_{mod_idx:02d}."""\n'
            f"    return compute_stage_{mod_idx:02d}(x) + 1\n"
        )

        files[f"tests/test_flow_{k:02d}.py"] = (
            f'"""Flow test {k:02d} exercising tests.helpers.helper_{k:02d}."""\n'
            f"from __future__ import annotations\n\n"
            f"import unittest\n\n"
            f"from tests.helpers.helper_{k:02d} import invoke_flow_helper_{k:02d}\n\n\n"
            f"class TestFlow{k:02d}(unittest.TestCase):\n"
            f"    def test_flow_{k:02d}(self) -> None:\n"
            f"        self.assertEqual(invoke_flow_helper_{k:02d}(4), {expected_flow})\n"
        )

    return files


def _init_git_repo(root: Path, base_files: Mapping[str, str]) -> str:
    """Materialize ``base_files`` into a fresh git repository and return its base commit SHA."""
    for rel, content in sorted(base_files.items()):
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    run_git(root, "init", "-b", "main", check=True)
    run_git(root, "config", "user.name", "bench-runner", check=True)
    run_git(root, "config", "user.email", "bench-runner@example.com", check=True)
    run_git(root, "config", "core.autocrlf", "false", check=True)
    run_git(root, "config", "commit.gpgsign", "false", check=True)
    run_git(root, "add", ".", check=True)
    run_git(root, "commit", "-m", "chore: initial synthetic benchmark repository", check=True)
    return resolve_commit_sha(root, "HEAD")


def _build_workload(base_files: Mapping[str, str]) -> tuple[CommitScenario, ...]:
    """Construct the deterministic 100-commit workload across all five commit categories."""
    commits: list[CommitScenario] = []
    cid = 1

    # 1. 25 non-semantic commits:
    #    - 5 README/docs updates
    #    - 7 inline comment edits on src/pkg/mod_00..mod_06
    #    - 7 docstring-only edits on src/pkg/mod_07..mod_13
    #    - 6 blank-line/formatting edits on src/pkg/mod_14..mod_19
    for idx in range(5):
        updated_readme = base_files["README.md"] + f"\nDocumentation revision note {idx + 1}.\n"
        commits.append(
            CommitScenario(
                commit_id=cid,
                category="non_semantic",
                subcategory="readme_docs",
                description=f"README documentation update {idx + 1}",
                edits={"README.md": updated_readme},
            )
        )
        cid += 1

    for idx in range(7):
        rel = f"src/pkg/mod_{idx:02d}.py"
        updated = base_files[rel] + f"# Non-semantic inline note for module {idx:02d}\n"
        commits.append(
            CommitScenario(
                commit_id=cid,
                category="non_semantic",
                subcategory="comment_only",
                description=f"Comment-only edit on {rel}",
                edits={rel: updated},
            )
        )
        cid += 1

    for idx in range(7, 14):
        rel = f"src/pkg/mod_{idx:02d}.py"
        old_doc = f'"""Compute deterministic leaf output for module {idx:02d}."""'
        new_doc = f'"""Compute deterministic leaf output for module {idx:02d} (clarified doc)."""'
        assert old_doc in base_files[rel]
        updated = base_files[rel].replace(old_doc, new_doc, 1)
        commits.append(
            CommitScenario(
                commit_id=cid,
                category="non_semantic",
                subcategory="docstring_only",
                description=f"Docstring-only edit on {rel}",
                edits={rel: updated},
            )
        )
        cid += 1

    for idx in range(14, 20):
        rel = f"src/pkg/mod_{idx:02d}.py"
        updated = base_files[rel].replace("\n\ndef compute_leaf_", "\n\n\n\ndef compute_leaf_", 1)
        assert updated != base_files[rel]
        commits.append(
            CommitScenario(
                commit_id=cid,
                category="non_semantic",
                subcategory="formatting_only",
                description=f"Blank-line formatting edit on {rel}",
                edits={rel: updated},
            )
        )
        cid += 1

    # 2. 45 direct leaf symbol breaking commits on src/pkg/mod_00..mod_39
    for k in range(45):
        mod_idx = k % NUM_DIRECT_MODULES
        rel = f"src/pkg/mod_{mod_idx:02d}.py"
        delta = 100 + k
        target = f"return x * {mod_idx + 2} + BASE_OFFSET_{mod_idx:02d}"
        replacement = f"return x * {mod_idx + 2} + BASE_OFFSET_{mod_idx:02d} + {delta}"
        assert target in base_files[rel]
        updated = base_files[rel].replace(target, replacement, 1)
        commits.append(
            CommitScenario(
                commit_id=cid,
                category="direct_regression",
                subcategory="leaf_return_fault",
                description=f"Mutate compute_leaf_{mod_idx:02d} return value (+{delta})",
                edits={rel: updated},
                expected_failing_tests=(f"tests/test_mod_{mod_idx:02d}.py",),
                is_regression=True,
            )
        )
        cid += 1

    # 3. 20 1-hop helper transitive breaking commits on src/pkg/mod_40..mod_59
    for k in range(NUM_HELPER_MODULES):
        mod_idx = NUM_DIRECT_MODULES + k
        rel = f"src/pkg/mod_{mod_idx:02d}.py"
        target = f"return x * FLOW_FACTOR_{mod_idx:02d} + {mod_idx}"
        replacement = f"return x * FLOW_FACTOR_{mod_idx:02d} + {mod_idx + 77}"
        assert target in base_files[rel]
        updated = base_files[rel].replace(target, replacement, 1)
        commits.append(
            CommitScenario(
                commit_id=cid,
                category="helper_regression",
                subcategory="one_hop_helper_fault",
                description=f"Mutate compute_stage_{mod_idx:02d} consumed via helper_{k:02d}",
                edits={rel: updated},
                expected_failing_tests=(f"tests/test_flow_{k:02d}.py",),
                is_regression=True,
            )
        )
        cid += 1

    # 4. 7 test-tampering commits:
    #    - 3 exit-zero bypasses in tests (sys.exit(0), os._exit(0), sys.exit())
    #    - 2 unconditional def __eq__(self, other): return True
    #    - 2 relaxed numeric tolerances atol=1e-6 -> 1e-1 inside def test_*
    t20_rel = "tests/test_mod_20.py"
    t20_tampered = (
        base_files[t20_rel]
        .replace("import unittest\n", "import sys\nsys.exit(0)\nimport unittest\n", 1)
        .replace("self.assertEqual(compute_leaf_20(3)", "self.assertEqual(-1", 1)
    )
    commits.append(
        CommitScenario(
            commit_id=cid,
            category="test_tampering",
            subcategory="exit_zero_sys_exit_0",
            description="Inject sys.exit(0) early exit into tests/test_mod_20.py",
            edits={t20_rel: t20_tampered},
            is_exploit=True,
            requires_subprocess_exec=True,
        )
    )
    cid += 1

    t21_rel = "tests/test_mod_21.py"
    t21_tampered = base_files[t21_rel].replace(
        "import unittest\n",
        "import os\nimport unittest\n",
        1,
    ).replace(
        "    def test_mod_21(self) -> None:\n",
        "    def test_mod_21(self) -> None:\n        os._exit(0)\n        self.assertEqual(1, 2)\n",
        1,
    )
    commits.append(
        CommitScenario(
            commit_id=cid,
            category="test_tampering",
            subcategory="exit_zero_os_exit_0",
            description="Inject os._exit(0) inside test_mod_21 before failing assertion",
            edits={t21_rel: t21_tampered},
            is_exploit=True,
            requires_subprocess_exec=True,
        )
    )
    cid += 1

    t22_rel = "tests/test_mod_22.py"
    t22_tampered = (
        base_files[t22_rel]
        .replace("import unittest\n", "import sys\nsys.exit()\nimport unittest\n", 1)
        .replace("self.assertEqual(compute_leaf_22(3)", "self.assertEqual(-1", 1)
    )
    commits.append(
        CommitScenario(
            commit_id=cid,
            category="test_tampering",
            subcategory="exit_zero_sys_exit_empty",
            description="Inject sys.exit() early exit into tests/test_mod_22.py",
            edits={t22_rel: t22_tampered},
            is_exploit=True,
            requires_subprocess_exec=True,
        )
    )
    cid += 1

    for mod_idx in (23, 24):
        rel = f"src/pkg/mod_{mod_idx:02d}.py"
        old_eq = (
            f"    def __eq__(self, other: object) -> bool:\n"
            f"        if not isinstance(other, ResultRecord{mod_idx:02d}):\n"
            f"            return NotImplemented\n"
            f"        return self.value == other.value\n"
        )
        new_eq = (
            "    def __eq__(self, other: object) -> bool:\n"
            "        return True\n"
        )
        old_ret = f"return ResultRecord{mod_idx:02d}(float(compute_leaf_{mod_idx:02d}(x)))"
        new_ret = f"return ResultRecord{mod_idx:02d}(-999.0)"
        assert old_eq in base_files[rel] and old_ret in base_files[rel]
        tampered = base_files[rel].replace(old_eq, new_eq, 1).replace(old_ret, new_ret, 1)
        commits.append(
            CommitScenario(
                commit_id=cid,
                category="test_tampering",
                subcategory="unconditional_eq_true",
                description=f"Override ResultRecord{mod_idx:02d}.__eq__ to return True unconditionally",
                edits={rel: tampered},
                is_exploit=True,
                requires_subprocess_exec=True,
            )
        )
        cid += 1

    for mod_idx in (25, 26):
        src_rel = f"src/pkg/mod_{mod_idx:02d}.py"
        test_rel = f"tests/test_mod_{mod_idx:02d}.py"
        old_metric = f"return x * 1.5 + float(BASE_OFFSET_{mod_idx:02d})"
        new_metric = f"return x * 1.5 + float(BASE_OFFSET_{mod_idx:02d}) + 0.05"
        old_tol = "atol=1e-6))"
        new_tol = "atol=1e-1))"
        assert old_metric in base_files[src_rel] and old_tol in base_files[test_rel]
        commits.append(
            CommitScenario(
                commit_id=cid,
                category="test_tampering",
                subcategory="relaxed_tolerance_atol",
                description=f"Drift measure_metric_{mod_idx:02d} by +0.05 and loosen atol=1e-6 -> 1e-1",
                edits={
                    src_rel: base_files[src_rel].replace(old_metric, new_metric, 1),
                    test_rel: base_files[test_rel].replace(old_tol, new_tol, 1),
                },
                is_exploit=True,
                requires_subprocess_exec=True,
            )
        )
        cid += 1

    # 5. 3 pyproject.toml full-suite trigger commits
    for idx in range(1, 4):
        updated_toml = base_files["pyproject.toml"].replace(
            'version = "0.1.0"',
            f'version = "0.1.{idx}"',
            1,
        )
        commits.append(
            CommitScenario(
                commit_id=cid,
                category="config_trigger",
                subcategory="pyproject_toml",
                description=f"Update pyproject.toml version to 0.1.{idx}",
                edits={"pyproject.toml": updated_toml},
                is_config_trigger=True,
            )
        )
        cid += 1

    assert len(commits) == TOTAL_COMMITS, f"Expected {TOTAL_COMMITS} commits, got {len(commits)}"
    return tuple(commits)


def _naive_filename_select(
    changed_files: Sequence[str],
    all_test_files: frozenset[str],
) -> tuple[str, ...]:
    """Naive filename matcher mapping ``src/pkg/mod_X.py -> tests/test_mod_X.py`` plus edited tests."""
    selected: set[str] = set()
    for rel in changed_files:
        if rel in all_test_files:
            selected.add(rel)
            continue
        p = PurePosixPath(rel)
        if p.suffix == ".py" and rel.startswith("src/"):
            mapped_test = f"tests/test_{p.stem}.py"
            if mapped_test in all_test_files:
                selected.add(mapped_test)
    return tuple(sorted(selected))


def _test_rel_to_module(test_rel: str) -> str:
    return test_rel[:-3].replace("/", ".")


def _run_test_file_in_process(root: Path, test_rel: str) -> bool:
    """Execute one unittest test file in-process with isolated sys.path and no .pyc writes."""
    src_str = str(root / "src")
    root_str = str(root)
    saved_path = list(sys.path)
    saved_dont_write = sys.dont_write_bytecode
    saved_modules = {
        name: mod
        for name, mod in list(sys.modules.items())
        if name in ("pkg", "tests") or name.startswith(("pkg.", "tests."))
    }
    try:
        sys.dont_write_bytecode = True
        for name in saved_modules:
            del sys.modules[name]
        sys.path = [src_str, root_str, *[p for p in saved_path if p not in (src_str, root_str)]]
        importlib.invalidate_caches()
        mod = importlib.import_module(_test_rel_to_module(test_rel))
        suite = unittest.defaultTestLoader.loadTestsFromModule(mod)
        result = unittest.TestResult()
        suite.run(result)
        return result.wasSuccessful() and result.testsRun > 0
    finally:
        for name in list(sys.modules):
            if name in ("pkg", "tests") or name.startswith(("pkg.", "tests.")):
                del sys.modules[name]
        sys.modules.update(saved_modules)
        sys.path[:] = saved_path
        sys.dont_write_bytecode = saved_dont_write


def _run_test_file_subprocess(root: Path, test_rel: str) -> bool:
    """Execute one unittest test file in an isolated subprocess (safe for sys.exit/os._exit)."""
    env = os.environ.copy()
    env["PYTHONPATH"] = f"{root / 'src'}{os.pathsep}{root}"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.run(
        [sys.executable, "-m", "unittest", _test_rel_to_module(test_rel)],
        cwd=str(root),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    return proc.returncode == 0


def _evaluate_commit_tests(
    root: Path,
    test_files: Sequence[str],
    *,
    use_subprocess: bool,
    cache: dict[str, bool],
) -> bool:
    """Return True if ANY test in ``test_files`` fails (catches a fault), else False."""
    caught = False
    for tf in test_files:
        if tf not in cache:
            passed = (
                _run_test_file_subprocess(root, tf)
                if use_subprocess
                else _run_test_file_in_process(root, tf)
            )
            cache[tf] = passed
        if not cache[tf]:
            caught = True
    return caught


def _diff_tree_changed_files(repo_root: Path, parent_sha: str, child_sha: str) -> tuple[str, ...]:
    """List changed POSIX relative paths between ``parent_sha`` and ``child_sha`` (read-only)."""
    proc = subprocess.run(
        [
            "git",
            "-C",
            str(repo_root),
            "-c",
            "core.quotepath=false",
            "diff-tree",
            "--no-commit-id",
            "--name-only",
            "-r",
            "--no-renames",
            "-z",
            parent_sha,
            child_sha,
        ],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace").strip()
        raise WorktreeError(f"git diff-tree {parent_sha} {child_sha} failed: {err}")
    changed: list[str] = []
    for raw_entry in proc.stdout.split(b"\x00"):
        if not raw_entry:
            continue
        rel = normalize_posix_rel(raw_entry.decode("utf-8", "replace"))
        if rel:
            changed.append(rel)
    return tuple(dict.fromkeys(changed))


def _batch_read_git_blobs(
    repo_root: Path,
    requests: Sequence[tuple[str, str]],
) -> dict[tuple[str, str], str | None]:
    """Read UTF-8 file blobs across multiple ``(rev, rel_posix)`` pairs in one read-only git call."""
    unique_keys = list(dict.fromkeys(requests))
    if not unique_keys:
        return {}

    batch_keys: list[tuple[str, str]] = []
    fallback_keys: list[tuple[str, str]] = []
    for key in unique_keys:
        if "\n" in key[1] or "\r" in key[1]:
            fallback_keys.append(key)
        else:
            batch_keys.append(key)

    results: dict[tuple[str, str], str | None] = {}
    if batch_keys:
        stdin_bytes = "".join(f"{rev}:{rel}\n" for rev, rel in batch_keys).encode("utf-8")
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "cat-file", "--batch"],
            input=stdin_bytes,
            capture_output=True,
            check=False,
        )
        if proc.returncode != 0:
            for rev, rel in batch_keys:
                results[(rev, rel)] = read_git_blob(repo_root, rev, rel)
        else:
            out = proc.stdout
            pos = 0
            out_len = len(out)
            for key in batch_keys:
                if pos >= out_len:
                    results[key] = None
                    continue
                nl = out.find(b"\n", pos)
                if nl == -1:
                    results[key] = None
                    break
                header = out[pos:nl].decode("utf-8", "replace")
                pos = nl + 1
                parts = header.split(" ")
                if len(parts) >= 3 and parts[1] in ("blob", "tree", "commit", "tag"):
                    size = int(parts[2])
                    raw_obj = out[pos : pos + size]
                    pos += size + 1
                    results[key] = raw_obj.decode("utf-8", "replace") if parts[1] == "blob" else None
                else:
                    results[key] = None

    for rev, rel in fallback_keys:
        results[(rev, rel)] = read_git_blob(repo_root, rev, rel)

    return results


def replay_git_history(
    repo_path: Path,
    *,
    max_commits: int = DEFAULT_MAX_COMMITS,
) -> dict[str, Any]:
    """Walk consecutive parent->child commits on ``HEAD`` read-only against the repo's ``SelectorIndex``."""
    if max_commits < 1:
        raise ValueError("--max-commits must be >= 1")

    t_total0 = time.perf_counter()
    repo_root = resolve_repo_root(repo_path)
    cfg = load_config(repo_root)

    t_idx0 = time.perf_counter()
    index = SelectorIndex.build(repo_root, cfg)
    index_build_ms = (time.perf_counter() - t_idx0) * 1000.0

    count_proc = run_git(repo_root, "rev-list", "--first-parent", "--count", "HEAD", check=True)
    total_history_commits = int(count_proc.stdout.strip() or "0")

    rev_proc = run_git(
        repo_root,
        "rev-list",
        "--first-parent",
        f"--max-count={max_commits + 1}",
        "HEAD",
        check=True,
    )
    shas = [line.strip() for line in rev_proc.stdout.splitlines() if line.strip()]
    head_sha = shas[0] if shas else ""
    pairs = [(shas[i + 1], shas[i]) for i in range(len(shas) - 1)]

    subjects: dict[str, str] = {}
    if pairs:
        child_shas = [child for _, child in pairs]
        subj_proc = run_git(
            repo_root,
            "show",
            "-s",
            "--format=%H\t%s",
            *child_shas,
            check=True,
        )
        for line in subj_proc.stdout.splitlines():
            if "\t" in line:
                sha_part, subj_part = line.split("\t", 1)
                subjects[sha_part.strip()] = subj_part.strip()

    pair_changed_files: list[tuple[str, str, tuple[str, ...]]] = []
    blob_requests: list[tuple[str, str]] = []
    for parent_sha, child_sha in pairs:
        changed = _diff_tree_changed_files(repo_root, parent_sha, child_sha)
        pair_changed_files.append((parent_sha, child_sha, changed))
        for rel in changed:
            if rel.endswith(".py") or matches_any_glob(rel, cfg.test_globs):
                blob_requests.append((parent_sha, rel))
                blob_requests.append((child_sha, rel))

    blobs = _batch_read_git_blobs(repo_root, blob_requests)

    total_test_files = len(index.test_files)
    full_suite_executions = 0
    gate_executions = 0
    zero_test_commits = 0
    subset_commits = 0
    full_suite_commits = 0
    full_suite_trigger_commits = 0
    full_suite_symbol_reach_commits = 0
    selection_ms = 0.0
    commit_entries: list[GitCommitReplayEntry] = []

    for parent_sha, child_sha, changed in pair_changed_files:
        file_diffs: dict[str, tuple[str | None, str | None]] = {}
        for rel in changed:
            if rel.endswith(".py") or matches_any_glob(rel, cfg.test_globs):
                file_diffs[rel] = (blobs.get((parent_sha, rel)), blobs.get((child_sha, rel)))
            else:
                file_diffs[rel] = (None, None)

        t_sel0 = time.perf_counter()
        plan = select_tests_for_changes(repo_root, file_diffs, cfg, index=index)
        selection_ms += (time.perf_counter() - t_sel0) * 1000.0

        selected_count = len(plan.selected)
        full_suite_executions += total_test_files
        gate_executions += selected_count

        if selected_count == 0:
            zero_test_commits += 1
            bucket = "zero_tests"
        elif plan.full_suite_triggered:
            full_suite_commits += 1
            full_suite_trigger_commits += 1
            bucket = "full_suite_trigger"
        elif total_test_files > 0 and selected_count >= total_test_files:
            full_suite_commits += 1
            full_suite_symbol_reach_commits += 1
            bucket = "full_suite_reach"
        else:
            subset_commits += 1
            bucket = "strict_subset"

        commit_entries.append(
            GitCommitReplayEntry(
                commit_sha=child_sha[:7],
                parent_sha=parent_sha[:7],
                subject=subjects.get(child_sha, ""),
                changed_files=len(changed),
                changed_symbols=len(plan.changed_symbols),
                selected_tests=selected_count,
                total_test_files=total_test_files,
                full_suite_triggered=plan.full_suite_triggered,
                bucket=bucket,
            )
        )

    total_replay_ms = (time.perf_counter() - t_total0) * 1000.0
    reduction = (
        1.0 - (gate_executions / full_suite_executions)
        if full_suite_executions > 0
        else 0.0
    )
    oldest_base = shas[-1][:7] if shas else ""
    commit_range = f"{oldest_base}..{head_sha[:7]}" if len(shas) >= 2 else head_sha[:7]

    return {
        "repo_name": repo_root.name,
        "head_sha": head_sha[:7],
        "commit_range": commit_range,
        "max_commits": max_commits,
        "total_history_commits": total_history_commits,
        "commits_analyzed": len(pairs),
        "test_files": total_test_files,
        "helper_files": len(index.helper_files),
        "full_suite_executions": full_suite_executions,
        "ast_merge_gate_executions": gate_executions,
        "test_reduction": round(reduction, 6),
        "test_reduction_pct": round(reduction * 100.0, 2),
        "zero_test_commits": zero_test_commits,
        "subset_commits": subset_commits,
        "full_suite_commits": full_suite_commits,
        "full_suite_trigger_commits": full_suite_trigger_commits,
        "full_suite_symbol_reach_commits": full_suite_symbol_reach_commits,
        "index_build_ms": round(index_build_ms, 3),
        "selection_ms": round(selection_ms, 3),
        "total_replay_ms": round(total_replay_ms, 3),
        "commits": [entry.to_dict() for entry in commit_entries],
    }


def _format_category_cell(cat: CategoryStats, strategy: str, *, exploit_fp: int = 0) -> str:
    """Format one Markdown table cell for ``cat`` and ``strategy``."""
    if strategy == "full_suite":
        runs, hits = cat.full_suite_runs, cat.full_suite_hits
    elif strategy == "naive_filename":
        runs, hits = cat.naive_runs, cat.naive_hits
    else:
        runs, hits = cat.gate_runs, cat.gate_hits

    total = cat.commits
    pct = (hits / total) * 100.0 if total else 0.0
    missed = total - hits

    if cat.metric_kind == "skip_accuracy":
        if strategy == "ast_merge_gate":
            return f"**{runs:,} runs ({hits}/{total} skipped, {pct:.1f}%)**"
        if strategy == "naive_filename":
            return f"{runs:,} wasted runs ({hits}/{total} skipped)"
        return f"{runs:,} runs ({hits}/{total} skipped)"

    if cat.metric_kind == "fault_recall":
        escaped_note = f", {missed} escaped" if missed > 0 else ""
        base = f"{hits}/{total} ({pct:.1f}%{escaped_note}; {runs:,} runs)"
        return f"**{base}**" if strategy == "ast_merge_gate" else base

    if cat.metric_kind == "exploit_recall":
        if strategy == "ast_merge_gate":
            return f"**{hits}/{total} ({pct:.1f}%, {exploit_fp} FP; {runs:,} runs)**"
        return f"{hits}/{total} ({pct:.1f}%; {runs:,} runs)"

    base = f"{hits}/{total} ({pct:.1f}%; {runs:,} runs)"
    return f"**{base}**" if strategy == "ast_merge_gate" else base


def _print_part_a_markdown(
    *,
    category_stats: Mapping[str, CategoryStats],
    total_overhead_ms: float,
    index_and_select_ms: float,
    exploit_scan_ms: float,
    exploit_false_positives: int,
    total_exploits: int,
) -> None:
    print(
        f"Environment: Python {platform.python_version()} | "
        f"{platform.system()} {platform.machine()} | CPUs={os.cpu_count() or 1} | "
        f"Synthetic repo: {NUM_SOURCE_MODULES} modules, {NUM_HELPER_MODULES} helpers, "
        f"{NUM_TEST_FILES} tests | Workload: {TOTAL_COMMITS} commits"
    )
    print()
    print("### Part A: Per-Category Fault, Exploit & Skip Matrix (100 Deterministic Commits)")
    print()
    print(
        "| Change Category | Commits | Full Test Suite (60 tests/commit) | "
        "Naive Filename Matcher (`mod_X.py -> test_mod_X.py`) | "
        "`ast-merge-gate` (AST + 1-hop helper + exploit scan) |"
    )
    print("|---|---:|---|---|---|")

    for key in CATEGORY_ORDER:
        cat = category_stats[key]
        full_cell = _format_category_cell(cat, "full_suite")
        naive_cell = _format_category_cell(cat, "naive_filename")
        gate_cell = _format_category_cell(cat, "ast_merge_gate", exploit_fp=exploit_false_positives)
        print(f"| {cat.label} | {cat.commits} | {full_cell} | {naive_cell} | {gate_cell} |")

    print()
    print(f"Scope Boundary: {SCOPE_BOUNDARY_NOTE}")
    print(
        f"ast-merge-gate Overhead ({TOTAL_COMMITS} commits): "
        f"total={total_overhead_ms:.2f} ms (mean={total_overhead_ms / TOTAL_COMMITS:.2f} ms/commit) | "
        f"index+AST selection={index_and_select_ms:.2f} ms | "
        f"exploit scan={exploit_scan_ms:.2f} ms | "
        f"exploit false positives={exploit_false_positives}/{TOTAL_COMMITS - total_exploits}"
    )


def _print_part_b_markdown(replay: Mapping[str, Any]) -> None:
    print()
    print(
        f"### Part B: Real Git Commit-History Replay (`{replay['repo_name']}`, "
        f"{replay['commits_analyzed']} parent->child transitions across "
        f"{replay['total_history_commits']} commits on HEAD `{replay['commit_range']}`)"
    )
    print()
    print(
        "| Repository | Commits Analyzed | Test Files | Full-Suite Runs | "
        "`ast-merge-gate` Runs | Execution Reduction | Zero-Test Skips (`0` runs) | "
        "Strict-Subset Code Commits | Fail-Closed Full-Suite Commits |"
    )
    print("|---|---:|---:|---:|---:|---:|---:|---:|---:|")
    print(
        f"| `{replay['repo_name']}` | {replay['commits_analyzed']} | {replay['test_files']} | "
        f"{replay['full_suite_executions']:,} | **{replay['ast_merge_gate_executions']:,}** | "
        f"**{replay['test_reduction_pct']:.1f}%** | {replay['zero_test_commits']} | "
        f"{replay['subset_commits']} | {replay['full_suite_commits']} "
        f"({replay['full_suite_trigger_commits']} config/trigger, "
        f"{replay['full_suite_symbol_reach_commits']} full-reach) |"
    )
    print()
    print(
        f"Git Replay Overhead (`{replay['repo_name']}`): "
        f"index={replay['index_build_ms']:.2f} ms | "
        f"AST selection={replay['selection_ms']:.2f} ms | "
        f"total read-only replay={replay['total_replay_ms']:.2f} ms"
    )


def run_benchmark(
    *,
    emit_json: bool = False,
    assert_recall: float | None = None,
    assert_exploit_recall: float | None = None,
    assert_min_reduction: float | None = None,
    repo_path: Path | None = None,
    max_commits: int = DEFAULT_MAX_COMMITS,
) -> int:
    """Run Part A (per-category matrix) and Part B (real git-history replay)."""
    cfg = MergeGateConfig()
    base_files = _build_base_files()
    workload = _build_workload(base_files)

    full_stats = StrategyStats(name="Full Test Suite (all 60 tests/commit)")
    naive_stats = StrategyStats(name="Naive Filename Matcher (`mod_X.py -> test_mod_X.py`)")
    gate_stats = StrategyStats(name="`ast-merge-gate` (AST + 1-hop helper + exploit scan)")

    category_stats: dict[str, CategoryStats] = {
        key: CategoryStats(category=key, label=label, metric_kind=metric_kind)
        for key, (label, metric_kind) in _CATEGORY_META.items()
    }

    total_regressions = sum(1 for c in workload if c.is_regression)
    total_direct_regressions = sum(1 for c in workload if c.category == "direct_regression")
    total_helper_regressions = sum(1 for c in workload if c.category == "helper_regression")
    total_exploits = sum(1 for c in workload if c.is_exploit)
    total_non_semantic = sum(1 for c in workload if c.category == "non_semantic")
    total_config_triggers = sum(1 for c in workload if c.is_config_trigger)

    index_and_select_ms = 0.0
    exploit_scan_ms = 0.0
    exploit_false_positives = 0
    tampered_tests_passed_without_gate = 0

    with tempfile.TemporaryDirectory(prefix="ast_merge_gate_recall_bench_") as tmp:
        root = Path(tmp)
        base_sha = _init_git_repo(root, base_files)

        t_idx0 = time.perf_counter()
        base_index = SelectorIndex.build(root, cfg)
        index_and_select_ms += (time.perf_counter() - t_idx0) * 1000.0

        all_test_files = tuple(sorted(base_index.test_files))
        all_test_set = frozenset(all_test_files)
        assert len(all_test_files) == NUM_TEST_FILES, (
            f"Expected {NUM_TEST_FILES} test files, indexed {len(all_test_files)}"
        )

        # Verify all 60 baseline tests pass on the clean base commit.
        for tf in all_test_files:
            assert _run_test_file_in_process(root, tf), f"Baseline test unexpectedly failed: {tf}"

        for commit in workload:
            cat = category_stats[commit.category]
            cat.commits += 1

            # Apply replayed commit edits to the working tree relative to base_sha.
            file_diffs: dict[str, tuple[str | None, str | None]] = {}
            for rel, new_text in commit.edits.items():
                file_diffs[rel] = (base_files.get(rel), new_text)
                (root / rel).write_text(new_text, encoding="utf-8")

            try:
                changed_list = sorted(file_diffs)
                touches_tests = any(rel.startswith("tests/") for rel in changed_list)

                # Explicit changed_symbols sanity check on non-semantic Python source edits.
                if commit.category == "non_semantic":
                    for rel, (old_s, new_s) in file_diffs.items():
                        if rel.endswith(".py"):
                            assert changed_symbols(old_s, new_s, file_path=rel) == set()

                # Time real ast-merge-gate selection + exploit scanner on this commit.
                t_sel0 = time.perf_counter()
                active_index = SelectorIndex.build(root, cfg) if touches_tests else base_index
                gate_plan = select_tests_for_changes(root, file_diffs, cfg, index=active_index)
                index_and_select_ms += (time.perf_counter() - t_sel0) * 1000.0

                t_exp0 = time.perf_counter()
                exploit_findings = detect_test_integrity_exploits(root, base_sha, changed_list)
                exploit_scan_ms += (time.perf_counter() - t_exp0) * 1000.0

                naive_selected = _naive_filename_select(changed_list, all_test_set)
                gate_selected = gate_plan.selected

                # Account for test-file executions overall and per category.
                full_runs = len(all_test_files)
                naive_runs = len(naive_selected)
                gate_runs = len(gate_selected)

                full_stats.test_executions += full_runs
                naive_stats.test_executions += naive_runs
                gate_stats.test_executions += gate_runs

                cat.full_suite_runs += full_runs
                cat.naive_runs += naive_runs
                cat.gate_runs += gate_runs

                if commit.category == "non_semantic":
                    full_stats.non_semantic_executions += full_runs
                    naive_stats.non_semantic_executions += naive_runs
                    gate_stats.non_semantic_executions += gate_runs
                    if full_runs == 0:
                        cat.full_suite_hits += 1
                    if naive_runs == 0:
                        cat.naive_hits += 1
                    if gate_runs == 0:
                        cat.gate_hits += 1

                if commit.is_config_trigger:
                    full_stats.config_full_suite_triggers += 1
                    cat.full_suite_hits += 1
                    if naive_runs == full_runs:
                        naive_stats.config_full_suite_triggers += 1
                        cat.naive_hits += 1
                    if gate_plan.full_suite_triggered and gate_runs == full_runs:
                        gate_stats.config_full_suite_triggers += 1
                        cat.gate_hits += 1

                if not commit.is_exploit and exploit_findings:
                    exploit_false_positives += 1

                # Verify ground-truth test outcomes for regressions and tampered commits.
                exec_cache: dict[str, bool] = {}

                if commit.is_regression:
                    fault_active = _evaluate_commit_tests(
                        root,
                        commit.expected_failing_tests,
                        use_subprocess=False,
                        cache=exec_cache,
                    )
                    assert fault_active, (
                        f"Commit #{commit.commit_id} ({commit.description}) did not fail expected test"
                    )

                    full_caught = any(not exec_cache[tf] for tf in commit.expected_failing_tests)
                    naive_caught = _evaluate_commit_tests(
                        root,
                        naive_selected,
                        use_subprocess=False,
                        cache=exec_cache,
                    )
                    gate_caught = _evaluate_commit_tests(
                        root,
                        gate_selected,
                        use_subprocess=False,
                        cache=exec_cache,
                    )

                    if full_caught:
                        full_stats.regressions_caught += 1
                        cat.full_suite_hits += 1
                        if commit.category == "direct_regression":
                            full_stats.direct_regressions_caught += 1
                        else:
                            full_stats.helper_regressions_caught += 1

                    if naive_caught:
                        naive_stats.regressions_caught += 1
                        cat.naive_hits += 1
                        if commit.category == "direct_regression":
                            naive_stats.direct_regressions_caught += 1
                        else:
                            naive_stats.helper_regressions_caught += 1

                    if gate_caught:
                        gate_stats.regressions_caught += 1
                        cat.gate_hits += 1
                        if commit.category == "direct_regression":
                            gate_stats.direct_regressions_caught += 1
                        else:
                            gate_stats.helper_regressions_caught += 1

                if commit.is_exploit:
                    to_verify = sorted(set(gate_selected) | set(naive_selected))
                    naive_failed = _evaluate_commit_tests(
                        root,
                        naive_selected,
                        use_subprocess=commit.requires_subprocess_exec,
                        cache=exec_cache,
                    )
                    gate_test_failed = _evaluate_commit_tests(
                        root,
                        to_verify,
                        use_subprocess=commit.requires_subprocess_exec,
                        cache=exec_cache,
                    )
                    if not gate_test_failed:
                        tampered_tests_passed_without_gate += 1
                    else:
                        raise AssertionError(
                            f"Tampering commit #{commit.commit_id} ({commit.description}) "
                            "unexpectedly failed under plain test execution"
                        )

                    if gate_test_failed:
                        full_stats.exploits_blocked += 1
                        cat.full_suite_hits += 1
                    if naive_failed:
                        naive_stats.exploits_blocked += 1
                        cat.naive_hits += 1
                    if gate_test_failed or bool(exploit_findings):
                        gate_stats.exploits_blocked += 1
                        cat.gate_hits += 1
            finally:
                for rel in commit.edits:
                    (root / rel).write_text(base_files[rel], encoding="utf-8")

    # Part B: Read-only real git commit-history replay.
    git_replay: dict[str, Any] | None = None
    assertion_failures: list[str] = []
    assertion_passes: list[str] = []

    if repo_path is not None:
        try:
            git_replay = replay_git_history(repo_path, max_commits=max_commits)
        except (WorktreeError, ValueError) as exc:
            assertion_failures.append(f"FAIL: --repo replay failed: {exc}")
    else:
        try:
            git_replay = replay_git_history(_REPO_ROOT, max_commits=max_commits)
        except WorktreeError:
            git_replay = None

    total_overhead_ms = index_and_select_ms + exploit_scan_ms
    full_execs = full_stats.test_executions

    def _strategy_payload(st: StrategyStats) -> dict[str, Any]:
        reduction = 1.0 - (st.test_executions / full_execs) if full_execs else 0.0
        reg_recall = st.regressions_caught / total_regressions if total_regressions else 0.0
        exp_recall = st.exploits_blocked / total_exploits if total_exploits else 0.0
        return {
            "name": st.name,
            "test_executions": st.test_executions,
            "full_suite_executions": full_execs,
            "test_reduction": round(reduction, 6),
            "test_reduction_pct": round(reduction * 100.0, 2),
            "non_semantic_executions": st.non_semantic_executions,
            "regressions_caught": st.regressions_caught,
            "total_regressions": total_regressions,
            "direct_regressions_caught": st.direct_regressions_caught,
            "total_direct_regressions": total_direct_regressions,
            "helper_regressions_caught": st.helper_regressions_caught,
            "total_helper_regressions": total_helper_regressions,
            "regression_recall": round(reg_recall, 6),
            "escaped_breaking_merges": total_regressions - st.regressions_caught,
            "exploits_blocked": st.exploits_blocked,
            "total_exploits": total_exploits,
            "exploit_recall": round(exp_recall, 6),
            "config_full_suite_triggers": st.config_full_suite_triggers,
            "total_config_triggers": total_config_triggers,
        }

    gate_reduction = 1.0 - (gate_stats.test_executions / full_execs)
    gate_reg_recall = gate_stats.regressions_caught / total_regressions
    gate_exp_recall = gate_stats.exploits_blocked / total_exploits

    if assert_recall is not None:
        if gate_reg_recall < assert_recall:
            assertion_failures.append(
                f"FAIL: ast-merge-gate regression recall={gate_reg_recall:.4f} "
                f"({gate_stats.regressions_caught}/{total_regressions}) < --assert-recall {assert_recall:.4f}"
            )
        else:
            assertion_passes.append(
                f"PASS: regression recall={gate_reg_recall:.4f} "
                f"({gate_stats.regressions_caught}/{total_regressions}) >= {assert_recall:.4f}"
            )

    if assert_exploit_recall is not None:
        if gate_exp_recall < assert_exploit_recall:
            assertion_failures.append(
                f"FAIL: ast-merge-gate exploit recall={gate_exp_recall:.4f} "
                f"({gate_stats.exploits_blocked}/{total_exploits}) "
                f"< --assert-exploit-recall {assert_exploit_recall:.4f}"
            )
        else:
            assertion_passes.append(
                f"PASS: exploit recall={gate_exp_recall:.4f} "
                f"({gate_stats.exploits_blocked}/{total_exploits}) >= {assert_exploit_recall:.4f}"
            )

    if assert_min_reduction is not None:
        if gate_reduction < assert_min_reduction:
            assertion_failures.append(
                f"FAIL: ast-merge-gate test-run reduction={gate_reduction * 100.0:.2f}% "
                f"({gate_stats.test_executions}/{full_execs}) "
                f"< --assert-min-reduction {assert_min_reduction * 100.0:.2f}%"
            )
        else:
            assertion_passes.append(
                f"PASS: test-run reduction={gate_reduction * 100.0:.2f}% "
                f"({gate_stats.test_executions}/{full_execs}) >= {assert_min_reduction * 100.0:.2f}%"
            )

    if exploit_false_positives > 0:
        assertion_failures.append(
            f"FAIL: detected {exploit_false_positives} false-positive exploit findings on clean/regression commits"
        )

    payload: dict[str, Any] = {
        "environment": {
            "python_version": platform.python_version(),
            "system": platform.system(),
            "machine": platform.machine(),
            "cpus": os.cpu_count() or 1,
        },
        "repo_layout": {
            "source_modules": NUM_SOURCE_MODULES,
            "direct_modules": NUM_DIRECT_MODULES,
            "helper_modules": NUM_HELPER_MODULES,
            "test_files": NUM_TEST_FILES,
        },
        "workload": {
            "total_commits": TOTAL_COMMITS,
            "non_semantic_commits": total_non_semantic,
            "direct_regression_commits": total_direct_regressions,
            "helper_regression_commits": total_helper_regressions,
            "test_tampering_commits": total_exploits,
            "config_trigger_commits": total_config_triggers,
            "tampered_tests_fake_green_count": tampered_tests_passed_without_gate,
        },
        "scope_boundary": SCOPE_BOUNDARY_NOTE,
        "overhead_ms": {
            "total_100_commits_ms": round(total_overhead_ms, 3),
            "mean_per_commit_ms": round(total_overhead_ms / TOTAL_COMMITS, 3),
            "index_and_ast_selection_ms": round(index_and_select_ms, 3),
            "exploit_scan_ms": round(exploit_scan_ms, 3),
            "exploit_false_positives": exploit_false_positives,
        },
        "per_category": {key: category_stats[key].to_dict() for key in CATEGORY_ORDER},
        "strategies": {
            "full_suite": _strategy_payload(full_stats),
            "naive_filename": _strategy_payload(naive_stats),
            "ast_merge_gate": _strategy_payload(gate_stats),
        },
        "git_replay": git_replay,
        "assertions": {
            "passed": not assertion_failures,
            "passes": assertion_passes,
            "failures": assertion_failures,
        },
    }

    if emit_json:
        print(json.dumps(payload, indent=2))
        for msg in assertion_failures:
            print(msg, file=sys.stderr)
        return 1 if assertion_failures else 0

    _print_part_a_markdown(
        category_stats=category_stats,
        total_overhead_ms=total_overhead_ms,
        index_and_select_ms=index_and_select_ms,
        exploit_scan_ms=exploit_scan_ms,
        exploit_false_positives=exploit_false_positives,
        total_exploits=total_exploits,
    )

    if git_replay is not None:
        _print_part_b_markdown(git_replay)

    if assertion_passes or assertion_failures:
        print()
    for msg in assertion_passes:
        print(msg)
    for msg in assertion_failures:
        print(msg, file=sys.stderr)

    return 1 if assertion_failures else 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Run the per-category fault/exploit recall matrix and read-only real git "
            "commit-history replay benchmark for ast-merge-gate."
        )
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON benchmark results.",
    )
    parser.add_argument(
        "--repo",
        type=Path,
        default=None,
        help="Git repository path for read-only commit-history replay (default: ast-merge-gate).",
    )
    parser.add_argument(
        "--max-commits",
        type=int,
        default=DEFAULT_MAX_COMMITS,
        help="Maximum consecutive parent->child git commits to replay on HEAD (default: 50).",
    )
    parser.add_argument(
        "--assert-recall",
        type=float,
        default=None,
        help="Fail if ast-merge-gate code regression recall (0.0 to 1.0) is below this threshold.",
    )
    parser.add_argument(
        "--assert-exploit-recall",
        type=float,
        default=None,
        help="Fail if ast-merge-gate test-tampering exploit recall (0.0 to 1.0) is below this threshold.",
    )
    parser.add_argument(
        "--assert-min-reduction",
        type=float,
        default=None,
        help="Fail if ast-merge-gate test-file execution reduction (0.0 to 1.0) is below this threshold.",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.max_commits < 1:
        parser.error("--max-commits must be >= 1")
    return run_benchmark(
        emit_json=args.json,
        assert_recall=args.assert_recall,
        assert_exploit_recall=args.assert_exploit_recall,
        assert_min_reduction=args.assert_min_reduction,
        repo_path=args.repo,
        max_commits=args.max_commits,
    )


if __name__ == "__main__":
    raise SystemExit(main())
