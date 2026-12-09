#!/usr/bin/env python3
"""Synthetic 200-module / 300-test latency benchmark for ast-merge-gate."""
from __future__ import annotations

import argparse
import gc
import os
import platform
import statistics
import sys
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path

_SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from ast_merge_gate.config import MergeGateConfig  # noqa: E402
from ast_merge_gate.selector import SelectorIndex, select_tests_for_changes  # noqa: E402


def _percentile(values: Sequence[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = (len(ordered) - 1) * (pct / 100.0)
    lo = int(idx)
    hi = min(len(ordered) - 1, lo + 1)
    frac = idx - lo
    return ordered[lo] * (1.0 - frac) + ordered[hi] * frac


def _build_synthetic_repo(root: Path, *, num_modules: int = 200, num_tests: int = 300) -> dict[str, str]:
    """Create a synthetic Python repository with ``num_modules`` modules and ``num_tests`` tests."""
    pkg_dir = root / "src" / "synthpkg"
    tests_dir = root / "tests"
    pkg_dir.mkdir(parents=True, exist_ok=True)
    tests_dir.mkdir(parents=True, exist_ok=True)
    (pkg_dir / "__init__.py").write_text('"""Synthetic package."""\n', encoding="utf-8")
    (tests_dir / "__init__.py").write_text("", encoding="utf-8")

    sources: dict[str, str] = {}
    for i in range(num_modules):
        rel = f"src/synthpkg/mod_{i:03d}.py"
        code = (
            f'"""Module {i:03d}."""\n'
            f"FACTOR_{i:03d} = {i + 1}\n"
            f"K = {i % 7}\n\n"
            f"class Engine{i:03d}:\n"
            f'    """Engine class {i:03d}."""\n'
            f"    def __init__(self, scale: int = {i + 1}) -> None:\n"
            f"        self.scale = scale\n\n"
            f"    def compute_{i:03d}(self, value: int) -> int:\n"
            f"        return value * self.scale + FACTOR_{i:03d}\n\n"
            f"    def run(self, value: int) -> int:\n"
            f"        return value + 1\n\n"
            f"def transform_{i:03d}(items: list[int]) -> list[int]:\n"
            f"    return [x + FACTOR_{i:03d} for x in items]\n"
        )
        (root / rel).write_text(code, encoding="utf-8")
        sources[rel] = code

    (tests_dir / "helpers.py").write_text(
        '"""Shared 1-hop test helpers."""\n'
        "from synthpkg.mod_010 import transform_010\n\n"
        "def build_pipeline_sample() -> list[int]:\n"
        "    return transform_010([1, 2, 3])\n",
        encoding="utf-8",
    )

    for j in range(num_tests):
        mod_idx = j % num_modules
        extra_import = "from tests.helpers import build_pipeline_sample\n" if j in (5, 15, 25) else ""
        extra_call = "    assert build_pipeline_sample()\n" if j in (5, 15, 25) else ""
        test_code = (
            f"import unittest\n"
            f"from synthpkg.mod_{mod_idx:03d} import Engine{mod_idx:03d}, transform_{mod_idx:03d}\n"
            f"{extra_import}\n"
            f"class TestMod{j:03d}(unittest.TestCase):\n"
            f"    def test_case_{j:03d}(self) -> None:\n"
            f"        eng = Engine{mod_idx:03d}()\n"
            f"        assert eng.compute_{mod_idx:03d}(2) > 0\n"
            f"        assert transform_{mod_idx:03d}([1, 2])\n"
            f"{extra_call}"
        )
        (tests_dir / f"test_mod_{j:03d}.py").write_text(test_code, encoding="utf-8")

    return sources


def run_benchmark(
    *,
    iterations: int = 50,
    assert_p50_ms: float | None = None,
    assert_p99_ms: float | None = None,
) -> int:
    """Execute the synthetic benchmark and enforce optional p50/p99 latency thresholds."""
    cfg = MergeGateConfig()
    with tempfile.TemporaryDirectory(prefix="ast_merge_gate_bench_") as tmp:
        root = Path(tmp)
        sources = _build_synthetic_repo(root, num_modules=200, num_tests=300)

        # Prepare representative AST diff scenarios
        mod_003_old = sources["src/synthpkg/mod_003.py"]
        mod_003_doc = mod_003_old.replace('"""Module 003."""', '"""Updated module 003 doc."""')
        mod_003_fn = mod_003_old.replace("value * self.scale", "value * self.scale * 2")
        mod_010_old = sources["src/synthpkg/mod_010.py"]
        mod_010_helper = mod_010_old.replace("x + FACTOR_010", "x + FACTOR_010 + 5")
        mod_042_old = sources["src/synthpkg/mod_042.py"]
        mod_042_init = mod_042_old.replace("self.scale = scale", "self.scale = scale + 1")

        multi_diff = {
            "src/synthpkg/mod_003.py": (mod_003_old, mod_003_fn),
            "src/synthpkg/mod_010.py": (mod_010_old, mod_010_helper),
            "src/synthpkg/mod_042.py": (mod_042_old, mod_042_init),
        }
        doc_only_diff = {"src/synthpkg/mod_003.py": (mod_003_old, mod_003_doc)}

        # Warm OS page cache once before timing
        warm_index = SelectorIndex.build(root, cfg)
        plan_check = select_tests_for_changes(root, multi_diff, cfg, index=warm_index)
        assert "tests/test_mod_003.py" in plan_check.selected
        assert "tests/test_mod_005.py" in plan_check.selected
        assert "tests/test_mod_042.py" in plan_check.selected
        doc_plan = select_tests_for_changes(root, doc_only_diff, cfg, index=warm_index)
        assert len(doc_plan.selected) == 0

        cold_times_ms: list[float] = []
        warm_times_ms: list[float] = []
        doc_times_ms: list[float] = []

        cold_iters = max(10, min(iterations, 25))
        gc_was_enabled = gc.isenabled()
        gc.collect()
        gc.disable()
        try:
            for _ in range(cold_iters):
                t0 = time.perf_counter()
                idx = SelectorIndex.build(root, cfg)
                _ = select_tests_for_changes(root, multi_diff, cfg, index=idx)
                cold_times_ms.append((time.perf_counter() - t0) * 1000.0)
        finally:
            if gc_was_enabled:
                gc.enable()

        gc_was_enabled = gc.isenabled()
        gc.collect()
        gc.disable()
        try:
            for _ in range(iterations):
                t0 = time.perf_counter()
                _ = select_tests_for_changes(root, multi_diff, cfg, index=warm_index)
                warm_times_ms.append((time.perf_counter() - t0) * 1000.0)
        finally:
            if gc_was_enabled:
                gc.enable()

        gc_was_enabled = gc.isenabled()
        gc.collect()
        gc.disable()
        try:
            for _ in range(iterations):
                t0 = time.perf_counter()
                _ = select_tests_for_changes(root, doc_only_diff, cfg, index=warm_index)
                doc_times_ms.append((time.perf_counter() - t0) * 1000.0)
        finally:
            if gc_was_enabled:
                gc.enable()

    print(
        f"Environment: Python {platform.python_version()} | "
        f"{platform.system()} {platform.machine()} | CPUs={os.cpu_count() or 1} | "
        f"Synthetic repo: 200 modules, 300 tests, 1 helper module"
    )
    print()
    print("| Scenario | Iterations | p50 (ms) | p95 (ms) | p99 (ms) | max (ms) |")
    print("|---|---:|---:|---:|---:|---:|")

    rows = [
        ("cold_index_and_select (3 modules)", cold_iters, cold_times_ms),
        ("warm_ast_diff_and_select (3 modules)", iterations, warm_times_ms),
        ("warm_docstring_only_noop (1 module)", iterations, doc_times_ms),
    ]
    warm_summaries: list[tuple[str, float, float]] = []
    for row_idx, (label, count, samples) in enumerate(rows):
        p50 = statistics.median(samples)
        p95 = _percentile(samples, 95.0)
        p99 = _percentile(samples, 99.0)
        mx = max(samples)
        print(f"| {label} | {count} | {p50:.3f} | {p95:.3f} | {p99:.3f} | {mx:.3f} |")
        if row_idx >= 1:
            warm_summaries.append((label, p50, p99))

    # Gate assertions against the warm AST diff + reverse-index selection workloads.
    worst_p50_label, worst_p50, _ = max(warm_summaries, key=lambda item: item[1])
    worst_p99_label, _, worst_p99 = max(warm_summaries, key=lambda item: item[2])

    failed = False
    if assert_p50_ms is not None:
        if worst_p50 > assert_p50_ms:
            print(
                f"\nFAIL: '{worst_p50_label}' warm p50={worst_p50:.3f} ms "
                f"exceeded --assert-p50-ms {assert_p50_ms:.3f} ms",
                file=sys.stderr,
            )
            failed = True
        else:
            print(
                f"\nPASS: max warm p50={worst_p50:.3f} ms <= {assert_p50_ms:.3f} ms "
                f"(worst workload: {worst_p50_label})"
            )

    if assert_p99_ms is not None:
        if worst_p99 > assert_p99_ms:
            print(
                f"\nFAIL: '{worst_p99_label}' warm p99={worst_p99:.3f} ms "
                f"exceeded --assert-p99-ms {assert_p99_ms:.3f} ms",
                file=sys.stderr,
            )
            failed = True
        else:
            print(
                f"PASS: max warm p99={worst_p99:.3f} ms <= {assert_p99_ms:.3f} ms "
                f"(worst workload: {worst_p99_label})"
            )

    return 1 if failed else 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Benchmark ast-merge-gate AST diff and selector latency.")
    parser.add_argument("--iterations", type=int, default=50, help="Warm benchmark iteration count.")
    parser.add_argument("--assert-p50-ms", type=float, default=None, help="Fail if p50 exceeds threshold (ms).")
    parser.add_argument("--assert-p99-ms", type=float, default=None, help="Fail if p99 exceeds threshold (ms).")
    args = parser.parse_args(list(argv) if argv is not None else None)
    return run_benchmark(
        iterations=args.iterations,
        assert_p50_ms=args.assert_p50_ms,
        assert_p99_ms=args.assert_p99_ms,
    )


if __name__ == "__main__":
    raise SystemExit(main())
