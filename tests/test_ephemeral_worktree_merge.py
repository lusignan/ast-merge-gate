"""End-to-end tests for ephemeral detached worktree trial merges, skips, ruled_failing, and safety checks."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from ast_merge_gate.cli import run_gate
from ast_merge_gate.worktree import run_git


def _init_sample_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    run_git(repo, "init", "-b", "main", check=True)
    run_git(repo, "config", "user.name", "tester", check=True)
    run_git(repo, "config", "user.email", "tester@example.com", check=True)

    (repo / ".gitignore").write_text("data/\n.agents/state/\n__pycache__/\n", encoding="utf-8")
    (repo / "src" / "demo").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / "data").mkdir(parents=True)
    (repo / ".agents" / "state").mkdir(parents=True)

    # Ignored data file (must be linked into trial worktree and preserved after teardown)
    (repo / "data" / "fixture.txt").write_text("CACHE_OK\n", encoding="utf-8")
    # Excluded ignored state file (must NOT be linked into trial worktree)
    (repo / ".agents" / "state" / "local_only.txt").write_text("LOCAL_ONLY\n", encoding="utf-8")

    (repo / "src" / "demo" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "demo" / "calc.py").write_text(
        "def compute_total(x: int) -> int:\n    return x + 1\n\n"
        "def helper_other(x: int) -> int:\n    return x * 2\n",
        encoding="utf-8",
    )
    (repo / "tests" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "tests" / "test_calc.py").write_text(
        "import unittest\n"
        "from pathlib import Path\n"
        "from demo.calc import compute_total\n\n"
        "class TestCalc(unittest.TestCase):\n"
        "    def test_total_and_cache_link(self) -> None:\n"
        "        self.assertEqual(compute_total(5), 6)\n"
        "        self.assertEqual(Path('data/fixture.txt').read_text(encoding='utf-8').strip(), 'CACHE_OK')\n"
        "        self.assertFalse(Path('.agents/state/local_only.txt').exists())\n\n"
        "    @unittest.skip('baseline skip')\n"
        "    def test_baseline_skip(self) -> None:\n"
        "        self.assertTrue(False)\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_other.py").write_text(
        "import unittest\n"
        "from demo.calc import helper_other\n\n"
        "class TestOther(unittest.TestCase):\n"
        "    def test_other(self) -> None:\n"
        "        self.assertEqual(helper_other(3), 6)\n",
        encoding="utf-8",
    )
    (repo / ".agents" / "merge-gate.json").write_text(
        json.dumps({"min_free_ram_gb": 0.01}),
        encoding="utf-8",
    )

    run_git(repo, "add", ".gitignore", "src", "tests", ".agents/merge-gate.json", check=True)
    run_git(repo, "commit", "-m", "initial", check=True)


class TestEphemeralWorktreeMerge(unittest.TestCase):
    def test_ephemeral_merge_passes_preserves_cache_and_cleans_up(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            _init_sample_repo(repo)

            # Feature branch changes compute_total and test_calc expectation
            run_git(repo, "checkout", "-b", "feat-calc", check=True)
            (repo / "src" / "demo" / "calc.py").write_text(
                "def compute_total(x: int) -> int:\n    return x + 10\n\n"
                "def helper_other(x: int) -> int:\n    return x * 2\n",
                encoding="utf-8",
            )
            (repo / "tests" / "test_calc.py").write_text(
                (repo / "tests" / "test_calc.py").read_text(encoding="utf-8").replace(
                    "self.assertEqual(compute_total(5), 6)",
                    "self.assertEqual(compute_total(5), 15)",
                ),
                encoding="utf-8",
            )
            run_git(repo, "add", "src", "tests", check=True)
            run_git(repo, "commit", "-m", "update compute_total", check=True)
            run_git(repo, "checkout", "main", check=True)

            # Run both default mode and forced zero-dependency unittest mode
            for force_u in (False, True):
                report = run_gate(cwd=repo, branch="feat-calc", force_unittest=force_u)
                self.assertEqual(report.exit_code, 0, msg=f"force_unittest={force_u} report={report}")
                self.assertEqual(report.status, "PASS")
                assert report.plan is not None
                self.assertEqual(report.plan.selected, ("tests/test_calc.py",))
                self.assertIsNotNone(report.receipt_written)

            # Main checkout stays completely clean and ignored cache survives intact
            self.assertEqual(run_git(repo, "status", "--porcelain", check=True).stdout.strip(), "")
            self.assertEqual((repo / "data" / "fixture.txt").read_text(encoding="utf-8").strip(), "CACHE_OK")
            # No leaked sibling worktrees
            leftovers = [p for p in base.iterdir() if "-merge-gate-" in p.name]
            self.assertEqual(leftovers, [])
            wt_list = run_git(repo, "worktree", "list", "--porcelain", check=True).stdout
            self.assertEqual(wt_list.count("worktree "), 1)

    def test_merge_conflict_refuses_with_exit_2_and_cleans_up(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            _init_sample_repo(repo)

            run_git(repo, "checkout", "-b", "feat-conflict", check=True)
            (repo / "src" / "demo" / "calc.py").write_text(
                "def compute_total(x: int) -> int:\n    return x + 100\n",
                encoding="utf-8",
            )
            run_git(repo, "add", "src/demo/calc.py", check=True)
            run_git(repo, "commit", "-m", "branch edit", check=True)

            run_git(repo, "checkout", "main", check=True)
            (repo / "src" / "demo" / "calc.py").write_text(
                "def compute_total(x: int) -> int:\n    return x + 200\n",
                encoding="utf-8",
            )
            run_git(repo, "add", "src/demo/calc.py", check=True)
            run_git(repo, "commit", "-m", "main edit", check=True)

            report = run_gate(cwd=repo, branch="feat-conflict")
            self.assertEqual(report.exit_code, 2)
            self.assertEqual(report.status, "REFUSED")
            self.assertIn("src/demo/calc.py", report.conflicts)
            self.assertEqual([p for p in base.iterdir() if "-merge-gate-" in p.name], [])

    def test_new_skip_fails_closed_under_both_runners(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _init_sample_repo(repo)

            run_git(repo, "checkout", "-b", "feat-new-skip", check=True)
            (repo / "tests" / "test_other.py").write_text(
                "import unittest\n"
                "from demo.calc import helper_other\n\n"
                "class TestOther(unittest.TestCase):\n"
                "    @unittest.skip('silently disabled')\n"
                "    def test_other(self) -> None:\n"
                "        self.assertEqual(helper_other(3), 999)\n",
                encoding="utf-8",
            )
            run_git(repo, "add", "tests/test_other.py", check=True)
            run_git(repo, "commit", "-m", "add skip", check=True)
            run_git(repo, "checkout", "main", check=True)

            for force_u in (False, True):
                report = run_gate(cwd=repo, branch="feat-new-skip", force_unittest=force_u)
                self.assertEqual(report.exit_code, 1, msg=f"force_unittest={force_u} report={report}")
                self.assertEqual(report.status, "FAIL")
                self.assertTrue(any("NEW SKIP:" in item for item in report.new_skips))

    def test_ruled_failing_active_expired_and_stale(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _init_sample_repo(repo)

            run_git(repo, "checkout", "-b", "feat-fail", check=True)
            (repo / "tests" / "test_other.py").write_text(
                "import unittest\n"
                "from demo.calc import helper_other\n\n"
                "class TestOther(unittest.TestCase):\n"
                "    def test_other(self) -> None:\n"
                "        self.assertEqual(helper_other(3), 999)\n",
                encoding="utf-8",
            )
            run_git(repo, "add", "tests/test_other.py", check=True)
            run_git(repo, "commit", "-m", "failing test", check=True)
            run_git(repo, "checkout", "main", check=True)

            # 1. Active future exemption -> PASS
            (repo / ".agents" / "merge-gate.json").write_text(
                json.dumps({
                    "min_free_ram_gb": 0.01,
                    "ruled_failing": {
                        "tests/test_other.py::test_other": {
                            "reason": "Known migration issue #99",
                            "expires_on": "2099-12-31",
                        }
                    },
                }),
                encoding="utf-8",
            )
            rep_active = run_gate(cwd=repo, branch="feat-fail", force_unittest=True)
            self.assertEqual(rep_active.exit_code, 0)
            self.assertEqual(len(rep_active.exempted_failures), 1)

            # 2. Expired exemption -> FAIL
            (repo / ".agents" / "merge-gate.json").write_text(
                json.dumps({
                    "min_free_ram_gb": 0.01,
                    "ruled_failing": {
                        "tests/test_other.py::test_other": {
                            "reason": "Old migration issue #1",
                            "expires_on": "2020-01-01",
                        }
                    },
                }),
                encoding="utf-8",
            )
            rep_expired = run_gate(cwd=repo, branch="feat-fail", force_unittest=True)
            self.assertEqual(rep_expired.exit_code, 1)
            self.assertTrue(any("EXPIRED RULED_FAILING:" in f for f in rep_expired.failures))

            # 3. Stale exemption when test passes -> PASS with STALE notice
            run_git(repo, "checkout", "-b", "feat-pass", check=True)
            (repo / "src" / "demo" / "calc.py").write_text(
                "def compute_total(x: int) -> int:\n    return x + 1\n\n"
                "def helper_other(x: int) -> int:\n    return x + x\n",
                encoding="utf-8",
            )
            run_git(repo, "add", "src/demo/calc.py", check=True)
            run_git(repo, "commit", "-m", "equivalent helper_other", check=True)
            run_git(repo, "checkout", "main", check=True)

            rep_stale = run_gate(cwd=repo, branch="feat-pass", force_unittest=True)
            self.assertEqual(rep_stale.exit_code, 0)
            self.assertTrue(any("STALE RULED_FAILING:" in n for n in rep_stale.notices))

    def test_plain_function_tests_under_zero_dep_unittest_and_missing_always_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _init_sample_repo(repo)

            run_git(repo, "checkout", "-b", "feat-plain", check=True)
            (repo / "tests" / "test_plain.py").write_text(
                "from demo.calc import compute_total\n\n"
                "def test_plain_pass() -> None:\n"
                "    assert compute_total(2) == 3\n",
                encoding="utf-8",
            )
            run_git(repo, "add", "tests/test_plain.py", check=True)
            run_git(repo, "commit", "-m", "plain function test", check=True)
            run_git(repo, "checkout", "main", check=True)

            rep = run_gate(cwd=repo, branch="feat-plain", jobs=2, force_unittest=True)
            self.assertEqual(rep.exit_code, 0)
            self.assertEqual(rep.results[0].passed, ("tests/test_plain.py::test_plain_pass",))

            # Missing always_run fails closed with exit 1 and writes no PASS receipt
            (repo / ".agents" / "merge-gate.json").write_text(
                json.dumps({"min_free_ram_gb": 0.01, "always_run": ["tests/test_ghost.py"]}),
                encoding="utf-8",
            )
            rep_missing = run_gate(cwd=repo, branch="feat-plain", force_unittest=True)
            self.assertEqual(rep_missing.exit_code, 1)
            self.assertTrue(any("MISSING ALWAYS_RUN:" in f for f in rep_missing.failures))
            self.assertIsNone(rep_missing.receipt_written)

    def test_renamed_module_caught_via_no_renames(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _init_sample_repo(repo)

            run_git(repo, "checkout", "-b", "feat-rename", check=True)
            run_git(repo, "mv", "src/demo/calc.py", "src/demo/math_ops.py", check=True)
            run_git(repo, "commit", "-m", "rename calc module", check=True)
            run_git(repo, "checkout", "main", check=True)

            # Deleted old module triggers both test_calc.py and test_other.py and fails closed!
            rep = run_gate(cwd=repo, branch="feat-rename", force_unittest=True)
            self.assertEqual(rep.exit_code, 1)
            assert rep.plan is not None
            self.assertIn("tests/test_calc.py", rep.plan.selected)
            self.assertIn("tests/test_other.py", rep.plan.selected)

    def test_preflight_ram_and_active_driver_refusal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _init_sample_repo(repo)

            # Impossibly high min_free_ram_gb refuses execution (exit 2), while --list skips safety check
            (repo / ".agents" / "merge-gate.json").write_text(
                json.dumps({"min_free_ram_gb": 999999.0}),
                encoding="utf-8",
            )
            rep_refused = run_gate(cwd=repo, branch="main")
            self.assertEqual(rep_refused.exit_code, 2)
            self.assertEqual(rep_refused.status, "REFUSED")

            rep_list = run_gate(cwd=repo, branch="main", list_only=True)
            self.assertEqual(rep_list.exit_code, 0)
            self.assertEqual(rep_list.status, "LIST")

            # Active driver process detection on POSIX
            if os.name != "nt":
                (repo / ".agents" / "merge-gate.json").write_text(
                    json.dumps({
                        "min_free_ram_gb": 0.01,
                        "active_driver_patterns": ["synthetic_heavy_worker_token"],
                    }),
                    encoding="utf-8",
                )
                child = subprocess.Popen(
                    [sys.executable, "-c", "import time; time.sleep(30)", "synthetic_heavy_worker_token"],
                    cwd=str(repo),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                try:
                    rep_driver = run_gate(cwd=repo, branch="main")
                    self.assertEqual(rep_driver.exit_code, 2)
                    self.assertIn("active driver", rep_driver.refusal_reason.lower())
                finally:
                    child.terminate()
                    child.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
