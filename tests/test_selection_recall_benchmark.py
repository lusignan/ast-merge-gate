"""Unit tests verifying the per-category recall matrix and read-only git replay benchmark."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
BENCH_SCRIPT = REPO_ROOT / "benchmarks" / "bench_selection_recall.py"
BENCH_DIR = REPO_ROOT / "benchmarks"


def _bench_env() -> dict[str, str]:
    env = os.environ.copy()
    src_path = str(REPO_ROOT / "src")
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{src_path}{os.pathsep}{existing}" if existing else src_path
    return env


class TestSelectionRecallBenchmark(unittest.TestCase):
    def test_selection_recall_benchmark_cli_json_and_assertions(self) -> None:
        proc = subprocess.run(
            [
                sys.executable,
                str(BENCH_SCRIPT),
                "--json",
                "--repo",
                str(REPO_ROOT),
                "--assert-recall",
                "1.0",
                "--assert-exploit-recall",
                "1.0",
                "--assert-min-reduction",
                "0.80",
            ],
            cwd=str(REPO_ROOT),
            env=_bench_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"Benchmark failed (exit {proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )
        self.assertNotIn("\u2014", proc.stdout)
        self.assertNotIn("\u2013", proc.stdout)

        data = json.loads(proc.stdout)
        self.assertEqual(data["repo_layout"]["source_modules"], 60)
        self.assertEqual(data["repo_layout"]["helper_modules"], 20)
        self.assertEqual(data["repo_layout"]["test_files"], 60)

        workload = data["workload"]
        self.assertEqual(workload["total_commits"], 100)
        self.assertEqual(workload["non_semantic_commits"], 25)
        self.assertEqual(workload["direct_regression_commits"], 45)
        self.assertEqual(workload["helper_regression_commits"], 20)
        self.assertEqual(workload["test_tampering_commits"], 7)
        self.assertEqual(workload["config_trigger_commits"], 3)
        self.assertEqual(workload["tampered_tests_fake_green_count"], 7)

        scope_boundary = data["scope_boundary"]
        self.assertIn("1-hop", scope_boundary)
        self.assertIn("always_run", scope_boundary)
        self.assertIn("full_suite_trigger_globs", scope_boundary)

        # Part A: per-category matrix verification across all 5 change classes.
        cats = data["per_category"]
        self.assertEqual(
            list(cats.keys()),
            [
                "non_semantic",
                "direct_regression",
                "helper_regression",
                "test_tampering",
                "config_trigger",
            ],
        )

        non_sem = cats["non_semantic"]
        self.assertEqual(non_sem["commits"], 25)
        self.assertEqual(non_sem["full_suite"]["test_executions"], 1500)
        self.assertEqual(non_sem["full_suite"]["hits"], 0)
        self.assertEqual(non_sem["naive_filename"]["test_executions"], 20)
        self.assertEqual(non_sem["naive_filename"]["hits"], 5)
        self.assertEqual(non_sem["ast_merge_gate"]["test_executions"], 0)
        self.assertEqual(non_sem["ast_merge_gate"]["hits"], 25)
        self.assertEqual(non_sem["ast_merge_gate"]["rate"], 1.0)

        direct = cats["direct_regression"]
        self.assertEqual(direct["commits"], 45)
        self.assertEqual(direct["full_suite"]["hits"], 45)
        self.assertEqual(direct["full_suite"]["test_executions"], 2700)
        self.assertEqual(direct["naive_filename"]["hits"], 45)
        self.assertEqual(direct["naive_filename"]["test_executions"], 45)
        self.assertEqual(direct["ast_merge_gate"]["hits"], 45)
        self.assertEqual(direct["ast_merge_gate"]["test_executions"], 45)

        helper = cats["helper_regression"]
        self.assertEqual(helper["commits"], 20)
        self.assertEqual(helper["full_suite"]["hits"], 20)
        self.assertEqual(helper["full_suite"]["test_executions"], 1200)
        self.assertEqual(helper["naive_filename"]["hits"], 0)
        self.assertEqual(helper["naive_filename"]["missed"], 20)
        self.assertEqual(helper["naive_filename"]["test_executions"], 0)
        self.assertEqual(helper["ast_merge_gate"]["hits"], 20)
        self.assertEqual(helper["ast_merge_gate"]["missed"], 0)
        self.assertEqual(helper["ast_merge_gate"]["test_executions"], 20)

        tampering = cats["test_tampering"]
        self.assertEqual(tampering["commits"], 7)
        self.assertEqual(tampering["full_suite"]["hits"], 0)
        self.assertEqual(tampering["full_suite"]["test_executions"], 420)
        self.assertEqual(tampering["naive_filename"]["hits"], 0)
        self.assertEqual(tampering["naive_filename"]["test_executions"], 7)
        self.assertEqual(tampering["ast_merge_gate"]["hits"], 7)
        self.assertEqual(tampering["ast_merge_gate"]["rate"], 1.0)
        self.assertEqual(tampering["ast_merge_gate"]["test_executions"], 7)

        cfg_trig = cats["config_trigger"]
        self.assertEqual(cfg_trig["commits"], 3)
        self.assertEqual(cfg_trig["full_suite"]["hits"], 3)
        self.assertEqual(cfg_trig["full_suite"]["test_executions"], 180)
        self.assertEqual(cfg_trig["naive_filename"]["hits"], 0)
        self.assertEqual(cfg_trig["naive_filename"]["test_executions"], 0)
        self.assertEqual(cfg_trig["ast_merge_gate"]["hits"], 3)
        self.assertEqual(cfg_trig["ast_merge_gate"]["test_executions"], 180)

        full = data["strategies"]["full_suite"]
        naive = data["strategies"]["naive_filename"]
        gate = data["strategies"]["ast_merge_gate"]

        self.assertEqual(full["test_executions"], 6000)
        self.assertEqual(full["regressions_caught"], 65)
        self.assertEqual(full["exploits_blocked"], 0)
        self.assertEqual(full["non_semantic_executions"], 1500)

        self.assertEqual(naive["regressions_caught"], 45)
        self.assertEqual(naive["helper_regressions_caught"], 0)
        self.assertEqual(naive["escaped_breaking_merges"], 20)
        self.assertEqual(naive["exploits_blocked"], 0)
        self.assertGreater(naive["non_semantic_executions"], 0)

        self.assertEqual(gate["non_semantic_executions"], 0)
        self.assertEqual(gate["regressions_caught"], 65)
        self.assertEqual(gate["direct_regressions_caught"], 45)
        self.assertEqual(gate["helper_regressions_caught"], 20)
        self.assertEqual(gate["escaped_breaking_merges"], 0)
        self.assertEqual(gate["regression_recall"], 1.0)
        self.assertEqual(gate["exploits_blocked"], 7)
        self.assertEqual(gate["exploit_recall"], 1.0)
        self.assertEqual(gate["config_full_suite_triggers"], 3)
        self.assertGreaterEqual(gate["test_reduction"], 0.80)

        self.assertEqual(data["overhead_ms"]["exploit_false_positives"], 0)
        self.assertGreater(data["overhead_ms"]["total_100_commits_ms"], 0.0)
        self.assertTrue(data["assertions"]["passed"])
        self.assertEqual(data["assertions"]["failures"], [])

        # Part B: read-only real git commit-history replay against ast-merge-gate itself.
        replay = data["git_replay"]
        self.assertIsNotNone(replay)
        self.assertEqual(replay["repo_name"], REPO_ROOT.name)
        self.assertGreaterEqual(replay["total_history_commits"], 10)
        self.assertGreaterEqual(replay["commits_analyzed"], 9)
        self.assertGreaterEqual(replay["test_files"], 5)
        self.assertEqual(
            replay["full_suite_executions"],
            replay["commits_analyzed"] * replay["test_files"],
        )
        self.assertEqual(
            replay["zero_test_commits"] + replay["subset_commits"] + replay["full_suite_commits"],
            replay["commits_analyzed"],
        )
        self.assertEqual(
            replay["full_suite_trigger_commits"] + replay["full_suite_symbol_reach_commits"],
            replay["full_suite_commits"],
        )
        self.assertGreaterEqual(replay["zero_test_commits"], 1)
        self.assertGreaterEqual(replay["full_suite_trigger_commits"], 1)
        self.assertGreater(replay["ast_merge_gate_executions"], 0)
        self.assertLess(replay["ast_merge_gate_executions"], replay["full_suite_executions"])
        self.assertGreater(replay["test_reduction"], 0.0)
        self.assertEqual(len(replay["commits"]), replay["commits_analyzed"])
        for entry in replay["commits"]:
            self.assertIn(
                entry["bucket"],
                {"zero_tests", "strict_subset", "full_suite_trigger", "full_suite_reach"},
            )
            self.assertGreaterEqual(entry["selected_tests"], 0)
            self.assertLessEqual(entry["selected_tests"], entry["total_test_files"])

    def test_git_history_replay_max_commits_and_markdown_output(self) -> None:
        proc = subprocess.run(
            [
                sys.executable,
                str(BENCH_SCRIPT),
                "--repo",
                str(REPO_ROOT),
                "--max-commits",
                "5",
                "--assert-recall",
                "1.0",
                "--assert-exploit-recall",
                "1.0",
                "--assert-min-reduction",
                "0.80",
            ],
            cwd=str(REPO_ROOT),
            env=_bench_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"Markdown benchmark failed (exit {proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )
        self.assertNotIn("\u2014", proc.stdout)
        self.assertNotIn("\u2013", proc.stdout)
        self.assertIn("### Part A: Per-Category Fault, Exploit & Skip Matrix", proc.stdout)
        self.assertIn("### Part B: Real Git Commit-History Replay", proc.stdout)
        self.assertIn("5 parent->child transitions", proc.stdout)
        self.assertIn("Scope Boundary:", proc.stdout)
        self.assertIn("0/20 (0.0%, 20 escaped; 0 runs)", proc.stdout)
        self.assertIn("**7/7 (100.0%, 0 FP; 7 runs)**", proc.stdout)

        # Direct unit verification of replay_git_history --max-commits cap and error path.
        added_bench = str(BENCH_DIR) not in sys.path
        if added_bench:
            sys.path.insert(0, str(BENCH_DIR))
        try:
            import bench_selection_recall as bsr

            capped = bsr.replay_git_history(REPO_ROOT, max_commits=5)
            self.assertEqual(capped["commits_analyzed"], 5)
            self.assertEqual(len(capped["commits"]), 5)
            self.assertEqual(capped["full_suite_executions"], 5 * capped["test_files"])

            with tempfile.TemporaryDirectory(prefix="amg_") as tmp, self.assertRaises(bsr.WorktreeError):
                bsr.replay_git_history(Path(tmp), max_commits=5)
        finally:
            if added_bench and str(BENCH_DIR) in sys.path:
                sys.path.remove(str(BENCH_DIR))


if __name__ == "__main__":
    unittest.main()
