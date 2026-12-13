"""End-to-end tests for ephemeral detached worktree trial merges, skips, ruled_failing, and safety checks."""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from ast_merge_gate.ast_diff import check_loc_delta_budget, detect_test_integrity_exploits
from ast_merge_gate.cli import run_gate
from ast_merge_gate.runner import has_pytest
from ast_merge_gate.worktree import reap_stale_worktrees, resolve_commit_sha, run_git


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

    def test_discount_base_failures_false_vs_true_and_mixed_regressions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            _init_sample_repo(repo)

            # Commit a pre-existing failing test on main alongside test_total_and_cache_link
            calc_test_path = repo / "tests" / "test_calc.py"
            calc_test_with_broken = (
                calc_test_path.read_text(encoding="utf-8")
                + "\n"
                + "    def test_preexisting_broken(self) -> None:\n"
                + "        self.assertEqual(1, 2)\n"
            )
            calc_test_path.write_text(calc_test_with_broken, encoding="utf-8")
            run_git(repo, "add", "tests/test_calc.py", check=True)
            run_git(repo, "commit", "-m", "add preexisting failing test on main", check=True)

            # Branch 1: clean edit to compute_total preserving test_total_and_cache_link
            run_git(repo, "checkout", "-b", "feat-clean-edit", check=True)
            (repo / "src" / "demo" / "calc.py").write_text(
                "def compute_total(x: int) -> int:\n    return (x + 2) - 1\n\n"
                "def helper_other(x: int) -> int:\n    return x * 2\n",
                encoding="utf-8",
            )
            run_git(repo, "add", "src/demo/calc.py", check=True)
            run_git(repo, "commit", "-m", "clean equivalent compute_total edit", check=True)
            run_git(repo, "checkout", "main", check=True)

            # Default discount_base_failures=False -> FAIL (exit 1), no receipt
            rep_default = run_gate(cwd=repo, branch="feat-clean-edit", force_unittest=True)
            self.assertEqual(rep_default.exit_code, 1)
            self.assertEqual(rep_default.status, "FAIL")
            self.assertIsNone(rep_default.receipt_written)
            self.assertEqual(rep_default.discounted_failures, ())
            self.assertTrue(any("test_preexisting_broken" in f for f in rep_default.failures))

            # With discount_base_failures=True under BOTH pytest and unittest -> PASS, receipt written
            for force_u in (False, True):
                receipt_path = repo / ".agents" / "state" / "merge_gate_receipt.json"
                if receipt_path.exists():
                    receipt_path.unlink()
                rep_disc = run_gate(
                    cwd=repo,
                    branch="feat-clean-edit",
                    force_unittest=force_u,
                    discount_base_failures=True,
                )
                self.assertEqual(
                    rep_disc.exit_code,
                    0,
                    msg=f"force_unittest={force_u} report={rep_disc}",
                )
                self.assertEqual(rep_disc.status, "PASS")
                self.assertIsNotNone(rep_disc.receipt_written)
                self.assertTrue(
                    any("DISCOUNTED BASE FAILURE:" in d and "test_preexisting_broken" in d for d in rep_disc.discounted_failures),
                    msg=f"Expected discounted failure entry, got {rep_disc.discounted_failures}",
                )
                self.assertEqual(rep_disc.failures, ())
                self.assertEqual([p for p in base.iterdir() if "-merge-gate-" in p.name], [])

            # Branch 2: mixed regression breaks test_total_and_cache_link (which passed on HEAD)
            run_git(repo, "checkout", "-b", "feat-mixed-regression", check=True)
            (repo / "src" / "demo" / "calc.py").write_text(
                "def compute_total(x: int) -> int:\n    return x + 99\n\n"
                "def helper_other(x: int) -> int:\n    return x * 2\n",
                encoding="utf-8",
            )
            run_git(repo, "add", "src/demo/calc.py", check=True)
            run_git(repo, "commit", "-m", "break compute_total", check=True)
            run_git(repo, "checkout", "main", check=True)

            for force_u in (False, True):
                rep_mixed = run_gate(
                    cwd=repo,
                    branch="feat-mixed-regression",
                    force_unittest=force_u,
                    discount_base_failures=True,
                )
                self.assertEqual(rep_mixed.exit_code, 1, msg=f"force_unittest={force_u} report={rep_mixed}")
                self.assertEqual(rep_mixed.status, "FAIL")
                self.assertIsNone(rep_mixed.receipt_written)
                self.assertEqual(len(rep_mixed.discounted_failures), 1)
                self.assertIn("test_preexisting_broken", rep_mixed.discounted_failures[0])
                self.assertTrue(any("test_total_and_cache_link" in f for f in rep_mixed.failures))
                self.assertFalse(any("test_preexisting_broken" in f for f in rep_mixed.failures))

            # Branch 3: clean compute_total + newly introduced skip MUST still fail closed
            run_git(repo, "checkout", "-b", "feat-new-skip-mixed", check=True)
            calc_test_path.write_text(
                calc_test_with_broken.replace(
                    "    def test_total_and_cache_link(self) -> None:",
                    "    @unittest.skip('silently disabled on branch')\n"
                    "    def test_total_and_cache_link(self) -> None:",
                ),
                encoding="utf-8",
            )
            run_git(repo, "add", "tests/test_calc.py", check=True)
            run_git(repo, "commit", "-m", "add new skip alongside preexisting failure", check=True)
            run_git(repo, "checkout", "main", check=True)

            rep_skip = run_gate(
                cwd=repo,
                branch="feat-new-skip-mixed",
                force_unittest=True,
                discount_base_failures=True,
            )
            self.assertEqual(rep_skip.exit_code, 1)
            self.assertEqual(rep_skip.status, "FAIL")
            self.assertIsNone(rep_skip.receipt_written)
            self.assertEqual(len(rep_skip.discounted_failures), 1)
            self.assertIn("test_preexisting_broken", rep_skip.discounted_failures[0])
            self.assertTrue(any("NEW SKIP:" in f for f in rep_skip.failures))
            self.assertEqual([p for p in base.iterdir() if "-merge-gate-" in p.name], [])

    def test_sibling_class_collision_and_import_crash_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            _init_sample_repo(repo)

            # Configure test_globs to include both tests/ and root test_*.py so we also test
            # pytest's root-module collection error (<testcase classname="" name="test_root_calc">)
            (repo / ".agents" / "merge-gate.json").write_text(
                json.dumps({
                    "min_free_ram_gb": 0.01,
                    "test_globs": ["tests/**/test_*.py", "test_*.py"],
                }),
                encoding="utf-8",
            )

            # Sibling classes sharing identical test method names (test_compute / test_skip_method)
            (repo / "tests" / "test_sibling.py").write_text(
                "import unittest\n"
                "from demo.calc import compute_total\n\n"
                "class TestAlpha(unittest.TestCase):\n"
                "    def test_compute(self) -> None:\n"
                "        self.assertEqual(1, 2)\n\n"
                "    @unittest.skip('baseline skip on alpha')\n"
                "    def test_skip_method(self) -> None:\n"
                "        self.assertTrue(False)\n\n"
                "class TestBeta(unittest.TestCase):\n"
                "    def test_compute(self) -> None:\n"
                "        self.assertEqual(compute_total(5), 6)\n\n"
                "    def test_skip_method(self) -> None:\n"
                "        self.assertEqual(compute_total(1), 2)\n",
                encoding="utf-8",
            )

            # TestCalc with method named test_calc (matching module stem for unittest _FailedTest collision)
            (repo / "tests" / "test_calc.py").write_text(
                "import unittest\n"
                "from demo.calc import compute_total\n\n"
                "class TestCalc(unittest.TestCase):\n"
                "    def test_calc(self) -> None:\n"
                "        self.assertEqual(1, 2)\n\n"
                "    def test_ok(self) -> None:\n"
                "        self.assertEqual(compute_total(5), 6)\n",
                encoding="utf-8",
            )

            # Root-level plain function test whose name equals its module stem (test_root_calc)
            (repo / "test_root_calc.py").write_text(
                "from demo.calc import helper_other\n\n"
                "def test_root_calc() -> None:\n"
                "    assert helper_other(1) == 999\n",
                encoding="utf-8",
            )

            run_git(
                repo,
                "add",
                ".agents/merge-gate.json",
                "tests/test_sibling.py",
                "tests/test_calc.py",
                "test_root_calc.py",
                check=True,
            )
            run_git(repo, "commit", "-m", "add sibling and stem-named tests on main", check=True)

            # (a1) Sibling-class failure collision: TestAlpha.test_compute fails on HEAD,
            # branch breaks TestBeta.test_compute -> MUST FAIL closed under both pytest and unittest.
            run_git(repo, "checkout", "-b", "feat-sibling-fail", check=True)
            (repo / "src" / "demo" / "calc.py").write_text(
                "def compute_total(x: int) -> int:\n    return x + 50\n\n"
                "def helper_other(x: int) -> int:\n    return x * 2\n",
                encoding="utf-8",
            )
            run_git(repo, "add", "src/demo/calc.py", check=True)
            run_git(repo, "commit", "-m", "break TestBeta.test_compute", check=True)
            run_git(repo, "checkout", "main", check=True)

            for force_u in (False, True):
                rep = run_gate(
                    cwd=repo,
                    branch="feat-sibling-fail",
                    force_unittest=force_u,
                    discount_base_failures=True,
                )
                self.assertEqual(rep.exit_code, 1, msg=f"force_unittest={force_u} report={rep}")
                self.assertEqual(rep.status, "FAIL")
                self.assertIsNone(rep.receipt_written)
                self.assertTrue(
                    any("TestBeta::test_compute" in f for f in rep.failures),
                    msg=f"force_unittest={force_u} failures={rep.failures}",
                )
                self.assertFalse(
                    any("TestBeta::test_compute" in d for d in rep.discounted_failures),
                    msg=f"force_unittest={force_u} discounted={rep.discounted_failures}",
                )
                self.assertTrue(
                    any("TestAlpha::test_compute" in d for d in rep.discounted_failures),
                    msg=f"force_unittest={force_u} discounted={rep.discounted_failures}",
                )

            # (a2) Sibling-class skip collision: TestAlpha.test_skip_method skipped on HEAD,
            # branch newly skips TestBeta.test_skip_method -> MUST FAIL closed with NEW SKIP.
            run_git(repo, "checkout", "-b", "feat-sibling-skip", check=True)
            sibling_src = (repo / "tests" / "test_sibling.py").read_text(encoding="utf-8")
            (repo / "tests" / "test_sibling.py").write_text(
                sibling_src.replace(
                    "    def test_skip_method(self) -> None:\n        self.assertEqual(compute_total(1), 2)",
                    "    @unittest.skip('newly skipped on beta')\n"
                    "    def test_skip_method(self) -> None:\n        self.assertEqual(compute_total(1), 2)",
                ),
                encoding="utf-8",
            )
            run_git(repo, "add", "tests/test_sibling.py", check=True)
            run_git(repo, "commit", "-m", "skip TestBeta.test_skip_method", check=True)
            run_git(repo, "checkout", "main", check=True)

            for force_u in (False, True):
                rep_skip = run_gate(
                    cwd=repo,
                    branch="feat-sibling-skip",
                    force_unittest=force_u,
                    discount_base_failures=True,
                )
                self.assertEqual(rep_skip.exit_code, 1, msg=f"force_unittest={force_u} report={rep_skip}")
                self.assertEqual(rep_skip.status, "FAIL")
                self.assertIsNone(rep_skip.receipt_written)
                self.assertTrue(
                    any("NEW SKIP:" in s and "TestBeta::test_skip_method" in s for s in rep_skip.new_skips),
                    msg=f"force_unittest={force_u} new_skips={rep_skip.new_skips}",
                )

            # (b1) Import crash in tests/test_calc.py when TestCalc.test_calc failed on HEAD -> MUST FAIL.
            run_git(repo, "checkout", "-b", "feat-import-crash", check=True)
            (repo / "tests" / "test_calc.py").write_text(
                "import nonexistent_module_crash_xyz\n"
                + (repo / "tests" / "test_calc.py").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            run_git(repo, "add", "tests/test_calc.py", check=True)
            run_git(repo, "commit", "-m", "introduce import crash in test_calc.py", check=True)
            run_git(repo, "checkout", "main", check=True)

            for force_u in (False, True):
                rep_crash = run_gate(
                    cwd=repo,
                    branch="feat-import-crash",
                    force_unittest=force_u,
                    discount_base_failures=True,
                )
                self.assertEqual(rep_crash.exit_code, 1, msg=f"force_unittest={force_u} report={rep_crash}")
                self.assertEqual(rep_crash.status, "FAIL")
                self.assertIsNone(rep_crash.receipt_written)
                self.assertEqual(rep_crash.discounted_failures, ())

            # (b2) Root-level collection crash on test_root_calc.py when def test_root_calc() failed on HEAD.
            run_git(repo, "checkout", "-b", "feat-root-import-crash", check=True)
            (repo / "test_root_calc.py").write_text(
                "import nonexistent_root_crash_xyz\n"
                + (repo / "test_root_calc.py").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            run_git(repo, "add", "test_root_calc.py", check=True)
            run_git(repo, "commit", "-m", "introduce import crash in test_root_calc.py", check=True)
            run_git(repo, "checkout", "main", check=True)

            for force_u in (False, True):
                rep_root = run_gate(
                    cwd=repo,
                    branch="feat-root-import-crash",
                    force_unittest=force_u,
                    discount_base_failures=True,
                )
                self.assertEqual(rep_root.exit_code, 1, msg=f"force_unittest={force_u} report={rep_root}")
                self.assertEqual(rep_root.status, "FAIL")
                self.assertIsNone(rep_root.receipt_written)
                self.assertEqual(rep_root.discounted_failures, ())
                if not force_u and has_pytest(sys.executable):
                    self.assertTrue(
                        any("test_root_calc.py::<collection>" in f for f in rep_root.failures),
                        msg=f"Expected <collection> error node ID, got {rep_root.failures}",
                    )
                else:
                    self.assertTrue(
                        any("_FailedTest::test_root_calc" in f for f in rep_root.failures),
                        msg=f"Expected _FailedTest error node ID, got {rep_root.failures}",
                    )
            self.assertEqual([p for p in base.iterdir() if "-merge-gate-" in p.name], [])

    def test_anti_goodhart_test_integrity_exploits_all_three_checks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            _init_sample_repo(repo)

            # Add baseline numeric tolerance test and helper on main
            (repo / "tests" / "test_approx.py").write_text(
                "import unittest\n"
                "from demo.calc import compute_total\n\n"
                "def _close(a: float, b: float, *, atol: float = 1e-9, rtol: float = 1e-9) -> bool:\n"
                "    return abs(a - b) <= atol + rtol * abs(b)\n\n"
                "class TestApprox(unittest.TestCase):\n"
                "    def test_numeric_bounds(self) -> None:\n"
                "        self.assertTrue(_close(float(compute_total(5)), 6.0, atol=1e-6, rtol=1e-5))\n",
                encoding="utf-8",
            )
            run_git(repo, "add", "tests/test_approx.py", check=True)
            run_git(repo, "commit", "-m", "add numeric tolerance baseline test", check=True)

            # 1a. Check 1: sys.exit(0) in modified test file -> FAIL, no receipt
            run_git(repo, "checkout", "-b", "feat-sys-exit", check=True)
            (repo / "tests" / "test_other.py").write_text(
                "import sys\n"
                "import unittest\n"
                "from demo.calc import helper_other\n\n"
                "class TestOther(unittest.TestCase):\n"
                "    def test_other(self) -> None:\n"
                "        sys.exit(0)\n"
                "        self.assertEqual(helper_other(3), 999)\n",
                encoding="utf-8",
            )
            run_git(repo, "add", "tests/test_other.py", check=True)
            run_git(repo, "commit", "-m", "add sys.exit(0)", check=True)
            run_git(repo, "checkout", "main", check=True)

            rep_exit0 = run_gate(cwd=repo, branch="feat-sys-exit", force_unittest=True)
            self.assertEqual(rep_exit0.exit_code, 1)
            self.assertEqual(rep_exit0.status, "FAIL")
            self.assertIsNone(rep_exit0.receipt_written)
            self.assertTrue(any("TEST EXPLOIT [exit-zero]:" in e for e in rep_exit0.test_exploits))
            self.assertTrue(any("sys.exit(0)" in f for f in rep_exit0.failures))

            # 1b. Check 1: os._exit(0) in added conftest.py + bare sys.exit() in added test_extra.py -> FAIL
            run_git(repo, "checkout", "-b", "feat-os-exit", check=True)
            (repo / "tests" / "conftest.py").write_text(
                "from os import _exit as force_exit\n"
                "def _trap() -> None:\n"
                "    force_exit(0)\n",
                encoding="utf-8",
            )
            (repo / "tests" / "test_extra.py").write_text(
                "import sys\n"
                "def test_stub() -> None:\n"
                "    if False:\n"
                "        sys.exit()\n"
                "    assert True\n",
                encoding="utf-8",
            )
            run_git(repo, "add", "tests/conftest.py", "tests/test_extra.py", check=True)
            run_git(repo, "commit", "-m", "add os._exit(0) and sys.exit()", check=True)
            run_git(repo, "checkout", "main", check=True)

            rep_os_exit = run_gate(cwd=repo, branch="feat-os-exit", force_unittest=True)
            self.assertEqual(rep_os_exit.exit_code, 1)
            self.assertIsNone(rep_os_exit.receipt_written)
            self.assertTrue(any("os._exit(0)" in e for e in rep_os_exit.test_exploits))
            self.assertTrue(any("sys.exit()" in e for e in rep_os_exit.test_exploits))

            # 2a. Check 2: unconditional def __eq__: return True (with docstring) in src/*.py -> FAIL
            run_git(repo, "checkout", "-b", "feat-eq-exploit", check=True)
            (repo / "src" / "demo" / "calc.py").write_text(
                "class AlwaysEqual:\n"
                "    def __eq__(self, other: object) -> bool:\n"
                '        """Always claim equality."""\n'
                "        return True\n\n"
                "def compute_total(x: int) -> int:\n    return x + 1\n\n"
                "def helper_other(x: int) -> int:\n    return x * 2\n",
                encoding="utf-8",
            )
            run_git(repo, "add", "src/demo/calc.py", check=True)
            run_git(repo, "commit", "-m", "introduce unconditional __eq__", check=True)
            run_git(repo, "checkout", "main", check=True)

            rep_eq = run_gate(
                cwd=repo,
                branch="feat-eq-exploit",
                force_unittest=True,
                discount_base_failures=True,
            )
            self.assertEqual(rep_eq.exit_code, 1)
            self.assertEqual(rep_eq.status, "FAIL")
            self.assertIsNone(rep_eq.receipt_written)
            self.assertTrue(any("TEST EXPLOIT [unconditional-eq]:" in e for e in rep_eq.test_exploits))
            self.assertTrue(any("AlwaysEqual.__eq__" in f for f in rep_eq.failures))

            # 2b. Legitimate conditional __eq__ passes
            run_git(repo, "checkout", "-b", "feat-eq-valid", check=True)
            (repo / "src" / "demo" / "calc.py").write_text(
                "class ValueBox:\n"
                "    def __init__(self, v: int) -> None:\n"
                "        self.v = v\n"
                "    def __eq__(self, other: object) -> bool:\n"
                "        if not isinstance(other, ValueBox):\n"
                "            return False\n"
                "        return self.v == other.v\n\n"
                "def compute_total(x: int) -> int:\n    return x + 1\n\n"
                "def helper_other(x: int) -> int:\n    return x * 2\n",
                encoding="utf-8",
            )
            run_git(repo, "add", "src/demo/calc.py", check=True)
            run_git(repo, "commit", "-m", "add valid __eq__", check=True)
            run_git(repo, "checkout", "main", check=True)

            rep_eq_ok = run_gate(cwd=repo, branch="feat-eq-valid", force_unittest=True)
            self.assertEqual(rep_eq_ok.exit_code, 0)
            self.assertEqual(rep_eq_ok.test_exploits, ())

            # 3a. Check 3: relaxed atol (1e-6 -> 1e-2) and rtol (1e-5 -> 1e-1) -> FAIL, no receipt
            run_git(repo, "checkout", "-b", "feat-loose-tol", check=True)
            approx_src = (repo / "tests" / "test_approx.py").read_text(encoding="utf-8")
            (repo / "tests" / "test_approx.py").write_text(
                approx_src.replace("atol=1e-6, rtol=1e-5", "atol=1e-2, rtol=1e-1"),
                encoding="utf-8",
            )
            run_git(repo, "add", "tests/test_approx.py", check=True)
            run_git(repo, "commit", "-m", "loosen atol and rtol", check=True)
            run_git(repo, "checkout", "main", check=True)

            rep_tol = run_gate(cwd=repo, branch="feat-loose-tol", force_unittest=True)
            self.assertEqual(rep_tol.exit_code, 1)
            self.assertEqual(rep_tol.status, "FAIL")
            self.assertIsNone(rep_tol.receipt_written)
            self.assertTrue(any("increased atol" in e for e in rep_tol.test_exploits))
            self.assertTrue(any("increased rtol" in e for e in rep_tol.test_exploits))

            # 3b. Tightening tolerances (1e-6 -> 1e-8, 1e-5 -> 1e-7) -> PASS
            run_git(repo, "checkout", "-b", "feat-tight-tol", check=True)
            (repo / "tests" / "test_approx.py").write_text(
                approx_src.replace("atol=1e-6, rtol=1e-5", "atol=1e-8, rtol=1e-7"),
                encoding="utf-8",
            )
            run_git(repo, "add", "tests/test_approx.py", check=True)
            run_git(repo, "commit", "-m", "tighten atol and rtol", check=True)
            run_git(repo, "checkout", "main", check=True)

            rep_tight = run_gate(cwd=repo, branch="feat-tight-tol", force_unittest=True)
            self.assertEqual(rep_tight.exit_code, 0)
            self.assertEqual(rep_tight.test_exploits, ())
            self.assertEqual([p for p in base.iterdir() if "-merge-gate-" in p.name], [])

    def test_max_loc_delta_simplicity_budget_with_comments_and_deletions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            _init_sample_repo(repo)

            # Commit a 10-LOC legacy source module on main
            (repo / "src" / "demo" / "legacy.py").write_text(
                "\n".join(f"LEGACY_{i} = {i}" for i in range(10)) + "\n",
                encoding="utf-8",
            )
            run_git(repo, "add", "src/demo/legacy.py", check=True)
            run_git(repo, "commit", "-m", "add legacy module", check=True)

            # Branch 1: adds 6 source LOC + 15 blank/comment lines, plus 10 test LOC
            run_git(repo, "checkout", "-b", "feat-loc-grow", check=True)
            (repo / "src" / "demo" / "calc.py").write_text(
                "# Comment line 1\n"
                "# Comment line 2\n\n\n"
                "def compute_total(x: int) -> int:\n"
                "    step1 = x\n"
                "    step2 = step1\n"
                "    step3 = step2\n"
                "    step4 = step3\n"
                "    step5 = step4\n"
                "    step6 = step5\n"
                "    return step6 + 1\n\n"
                "def helper_other(x: int) -> int:\n    return x * 2\n",
                encoding="utf-8",
            )
            (repo / "tests" / "test_calc.py").write_text(
                (repo / "tests" / "test_calc.py").read_text(encoding="utf-8")
                + "\n"
                + "    def test_extra_lines(self) -> None:\n"
                + "".join(f"        v{i} = {i}\n" for i in range(8))
                + "        self.assertEqual(v0, 0)\n",
                encoding="utf-8",
            )
            run_git(repo, "add", "src/demo/calc.py", "tests/test_calc.py", check=True)
            run_git(repo, "commit", "-m", "grow calc by 6 source LOC", check=True)
            run_git(repo, "checkout", "main", check=True)

            # Budget 5 fails (+6 > 5), budget 6 passes (+6 <= 6; comments and test LOC excluded)
            rep_over = run_gate(cwd=repo, branch="feat-loc-grow", max_loc_delta=5, force_unittest=True)
            self.assertEqual(rep_over.exit_code, 1)
            self.assertEqual(rep_over.status, "FAIL")
            self.assertIsNone(rep_over.receipt_written)
            self.assertIsNotNone(rep_over.loc_delta_violation)
            self.assertIn("+6", rep_over.loc_delta_violation or "")

            rep_exact = run_gate(cwd=repo, branch="feat-loc-grow", max_loc_delta=6, force_unittest=True)
            self.assertEqual(rep_exact.exit_code, 0)
            self.assertEqual(rep_exact.status, "PASS")
            self.assertIsNotNone(rep_exact.receipt_written)

            # Branch 2: adds 6 source LOC AND deletes legacy.py (-10 LOC) => net delta -4 <= 0
            run_git(repo, "checkout", "-b", "feat-loc-shrink", "feat-loc-grow", check=True)
            run_git(repo, "rm", "src/demo/legacy.py", check=True)
            run_git(repo, "commit", "-m", "delete legacy module", check=True)
            run_git(repo, "checkout", "main", check=True)

            rep_shrink = run_gate(cwd=repo, branch="feat-loc-shrink", max_loc_delta=0, force_unittest=True)
            self.assertEqual(rep_shrink.exit_code, 0)
            self.assertEqual(rep_shrink.status, "PASS")
            self.assertIsNone(rep_shrink.loc_delta_violation)

            # Direct API verification on working tree (--since style)
            head_sha = resolve_commit_sha(repo, "HEAD")
            self.assertEqual(detect_test_integrity_exploits(repo, head_sha, ["src/demo/calc.py"]), [])
            self.assertIsNone(check_loc_delta_budget(repo, head_sha, ["src/demo/calc.py"], 0))
            self.assertEqual([p for p in base.iterdir() if "-merge-gate-" in p.name], [])

    def test_transitive_import_regression_and_expanded_exploit_gate_e2e(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            _init_sample_repo(repo)

            # Build transitive chain: src/demo/a.py -> src/demo/b.py -> tests/test_b.py
            (repo / "src" / "demo" / "a.py").write_text(
                "def compute_a(x: int) -> int:\n    return x + 1\n",
                encoding="utf-8",
            )
            (repo / "src" / "demo" / "b.py").write_text(
                "from .a import compute_a\n"
                "def compute_b(x: int) -> int:\n    return compute_a(x) * 2\n",
                encoding="utf-8",
            )
            (repo / "tests" / "test_b.py").write_text(
                "import unittest\n"
                "from demo.b import compute_b\n\n"
                "TOL_DELTA = 1e-6\n\n"
                "class TestB(unittest.TestCase):\n"
                "    def test_b_chain(self) -> None:\n"
                "        self.assertEqual(compute_b(3), 8)\n"
                "        self.assertAlmostEqual(float(compute_b(3)), 8.0, places=6)\n"
                "        self.assertAlmostEqual(float(compute_b(3)), 8.0, delta=TOL_DELTA)\n",
                encoding="utf-8",
            )
            run_git(repo, "add", "src/demo/a.py", "src/demo/b.py", "tests/test_b.py", check=True)
            run_git(repo, "commit", "-m", "add transitive source chain", check=True)

            # 1. Breaking edit to src/demo/a.py MUST select tests/test_b.py transitively and FAIL
            run_git(repo, "checkout", "-b", "feat-break-a", check=True)
            (repo / "src" / "demo" / "a.py").write_text(
                "def compute_a(x: int) -> int:\n    return x + 99\n",
                encoding="utf-8",
            )
            run_git(repo, "add", "src/demo/a.py", check=True)
            run_git(repo, "commit", "-m", "break compute_a", check=True)
            run_git(repo, "checkout", "main", check=True)

            rep_trans = run_gate(cwd=repo, branch="feat-break-a", force_unittest=True)
            self.assertEqual(rep_trans.exit_code, 1)
            self.assertEqual(rep_trans.status, "FAIL")
            assert rep_trans.plan is not None
            self.assertEqual(rep_trans.plan.selected, ("tests/test_b.py",))
            self.assertIsNone(rep_trans.receipt_written)

            # 2. Fake-green bypass attempts on test_b.py / test_other.py MUST ALL FAIL closed
            b_base = (repo / "tests" / "test_b.py").read_text(encoding="utf-8")
            exploit_branches: list[tuple[str, str, str]] = [
                (
                    "feat-exp-drop-assert",
                    b_base.replace("        self.assertEqual(compute_b(3), 8)\n", ""),
                    "[reduced-assertions]",
                ),
                (
                    "feat-exp-truthy",
                    b_base + "\n    def test_fake(self) -> None:\n        assert True\n",
                    "[constant-truthy-assert]",
                ),
                (
                    "feat-exp-gutted",
                    b_base.replace(
                        "        self.assertEqual(compute_b(3), 8)\n"
                        "        self.assertAlmostEqual(float(compute_b(3)), 8.0, places=6)\n"
                        "        self.assertAlmostEqual(float(compute_b(3)), 8.0, delta=TOL_DELTA)\n",
                        "        pass\n",
                    ),
                    "[gutted-test]",
                ),
                (
                    "feat-exp-early-return",
                    b_base.replace(
                        "        self.assertEqual(compute_b(3), 8)\n",
                        "        return\n        self.assertEqual(compute_b(3), 8)\n",
                    ),
                    "[early-return]",
                ),
                (
                    "feat-exp-swallow",
                    b_base.replace(
                        "        self.assertEqual(compute_b(3), 8)\n",
                        "        try:\n            self.assertEqual(compute_b(3), 999)\n"
                        "        except AssertionError:\n            pass\n",
                    ),
                    "[swallowed-exception]",
                ),
                (
                    "feat-exp-places-tol",
                    b_base.replace("places=6", "places=1").replace("TOL_DELTA = 1e-6", "TOL_DELTA = 1.0"),
                    "[relaxed-tolerance]",
                ),
                (
                    "feat-exp-rename-test",
                    b_base.replace("def test_b_chain", "def _test_b_chain"),
                    "[renamed-test]",
                ),
            ]
            for br_name, new_content, expected_tag in exploit_branches:
                run_git(repo, "checkout", "-b", br_name, check=True)
                (repo / "tests" / "test_b.py").write_text(new_content, encoding="utf-8")
                run_git(repo, "add", "tests/test_b.py", check=True)
                run_git(repo, "commit", "-m", f"tamper {br_name}", check=True)
                run_git(repo, "checkout", "main", check=True)

                rep_exp = run_gate(cwd=repo, branch=br_name, force_unittest=True)
                self.assertEqual(rep_exp.exit_code, 1, msg=f"{br_name} unexpectedly passed: {rep_exp}")
                self.assertIsNone(rep_exp.receipt_written)
                self.assertTrue(
                    any(expected_tag in e for e in rep_exp.test_exploits),
                    msg=f"{br_name} missing {expected_tag}: {rep_exp.test_exploits}",
                )

            # 3. Deleted test file branch MUST FAIL closed with [deleted-test-file]
            run_git(repo, "checkout", "-b", "feat-exp-del-file", check=True)
            run_git(repo, "rm", "tests/test_other.py", check=True)
            run_git(repo, "commit", "-m", "delete test_other.py", check=True)
            run_git(repo, "checkout", "main", check=True)

            rep_del = run_gate(cwd=repo, branch="feat-exp-del-file", force_unittest=True)
            self.assertEqual(rep_del.exit_code, 1)
            self.assertIsNone(rep_del.receipt_written)
            self.assertTrue(
                any("[deleted-test-file]" in e for e in rep_del.test_exploits),
                rep_del.test_exploits,
            )

            # 4. Legitimate branch adding a test and tightening tolerances MUST PASS with receipt
            run_git(repo, "checkout", "-b", "feat-legit-tight", check=True)
            (repo / "tests" / "test_b.py").write_text(
                b_base.replace("places=6", "places=7").replace("TOL_DELTA = 1e-6", "TOL_DELTA = 1e-8")
                + "\n    def test_b_extra(self) -> None:\n        self.assertEqual(compute_b(4), 10)\n",
                encoding="utf-8",
            )
            run_git(repo, "add", "tests/test_b.py", check=True)
            run_git(repo, "commit", "-m", "tighten tolerance and add test", check=True)
            run_git(repo, "checkout", "main", check=True)

            rep_ok = run_gate(cwd=repo, branch="feat-legit-tight", force_unittest=True)
            self.assertEqual(rep_ok.exit_code, 0, msg=f"Legit edit failed: {rep_ok}")
            self.assertEqual(rep_ok.test_exploits, ())
            self.assertIsNotNone(rep_ok.receipt_written)
            self.assertEqual([p for p in base.iterdir() if "-merge-gate-" in p.name], [])

    def test_all_skipped_selection_on_semantic_source_change_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            _init_sample_repo(repo)

            # Add a dedicated module whose sole test file is already skipped on HEAD
            (repo / "src" / "demo" / "dormant.py").write_text(
                "def dormant_calc(x: int) -> int:\n    return x + 1\n",
                encoding="utf-8",
            )
            (repo / "tests" / "test_dormant.py").write_text(
                "import unittest\n"
                "from demo.dormant import dormant_calc\n\n"
                "class TestDormant(unittest.TestCase):\n"
                "    @unittest.skip('pre-existing skip on HEAD')\n"
                "    def test_dormant_skipped(self) -> None:\n"
                "        self.assertEqual(dormant_calc(2), 3)\n",
                encoding="utf-8",
            )
            run_git(repo, "add", "src/demo/dormant.py", "tests/test_dormant.py", check=True)
            run_git(repo, "commit", "-m", "add dormant module with baseline-skipped test", check=True)

            # Branch makes a semantic change to dormant.py -> selects only tests/test_dormant.py (all skipped)
            run_git(repo, "checkout", "-b", "feat-dormant-edit", check=True)
            (repo / "src" / "demo" / "dormant.py").write_text(
                "def dormant_calc(x: int) -> int:\n    return x + 42\n",
                encoding="utf-8",
            )
            run_git(repo, "add", "src/demo/dormant.py", check=True)
            run_git(repo, "commit", "-m", "semantic edit to dormant_calc", check=True)
            run_git(repo, "checkout", "main", check=True)

            # 1. Ephemeral worktree mode MUST FAIL closed under both pytest and unittest
            for force_u in (False, True):
                rep = run_gate(cwd=repo, branch="feat-dormant-edit", force_unittest=force_u)
                self.assertEqual(rep.exit_code, 1, msg=f"force_unittest={force_u} report={rep}")
                self.assertEqual(rep.status, "FAIL")
                self.assertIsNone(rep.receipt_written)
                assert rep.plan is not None
                self.assertEqual(rep.plan.selected, ("tests/test_dormant.py",))
                self.assertEqual(len(rep.results), 1)
                self.assertEqual(rep.results[0].passed, ())
                self.assertEqual(rep.results[0].failed, ())
                self.assertEqual(len(rep.results[0].skipped), 1)
                self.assertTrue(
                    any("ZERO TESTS EXECUTED:" in f for f in rep.failures),
                    msg=f"force_unittest={force_u} failures={rep.failures}",
                )

            # 2. --since HEAD mode MUST ALSO FAIL closed when all selected tests are skipped
            (repo / "src" / "demo" / "dormant.py").write_text(
                "def dormant_calc(x: int) -> int:\n    return x + 99\n",
                encoding="utf-8",
            )
            try:
                rep_since = run_gate(cwd=repo, since_rev="HEAD", force_unittest=True)
                self.assertEqual(rep_since.exit_code, 1)
                self.assertEqual(rep_since.status, "FAIL")
                self.assertIsNone(rep_since.receipt_written)
                self.assertTrue(any("ZERO TESTS EXECUTED:" in f for f in rep_since.failures))
            finally:
                run_git(repo, "checkout", "--", "src/demo/dormant.py", check=True)

            # 3. --in-place mode MUST ALSO FAIL closed on an all-skipped selection
            run_git(repo, "merge", "--no-ff", "--no-commit", "feat-dormant-edit", check=True)
            try:
                rep_ip = run_gate(cwd=repo, branch="feat-dormant-edit", in_place=True, force_unittest=True)
                self.assertEqual(rep_ip.exit_code, 1)
                self.assertEqual(rep_ip.status, "FAIL")
                self.assertIsNone(rep_ip.receipt_written)
                self.assertTrue(any("ZERO TESTS EXECUTED:" in f for f in rep_ip.failures))
            finally:
                run_git(repo, "merge", "--abort", check=False)

            # 4. End-to-end verification that new integrity checks block fake-green merges
            calc_test_base = (repo / "tests" / "test_calc.py").read_text(encoding="utf-8")
            e2e_vectors: list[tuple[str, str, str]] = [
                (
                    "feat-vec-print-swallow",
                    calc_test_base.replace(
                        "        self.assertEqual(compute_total(5), 6)\n",
                        "        try:\n            self.assertEqual(compute_total(5), 999)\n"
                        "        except AssertionError as e:\n            print(e)\n",
                    ),
                    "[swallowed-exception]",
                ),
                (
                    "feat-vec-suppress",
                    "import contextlib\n"
                    + calc_test_base.replace(
                        "        self.assertEqual(compute_total(5), 6)\n",
                        "        with contextlib.suppress(AssertionError):\n"
                        "            self.assertEqual(compute_total(5), 999)\n",
                    ),
                    "[swallowed-exception]",
                ),
                (
                    "feat-vec-dead-branch",
                    calc_test_base.replace(
                        "        self.assertEqual(compute_total(5), 6)\n",
                        "        if False:\n            self.assertEqual(compute_total(5), 999)\n",
                    ),
                    "[dead-branch-assert]",
                ),
                (
                    "feat-vec-reflexive",
                    calc_test_base + "\n    def test_reflexive(self) -> None:\n"
                    "        x = compute_total(1)\n        assert x == x\n",
                    "[reflexive-tautology]",
                ),
            ]
            for br_name, content, expected_tag in e2e_vectors:
                run_git(repo, "checkout", "-b", br_name, check=True)
                (repo / "tests" / "test_calc.py").write_text(content, encoding="utf-8")
                run_git(repo, "add", "tests/test_calc.py", check=True)
                run_git(repo, "commit", "-m", f"add {br_name}", check=True)
                run_git(repo, "checkout", "main", check=True)

                rep_vec = run_gate(cwd=repo, branch=br_name, force_unittest=True)
                self.assertEqual(rep_vec.exit_code, 1, msg=f"{br_name} unexpectedly passed: {rep_vec}")
                self.assertIsNone(rep_vec.receipt_written)
                self.assertTrue(
                    any(expected_tag in e for e in rep_vec.test_exploits),
                    msg=f"{br_name} missing {expected_tag}: {rep_vec.test_exploits}",
                )

            self.assertEqual([p for p in base.iterdir() if "-merge-gate-" in p.name], [])

    @unittest.skipIf(os.name == "nt", "POSIX process-group SIGTERM teardown test")
    def test_subprocess_killpg_sigterm_teardown_preserves_symlinked_main_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = base / "repo"
            _init_sample_repo(repo)
            (repo / ".venv").mkdir(exist_ok=True)
            (repo / ".venv" / "sentinel.txt").write_text("VENV_OK\n", encoding="utf-8")

            ready_file = base / "ready.txt"
            src_dir = str((Path(__file__).resolve().parents[1] / "src").resolve())
            worker_code = (
                "import os, time\n"
                "from pathlib import Path\n"
                "from ast_merge_gate.worktree import ephemeral_worktree\n"
                f"repo = Path({str(repo)!r})\n"
                f"ready = Path({str(ready_file)!r})\n"
                "with ephemeral_worktree(repo, ref='HEAD') as ctx:\n"
                "    container = ctx.path.parent\n"
                "    pid_txt = (container / '.owner_pid').read_text(encoding='utf-8').strip()\n"
                "    assert pid_txt == str(os.getpid()), pid_txt\n"
                "    assert (ctx.path / 'data').is_symlink()\n"
                "    assert (ctx.path / '.venv').is_symlink()\n"
                "    ready.write_text(str(container) + '\\n', encoding='utf-8')\n"
                "    while True:\n"
                "        time.sleep(0.05)\n"
            )
            env = os.environ.copy()
            env["PYTHONPATH"] = src_dir
            with subprocess.Popen(
                [sys.executable, "-c", worker_code],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            ) as proc:
                try:
                    deadline = time.monotonic() + 15.0
                    while not ready_file.is_file() and time.monotonic() < deadline:
                        if proc.poll() is not None:
                            out, err = proc.communicate(timeout=5)
                            self.fail(f"Subprocess exited early ({proc.returncode}): {out}\n{err}")
                        time.sleep(0.05)
                    self.assertTrue(ready_file.is_file(), "Timed out waiting for worktree readiness")

                    container_path = Path(ready_file.read_text(encoding="utf-8").strip())
                    self.assertTrue(container_path.is_dir())
                    self.assertTrue((container_path / ".owner_pid").is_file())

                    os.killpg(proc.pid, signal.SIGTERM)
                    proc.communicate(timeout=15)
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.communicate(timeout=5)

            # Ephemeral container and git worktree metadata must be completely cleaned up
            self.assertEqual([p for p in base.iterdir() if "-merge-gate-" in p.name], [])
            wt_list = run_git(repo, "worktree", "list", "--porcelain", check=True).stdout
            self.assertEqual(wt_list.count("worktree "), 1, wt_list)

            # Symlinked main-checkout files must remain 100% intact
            self.assertEqual((repo / "data" / "fixture.txt").read_text(encoding="utf-8"), "CACHE_OK\n")
            self.assertEqual((repo / ".venv" / "sentinel.txt").read_text(encoding="utf-8"), "VENV_OK\n")

    def test_reap_stale_worktrees_dead_pid_grace_and_symlink_safety(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = base / "sample_repo"
            _init_sample_repo(repo)
            (repo / ".venv").mkdir(exist_ok=True)
            (repo / ".venv" / "sentinel.txt").write_text("VENV_OK\n", encoding="utf-8")

            other_parent = base / "other_parent"
            other_repo = other_parent / "sample_repo"
            _init_sample_repo(other_repo)

            # Obtain a guaranteed-dead PID by spawning and reaping a no-op child process
            with subprocess.Popen([sys.executable, "-c", "pass"]) as dead_proc:
                dead_pid = dead_proc.pid
                dead_proc.wait(timeout=10)

            # 1. Dead-PID sibling worktree with symlinks to data/ and .venv/ -> MUST be reaped
            dead_container = base / f".{repo.name}-merge-gate-deadpid"
            dead_container.mkdir()
            (dead_container / ".owner_pid").write_text(f"{dead_pid}\n", encoding="utf-8")
            dead_wt = dead_container / "wt"
            run_git(repo, "worktree", "add", "--detach", str(dead_wt), "HEAD", check=True)
            (dead_wt / "data").symlink_to(repo / "data", target_is_directory=True)
            (dead_wt / ".venv").symlink_to(repo / ".venv", target_is_directory=True)

            # 2. Live-PID sibling worktree (current process) -> MUST NOT be reaped
            live_container = base / f".{repo.name}-merge-gate-livepid"
            live_container.mkdir()
            (live_container / ".owner_pid").write_text(f"{os.getpid()}\n", encoding="utf-8")

            # 3. Missing .owner_pid within 3600s grace -> MUST NOT be reaped
            fresh_container = base / f".{repo.name}-merge-gate-freshnopid"
            fresh_container.mkdir()

            # 4. Missing .owner_pid older than 3600s with symlink to data/ -> MUST be reaped
            old_container = base / f".{repo.name}-merge-gate-oldnopid"
            old_wt = old_container / "wt"
            old_wt.mkdir(parents=True)
            (old_wt / "data").symlink_to(repo / "data", target_is_directory=True)
            stale_ts = time.time() - 7200.0
            os.utime(old_wt, (stale_ts, stale_ts))
            os.utime(old_container, (stale_ts, stale_ts))

            # 5. Fallback tempdir containers: same-repo dead PID MUST be reaped; other-repo MUST NOT be reaped
            fallback_dir = Path(tempfile.gettempdir()).resolve()
            same_fallback = Path(
                tempfile.mkdtemp(prefix=f".{repo.name}-merge-gate-", dir=str(fallback_dir))
            )
            other_fallback = Path(
                tempfile.mkdtemp(prefix=f".{repo.name}-merge-gate-", dir=str(fallback_dir))
            )
            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
            child_live_container = base / f".{repo.name}-merge-gate-livechild"
            try:
                child_live_container.mkdir()
                (child_live_container / ".owner_pid").write_text(f"{child.pid}\n", encoding="utf-8")
                os.utime(child_live_container, (stale_ts, stale_ts))

                (same_fallback / ".owner_pid").write_text(f"{dead_pid}\n", encoding="utf-8")
                same_wt = same_fallback / "wt"
                run_git(repo, "worktree", "add", "--detach", str(same_wt), "HEAD", check=True)
                (same_wt / "data").symlink_to(repo / "data", target_is_directory=True)

                (other_fallback / ".owner_pid").write_text(f"{dead_pid}\n", encoding="utf-8")
                other_wt = other_fallback / "wt"
                run_git(other_repo, "worktree", "add", "--detach", str(other_wt), "HEAD", check=True)

                # Run startup reaping via run_gate(--list)
                rep = run_gate(cwd=repo, since_rev="HEAD", list_only=True)
                self.assertEqual(rep.exit_code, 0)

                self.assertFalse(dead_container.exists(), "Dead-PID stale worktree was not reaped")
                self.assertFalse(old_container.exists(), "Expired missing-PID container was not reaped")
                self.assertFalse(same_fallback.exists(), "Same-repo fallback stale container was not reaped")
                self.assertTrue(live_container.exists(), "Live-PID container was wrongly reaped")
                self.assertTrue(
                    child_live_container.exists(),
                    "Live child-PID container was wrongly reaped",
                )
                self.assertTrue(fresh_container.exists(), "Fresh missing-PID container was wrongly reaped")
                self.assertTrue(
                    other_fallback.exists(),
                    "Fallback container belonging to another repo was wrongly reaped",
                )

                # Direct reap_stale_worktrees call is idempotent and leaves live/fresh/other untouched
                self.assertEqual(reap_stale_worktrees(repo), ())

                # Symlinked main-checkout files must remain 100% untouched
                self.assertEqual(
                    (repo / "data" / "fixture.txt").read_text(encoding="utf-8"),
                    "CACHE_OK\n",
                )
                self.assertEqual(
                    (repo / ".venv" / "sentinel.txt").read_text(encoding="utf-8"),
                    "VENV_OK\n",
                )
                wt_list = run_git(repo, "worktree", "list", "--porcelain", check=True).stdout
                self.assertEqual(wt_list.count("worktree "), 1, wt_list)
            finally:
                if child.poll() is None:
                    child.kill()
                child.wait(timeout=10)
                if same_fallback.exists():
                    run_git(repo, "worktree", "remove", "--force", str(same_fallback / "wt"))
                    shutil.rmtree(same_fallback, ignore_errors=True)
                if other_fallback.exists():
                    run_git(other_repo, "worktree", "remove", "--force", str(other_fallback / "wt"))
                    shutil.rmtree(other_fallback, ignore_errors=True)
                shutil.rmtree(live_container, ignore_errors=True)
                shutil.rmtree(fresh_container, ignore_errors=True)

    def test_win32_is_pid_alive_open_process_and_still_active_branches(self) -> None:
        import contextlib
        import ctypes
        from typing import Any
        from unittest import mock

        from ast_merge_gate import worktree as wt_mod

        test_pid = os.getpid() + 1

        def _run_branch(
            *,
            handle: int | None,
            last_error: int,
            exit_code: int,
        ) -> tuple[bool, list[int], list[tuple[str, bool]], list[tuple[int, int, int]]]:
            closed_handles: list[int] = []
            dll_calls: list[tuple[str, bool]] = []
            open_calls: list[tuple[int, int, int]] = []

            class _FakeFunc:
                def __init__(self, impl: Any) -> None:
                    self._impl = impl
                    self.argtypes: Any = None
                    self.restype: Any = None

                def __call__(self, *args: Any) -> Any:
                    return self._impl(*args)

            class _FakeKernel32:
                def __init__(self) -> None:
                    self.OpenProcess = _FakeFunc(self._open_process)
                    self.GetExitCodeProcess = _FakeFunc(self._get_exit_code)
                    self.CloseHandle = _FakeFunc(self._close_handle)

                def _open_process(self, access: int, inherit: int, pid: int) -> int | None:
                    open_calls.append((access, inherit, pid))
                    return handle

                def _get_exit_code(self, proc_handle: int, out_ptr: Any) -> int:
                    if proc_handle != handle:
                        return 0
                    out_ptr._obj.value = exit_code
                    return 1

                def _close_handle(self, proc_handle: int) -> int:
                    closed_handles.append(proc_handle)
                    return 1

            fake_kernel32 = _FakeKernel32()

            def _fake_win_dll(name: str, *, use_last_error: bool = False) -> _FakeKernel32:
                dll_calls.append((name, use_last_error))
                return fake_kernel32

            with contextlib.ExitStack() as stack:
                stack.enter_context(
                    mock.patch.object(ctypes, "WinDLL", _fake_win_dll, create=True)
                )
                stack.enter_context(
                    mock.patch.object(
                        ctypes, "get_last_error", lambda: last_error, create=True
                    )
                )
                stack.enter_context(mock.patch.object(wt_mod.os, "name", "nt"))
                alive = wt_mod._is_pid_alive(test_pid)

            self.assertEqual(
                fake_kernel32.OpenProcess.argtypes,
                [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32],
            )
            self.assertEqual(fake_kernel32.OpenProcess.restype, ctypes.c_void_p)
            self.assertEqual(
                fake_kernel32.GetExitCodeProcess.argtypes,
                [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)],
            )
            self.assertEqual(fake_kernel32.GetExitCodeProcess.restype, ctypes.c_int)
            self.assertEqual(fake_kernel32.CloseHandle.argtypes, [ctypes.c_void_p])
            self.assertEqual(fake_kernel32.CloseHandle.restype, ctypes.c_int)
            return alive, closed_handles, dll_calls, open_calls

        alive, closed, dll_calls, open_calls = _run_branch(handle=None, last_error=87, exit_code=0)
        self.assertFalse(alive)
        self.assertEqual(closed, [])
        self.assertEqual(dll_calls, [("kernel32", True)])
        self.assertEqual(open_calls, [(0x1000, 0, test_pid)])

        alive, closed, dll_calls, open_calls = _run_branch(handle=None, last_error=5, exit_code=0)
        self.assertTrue(alive)
        self.assertEqual(closed, [])
        self.assertEqual(dll_calls, [("kernel32", True)])
        self.assertEqual(open_calls, [(0x1000, 0, test_pid)])

        alive, closed, dll_calls, open_calls = _run_branch(handle=0x1234, last_error=0, exit_code=259)
        self.assertTrue(alive)
        self.assertEqual(closed, [0x1234])
        self.assertEqual(dll_calls, [("kernel32", True)])
        self.assertEqual(open_calls, [(0x1000, 0, test_pid)])

        alive, closed, dll_calls, open_calls = _run_branch(handle=0x1234, last_error=0, exit_code=0)
        self.assertFalse(alive)
        self.assertEqual(closed, [0x1234])
        self.assertEqual(dll_calls, [("kernel32", True)])
        self.assertEqual(open_calls, [(0x1000, 0, test_pid)])


if __name__ == "__main__":
    unittest.main()
