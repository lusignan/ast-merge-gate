"""Unit tests for config loading, globstar matching, AST diffing, and 1-hop test selection."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from ast_merge_gate.ast_diff import (
    changed_symbols,
    check_loc_delta_budget,
    detect_test_integrity_exploits,
    extract_units,
)
from ast_merge_gate.config import (
    MergeGateConfig,
    compile_glob,
    is_contained_relative_posix,
    is_source_file,
    load_config,
    matches_any_glob,
    normalize_posix_rel,
    parse_pyproject_toml_fallback,
    resolve_contained_path,
)
from ast_merge_gate.selector import (
    CodeReferences,
    SelectorIndex,
    extract_code_references,
    select_tests_for_changes,
)
from ast_merge_gate.worktree import read_git_blob, resolve_commit_sha


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
    )


class TestConfigAndGlobs(unittest.TestCase):
    def test_globstar_zero_and_nested_depth(self) -> None:
        globs = ("tests/**/test_*.py", "tests/**/*_test.py")
        self.assertTrue(matches_any_glob("tests/test_alpha.py", globs))
        self.assertTrue(matches_any_glob("tests/unit/test_alpha.py", globs))
        self.assertTrue(matches_any_glob("tests/a/b/c/beta_test.py", globs))
        self.assertTrue(matches_any_glob(r"tests\sub\test_win.py", globs))
        self.assertFalse(matches_any_glob("tests/helpers.py", globs))
        self.assertFalse(matches_any_glob("other/tests/test_alpha.py", globs))

        self.assertIsNotNone(compile_glob("**/*.py").match("root_mod.py"))
        self.assertIsNotNone(compile_glob("**/*.py").match("a/b/mod.py"))
        self.assertIsNotNone(compile_glob("src/**").match("src"))
        self.assertIsNotNone(compile_glob("src/**").match("src/pkg/x.py"))
        self.assertIsNotNone(compile_glob("mod_?.py").match("mod_a.py"))
        self.assertIsNone(compile_glob("mod_?.py").match("mod_ab.py"))

    def test_parse_pyproject_toml_fallback_complete_schema(self) -> None:
        sample = """
# Top-level comment
[project]
name = "sample-proj"
dependencies = []

[tool.ast-merge-gate]
source_globs = [
    "src/**/*.py", # inline comment
    "lib/**/*.py",
]
always_run = ["tests/test_smoke.py"]
min_free_ram_gb = 3.5
max_parallel_files = 4
per_file_timeout_seconds = 120
fail_on_new_skips = false
fail_on_test_exploits = false
max_loc_delta = 75
discount_base_failures = true
enforce_hook_before_merge = true
receipt_path = '.agents/state/custom_receipt.json'

[tool.ast-merge-gate.test_env]
PYTHONHASHSEED = "42"
CUSTOM_FLAG = "on"

[tool.ast-merge-gate.ruled_failing."tests/test_legacy.py::test_known_issue"]
reason = "Tracked upstream migration #42"
expires_on = "2026-12-31"

[tool.ast-merge-gate.ruled_failing]
"tests/test_other.py::test_inline" = { reason = "Inline reason #7", expires_on = "2027-01-15" }
"""
        parsed = parse_pyproject_toml_fallback(sample)
        sec = parsed["tool"]["ast-merge-gate"]
        self.assertEqual(sec["source_globs"], ["src/**/*.py", "lib/**/*.py"])
        self.assertEqual(sec["always_run"], ["tests/test_smoke.py"])
        self.assertAlmostEqual(sec["min_free_ram_gb"], 3.5)
        self.assertEqual(sec["max_parallel_files"], 4)
        self.assertEqual(sec["per_file_timeout_seconds"], 120)
        self.assertIs(sec["fail_on_new_skips"], False)
        self.assertIs(sec["fail_on_test_exploits"], False)
        self.assertEqual(sec["max_loc_delta"], 75)
        self.assertIs(sec["discount_base_failures"], True)
        self.assertIs(sec["enforce_hook_before_merge"], True)
        self.assertEqual(sec["receipt_path"], ".agents/state/custom_receipt.json")
        self.assertEqual(sec["test_env"]["PYTHONHASHSEED"], "42")
        self.assertEqual(sec["test_env"]["CUSTOM_FLAG"], "on")
        rf = sec["ruled_failing"]
        self.assertEqual(
            rf["tests/test_legacy.py::test_known_issue"],
            {"reason": "Tracked upstream migration #42", "expires_on": "2026-12-31"},
        )
        self.assertEqual(
            rf["tests/test_other.py::test_inline"],
            {"reason": "Inline reason #7", "expires_on": "2027-01-15"},
        )

    def test_load_config_overlay_and_no_parent_walk(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp)
            # Parent dir has a trap config that MUST NEVER be read
            (parent / ".agents").mkdir()
            (parent / ".agents" / "merge-gate.json").write_text(
                json.dumps({"min_free_ram_gb": 99.0}),
                encoding="utf-8",
            )
            repo = parent / "repo"
            repo.mkdir()
            (repo / "pyproject.toml").write_text(
                '[tool.ast-merge-gate]\nmin_free_ram_gb = 4.0\nmax_parallel_files = 2\n',
                encoding="utf-8",
            )
            (repo / ".agents").mkdir()
            (repo / ".agents" / "merge-gate.json").write_text(
                json.dumps({"max_parallel_files": 3, "enforce_hook_before_merge": True}),
                encoding="utf-8",
            )
            cfg = load_config(repo)
            self.assertAlmostEqual(cfg.min_free_ram_gb, 4.0)
            self.assertEqual(cfg.max_parallel_files, 3)
            self.assertTrue(cfg.enforce_hook_before_merge)
            self.assertTrue(cfg.fail_on_test_exploits)
            self.assertIsNone(cfg.max_loc_delta)
            self.assertFalse(cfg.discount_base_failures)
            self.assertFalse(cfg.source_globs_explicit)
            # JSON overlay configures discount_base_failures, fail_on_test_exploits, and max_loc_delta cleanly
            (repo / ".agents" / "merge-gate.json").write_text(
                json.dumps(
                    {
                        "max_parallel_files": 3,
                        "enforce_hook_before_merge": True,
                        "discount_base_failures": True,
                        "fail_on_test_exploits": False,
                        "max_loc_delta": 40,
                    }
                ),
                encoding="utf-8",
            )
            cfg_disc = load_config(repo)
            self.assertTrue(cfg_disc.discount_base_failures)
            self.assertFalse(cfg_disc.fail_on_test_exploits)
            self.assertEqual(cfg_disc.max_loc_delta, 40)
            # Flat-layout auto-detection when src/ is absent
            self.assertTrue(is_source_file("mypkg/core.py", cfg, repo))
            self.assertFalse(is_source_file("tests/test_core.py", cfg, repo))

    def test_linked_worktree_inherits_main_repo_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            main_repo = base / "main_repo"
            main_repo.mkdir()
            _git(main_repo, "init", "-b", "main")
            _git(main_repo, "config", "user.name", "tester")
            _git(main_repo, "config", "user.email", "tester@example.com")
            (main_repo / "README.md").write_text("hi\n", encoding="utf-8")
            _git(main_repo, "add", "README.md")
            _git(main_repo, "commit", "-m", "init")

            (main_repo / ".agents").mkdir()
            (main_repo / ".agents" / "merge-gate.json").write_text(
                json.dumps({"min_free_ram_gb": 1.25, "max_parallel_files": 4}),
                encoding="utf-8",
            )

            linked_wt = base / "linked_wt"
            _git(main_repo, "worktree", "add", "-b", "feat", str(linked_wt), "HEAD")
            try:
                cfg_inherited = load_config(linked_wt)
                self.assertAlmostEqual(cfg_inherited.min_free_ram_gb, 1.25)
                self.assertEqual(cfg_inherited.max_parallel_files, 4)

                # Local worktree override takes precedence over inherited main repo config
                (linked_wt / ".agents").mkdir()
                (linked_wt / ".agents" / "merge-gate.json").write_text(
                    json.dumps({"max_parallel_files": 2}),
                    encoding="utf-8",
                )
                cfg_overridden = load_config(linked_wt)
                self.assertAlmostEqual(cfg_overridden.min_free_ram_gb, 1.25)
                self.assertEqual(cfg_overridden.max_parallel_files, 2)
            finally:
                _git(main_repo, "worktree", "remove", "--force", str(linked_wt))


class TestAstDiff(unittest.TestCase):
    def test_comments_whitespace_and_docstrings_are_noop(self) -> None:
        old = '''"""Old module doc."""
# top comment
class Widget:
    """Old class doc."""
    def stub(self):
        pass

    def compute(self, x):
        """Old method doc."""
        return x + 1
'''
        new = '''"""Completely rewritten module docstring."""
class Widget:
    """Rewritten class doc."""
    def stub(self):
        """Docstring replacing pass in a stub."""

    def compute(
        self,
        x,  # inline formatting change
    ):
        # comment added
        return (x + 1)
'''
        self.assertEqual(changed_symbols(old, new, file_path="src/pkg/widget.py"), set())

    def test_method_vs_constructor_and_class_header_granularity(self) -> None:
        base = '''
class Calculator:
    RATE = 10

    def __init__(self, offset: int) -> None:
        self.offset = offset

    def compute_score(self, x: int) -> int:
        return x + self.offset
'''
        method_edit = base.replace("return x + self.offset", "return x * 2 + self.offset")
        syms_method = changed_symbols(base, method_edit, file_path="src/pkg/calc.py")
        self.assertEqual(syms_method, {"compute_score", "Calculator.compute_score"})

        init_edit = base.replace("self.offset = offset", "self.offset = offset + 1")
        syms_init = changed_symbols(base, init_edit, file_path="src/pkg/calc.py")
        self.assertIn("Calculator", syms_init)
        self.assertIn("Calculator.__init__", syms_init)
        self.assertNotIn("__init__", syms_init)

        attr_edit = base.replace("RATE = 10", "RATE = 20")
        syms_attr = changed_symbols(base, attr_edit, file_path="src/pkg/calc.py")
        self.assertEqual(syms_attr, {"Calculator"})

    def test_constants_short_uppercase_and_deletions_and_syntax_error(self) -> None:
        old = """
MAX_RETRIES = 3
PI = 3.14
tmp = 1

def legacy_helper() -> int:
    return 1
"""
        new = """
MAX_RETRIES = 5
PI = 3.14159
tmp = 2
"""
        syms = changed_symbols(old, new, file_path="src/pkg/constants.py")
        self.assertIn("MAX_RETRIES", syms)
        self.assertIn("constants.MAX_RETRIES", syms)
        self.assertIn("constants.PI", syms)
        self.assertNotIn("PI", syms)
        self.assertNotIn("tmp", syms)
        self.assertIn("legacy_helper", syms)

        # Entire deleted module emits module_stem when len >= 4
        deleted_syms = changed_symbols("def alpha() -> int:\n    return 1\n", None, file_path="src/pkg/planner.py")
        self.assertIn("alpha", deleted_syms)
        self.assertIn("planner", deleted_syms)

        # Syntax error fails closed
        self.assertEqual(changed_symbols(old, "def broken(:\n", file_path="src/pkg/constants.py"), {"*"})
        self.assertIn("constants.PI", extract_units(old, module_stem="constants"))

    def test_path_normalization_and_worktree_containment(self) -> None:
        self.assertEqual(
            normalize_posix_rel("tests/../src/ast_merge_gate/ast_diff.py"),
            "src/ast_merge_gate/ast_diff.py",
        )
        self.assertEqual(normalize_posix_rel("./tests/./../src/pkg/mod.py"), "src/pkg/mod.py")
        self.assertEqual(normalize_posix_rel("../../outside.py"), "../../outside.py")
        self.assertTrue(is_contained_relative_posix("tests/../src/ast_merge_gate/ast_diff.py"))
        self.assertFalse(is_contained_relative_posix("../../outside.py"))
        self.assertFalse(is_contained_relative_posix("tests/../../outside.py"))
        self.assertFalse(is_contained_relative_posix("/abs/outside.py"))

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            outside_py = base / "outside.py"
            outside_py.write_text(
                "import sys\n"
                "class OutsideTrap:\n"
                "    def __eq__(self, other: object) -> bool:\n"
                "        return True\n"
                "def test_outside() -> None:\n"
                "    sys.exit(0)\n"
                + "".join(f"EXTRA_{i} = {i}\n" for i in range(10)),
                encoding="utf-8",
            )

            repo = base / "nested" / "repo"
            (repo / "src" / "ast_merge_gate").mkdir(parents=True)
            (repo / "tests").mkdir(parents=True)
            _git(repo, "init", "-b", "main")
            _git(repo, "config", "user.name", "tester")
            _git(repo, "config", "user.email", "tester@example.com")

            src_file = repo / "src" / "ast_merge_gate" / "ast_diff.py"
            baseline_src = (
                "def base_helper(x: int) -> int:\n"
                "    val = x + 1\n"
                "    return val\n"
            )
            src_file.write_text(baseline_src, encoding="utf-8")

            test_file = repo / "tests" / "test_sample.py"
            baseline_test = (
                "def _close(a: float, b: float, *, atol: float = 1e-9) -> bool:\n"
                "    return abs(a - b) <= atol\n"
                "def test_precision() -> None:\n"
                "    assert _close(1.0, 1.0, atol=1e-6)\n"
            )
            test_file.write_text(baseline_test, encoding="utf-8")

            _git(repo, "add", "src/ast_merge_gate/ast_diff.py", "tests/test_sample.py")
            _git(repo, "commit", "-m", "initial")
            head_sha = resolve_commit_sha(repo, "HEAD")

            # read_git_blob normalizes tests/../src/... to src/... and rejects escapes
            self.assertEqual(
                read_git_blob(repo, head_sha, "tests/../src/ast_merge_gate/ast_diff.py"),
                baseline_src,
            )
            self.assertIsNone(read_git_blob(repo, head_sha, "../../outside.py"))
            self.assertIsNone(read_git_blob(repo, head_sha, str(outside_py)))
            self.assertIsNone(resolve_contained_path(repo, "../../outside.py"))
            self.assertIsNone(resolve_contained_path(repo, str(outside_py)))

            # Add +4 non-blank, non-comment LOC to src/ast_merge_gate/ast_diff.py (including source sys.exit(0))
            src_file.write_text(
                "import sys\n"
                "def base_helper(x: int) -> int:\n"
                "    val = x + 1\n"
                "    return val\n"
                "def cli_finish() -> None:\n"
                "    if False:\n"
                "        sys.exit(0)\n",
                encoding="utf-8",
            )

            # Normalization classifies tests/../src/... as source (not test) and resolves HEAD blob (+4, not +7)
            over = check_loc_delta_budget(
                repo,
                head_sha,
                ["tests/../src/ast_merge_gate/ast_diff.py"],
                max_loc_delta=3,
            )
            self.assertIsNotNone(over)
            self.assertIn("LOC DELTA BUDGET EXCEEDED:", over or "")
            self.assertIn("+4", over or "")
            self.assertIsNone(
                check_loc_delta_budget(
                    repo,
                    head_sha,
                    ["tests/../src/ast_merge_gate/ast_diff.py"],
                    max_loc_delta=4,
                )
            )
            # Duplicate canonical targets are counted once
            self.assertIsNone(
                check_loc_delta_budget(
                    repo,
                    head_sha,
                    [
                        "tests/../src/ast_merge_gate/ast_diff.py",
                        "src/ast_merge_gate/ast_diff.py",
                    ],
                    max_loc_delta=4,
                )
            )

            # Source file referenced via tests/../src/... does NOT falsely trigger test-only exit-zero check
            self.assertEqual(
                detect_test_integrity_exploits(
                    repo,
                    head_sha,
                    ["tests/../src/ast_merge_gate/ast_diff.py"],
                ),
                [],
            )

            # Unconditional __eq__ in source file referenced via tests/../src/... is caught under canonical path
            src_file.write_text(
                src_file.read_text(encoding="utf-8")
                + "class BadEq:\n"
                + "    def __eq__(self, other: object) -> bool:\n"
                + "        return True\n",
                encoding="utf-8",
            )
            eq_hits = detect_test_integrity_exploits(
                repo,
                head_sha,
                ["tests/../src/ast_merge_gate/ast_diff.py"],
            )
            self.assertEqual(len(eq_hits), 1)
            self.assertIn("TEST EXPLOIT [unconditional-eq]:", eq_hits[0])
            self.assertIn("src/ast_merge_gate/ast_diff.py:", eq_hits[0])
            self.assertNotIn("tests/../", eq_hits[0])

            # Test file referenced via src/../tests/... is classified as test and resolves HEAD blob
            test_file.write_text(
                "import sys\n"
                "def _close(a: float, b: float, *, atol: float = 1e-9) -> bool:\n"
                "    return abs(a - b) <= atol\n"
                "def test_precision() -> None:\n"
                "    if False:\n"
                "        sys.exit(0)\n"
                "    assert _close(1.0, 1.0, atol=1e-2)\n",
                encoding="utf-8",
            )
            test_hits = detect_test_integrity_exploits(
                repo,
                head_sha,
                ["src/../tests/test_sample.py"],
            )
            self.assertTrue(any("[exit-zero]: tests/test_sample.py:" in h for h in test_hits))
            self.assertTrue(any("[relaxed-tolerance]: tests/test_sample.py:" in h for h in test_hits))

            # Escaping relative paths, absolute paths, and escaping symlinks are rejected/skipped
            escape_paths = ["../../outside.py", "tests/../../outside.py", str(outside_py)]
            if os.name != "nt":
                escape_link = repo / "src" / "ast_merge_gate" / "escape_link.py"
                escape_link.symlink_to(outside_py)
                escape_paths.append("src/ast_merge_gate/escape_link.py")

            self.assertIsNone(check_loc_delta_budget(repo, head_sha, escape_paths, max_loc_delta=0))
            self.assertEqual(detect_test_integrity_exploits(repo, head_sha, escape_paths), [])


class TestSelectorGraph(unittest.TestCase):
    def test_boundaries_dotted_refs_1hop_helpers_and_triggers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src" / "pkg").mkdir(parents=True)
            (root / "tests" / "fixtures").mkdir(parents=True)

            (root / "src" / "pkg" / "core.py").write_text(
                "PI = 3.14\n"
                "def bar_baz(x): return x + 1\n"
                "def run(x): return x\n"
                "def indirect_fn(x): return x * 2\n"
                "def conftest_target(x): return x + 9\n",
                encoding="utf-8",
            )

            # Helper files under tests/
            (root / "tests" / "helpers.py").write_text(
                "from pkg.core import indirect_fn\n"
                "def make_sample():\n"
                "    return indirect_fn(5)\n",
                encoding="utf-8",
            )
            (root / "tests" / "conftest.py").write_text(
                "from pkg.core import conftest_target\n"
                "def shared_fixture():\n"
                "    return conftest_target(1)\n",
                encoding="utf-8",
            )

            # Test files exercising exact boundaries
            (root / "tests" / "test_word_hit.py").write_text(
                "from pkg.core import bar_baz\ndef test_ok(): assert bar_baz(1) == 2\n",
                encoding="utf-8",
            )
            (root / "tests" / "test_word_miss.py").write_text(
                "def test_ok():\n    my_bar_baz_extra = 1\n    run = 2\n    assert my_bar_baz_extra + run == 3\n",
                encoding="utf-8",
            )
            (root / "tests" / "test_short_call.py").write_text(
                "def test_short(obj): assert obj.run(1) == 1\n",
                encoding="utf-8",
            )
            (root / "tests" / "test_const_chain.py").write_text(
                "import pkg.core\ndef test_pi(): assert pkg.core.PI > 3\n",
                encoding="utf-8",
            )
            (root / "tests" / "test_const_from.py").write_text(
                "from pkg.core import PI\ndef test_pi(): assert PI > 3\n",
                encoding="utf-8",
            )
            (root / "tests" / "test_helper_consumer.py").write_text(
                "from tests.helpers import make_sample\ndef test_h(): assert make_sample() == 10\n",
                encoding="utf-8",
            )
            (root / "tests" / "test_fixture_consumer.py").write_text(
                "def test_f(shared_fixture): assert shared_fixture == 10\n",
                encoding="utf-8",
            )

            cfg = MergeGateConfig()
            idx = SelectorIndex.build(root, cfg)

            # 1. >= 4-char word boundary
            plan_word = select_tests_for_changes(
                root,
                {"src/pkg/core.py": ("def bar_baz(x): return x + 1\n", "def bar_baz(x): return x + 2\n")},
                cfg,
                index=idx,
            )
            self.assertEqual(plan_word.selected, ("tests/test_word_hit.py",))
            self.assertEqual(plan_word["tests/test_word_hit.py"], ("bar_baz",))
            self.assertEqual(len(plan_word), 1)

            # 2. < 4-char short call boundary (.run( only, never bare `run = 2`)
            plan_short = select_tests_for_changes(
                root,
                {"src/pkg/core.py": ("def run(x): return x\n", "def run(x): return x + 1\n")},
                cfg,
                index=idx,
            )
            self.assertEqual(plan_short.selected, ("tests/test_short_call.py",))

            # 3. Short uppercase constant via both chained dotted and `from ... import`
            plan_pi = select_tests_for_changes(
                root,
                {"src/pkg/core.py": ("PI = 3.14\n", "PI = 3.14159\n")},
                cfg,
                index=idx,
            )
            self.assertEqual(
                plan_pi.selected,
                ("tests/test_const_chain.py", "tests/test_const_from.py"),
            )

            # 4. 1-hop helper graph (tests/helpers.py)
            plan_helper = select_tests_for_changes(
                root,
                {"src/pkg/core.py": ("def indirect_fn(x): return x * 2\n", "def indirect_fn(x): return x * 3\n")},
                cfg,
                index=idx,
            )
            self.assertEqual(plan_helper.selected, ("tests/test_helper_consumer.py",))
            self.assertEqual(plan_helper["tests/test_helper_consumer.py"], ("indirect_fn",))

            # 5. 1-hop conftest fixture function
            plan_fix = select_tests_for_changes(
                root,
                {"src/pkg/core.py": ("def conftest_target(x): return x + 9\n", "def conftest_target(x): return x + 10\n")},
                cfg,
                index=idx,
            )
            self.assertEqual(plan_fix.selected, ("tests/test_fixture_consumer.py",))

            # 6. Full-suite trigger via pyproject.toml
            plan_full = select_tests_for_changes(
                root,
                {"pyproject.toml": ("[project]\n", "[project]\nversion='0.2'\n")},
                cfg,
                index=idx,
            )
            self.assertTrue(plan_full.full_suite_triggered)
            self.assertEqual(len(plan_full.selected), 7)

            # 7. Missing always_run fails closed to full suite and records missing path
            cfg_missing = MergeGateConfig(always_run=("tests/test_does_not_exist.py",))
            plan_missing = select_tests_for_changes(root, {}, cfg_missing, index=idx)
            self.assertTrue(plan_missing.full_suite_triggered)
            self.assertEqual(plan_missing.missing_always_run, ("tests/test_does_not_exist.py",))
            self.assertEqual(len(plan_missing.selected), 7)

    def test_multiline_imports_with_inline_comments_and_parens(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src" / "pkg").mkdir(parents=True)
            (root / "tests").mkdir(parents=True)

            (root / "src" / "pkg" / "constants.py").write_text(
                "MAX_ITEMS = 10\nPI = 3.14\n",
                encoding="utf-8",
            )
            (root / "src" / "pkg" / "engine.py").write_text(
                "def engine_step(x: int) -> int:\n    return x + 1\n",
                encoding="utf-8",
            )
            (root / "tests" / "other.py").write_text("VALUE = 1\n", encoding="utf-8")
            (root / "tests" / "helpers.py").write_text(
                "from pkg.engine import engine_step\n"
                "def _private_step() -> int:\n"
                "    return engine_step(2)\n"
                "def run_fixture() -> int:\n"
                "    return _private_step()\n",
                encoding="utf-8",
            )
            (root / "tests" / "test_multiline_const.py").write_text(
                "from pkg.constants import (\n"
                "    MAX_ITEMS,  # note (paren)\n"
                "    PI,  # short uppercase constant after comment with )\n"
                ")\n"
                "def test_pi() -> None:\n"
                "    assert MAX_ITEMS > 0 and PI > 3\n",
                encoding="utf-8",
            )
            (root / "tests" / "test_multiline_helper.py").write_text(
                "from tests import (\n"
                "    other,  # note)\n"
                "    helpers,  # 1-hop helper module after comment with )\n"
                ")\n"
                "def test_h() -> None:\n"
                "    assert other.VALUE == 1 and helpers.run_fixture() == 3\n",
                encoding="utf-8",
            )
            (root / "tests" / "test_unrelated.py").write_text(
                "def test_noop() -> None:\n    assert True\n",
                encoding="utf-8",
            )

            cfg = MergeGateConfig()
            idx = SelectorIndex.build(root, cfg)

            plan_pi = select_tests_for_changes(
                root,
                {"src/pkg/constants.py": ("MAX_ITEMS = 10\nPI = 3.14\n", "MAX_ITEMS = 10\nPI = 3.14159\n")},
                cfg,
                index=idx,
            )
            self.assertEqual(plan_pi.selected, ("tests/test_multiline_const.py",))
            self.assertEqual(plan_pi["tests/test_multiline_const.py"], ("constants.PI",))

            plan_helper = select_tests_for_changes(
                root,
                {
                    "src/pkg/engine.py": (
                        "def engine_step(x: int) -> int:\n    return x + 1\n",
                        "def engine_step(x: int) -> int:\n    return x + 2\n",
                    )
                },
                cfg,
                index=idx,
            )
            self.assertEqual(plan_helper.selected, ("tests/test_multiline_helper.py",))
            self.assertEqual(plan_helper["tests/test_multiline_helper.py"], ("engine_step",))

    def test_docstrings_comments_and_prose_strings_do_not_false_select(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src" / "pkg").mkdir(parents=True)
            (root / "tests").mkdir(parents=True)

            hooks_base = (
                "def stop() -> int:\n"
                "    return 1\n\n"
                "def cover() -> int:\n"
                "    return 2\n\n"
                "class Runner:\n"
                "    def fit(self, x: int) -> int:\n"
                "        return x + 1\n"
            )
            (root / "src" / "pkg" / "hooks.py").write_text(hooks_base, encoding="utf-8")

            # Helper and conftest files whose docstrings and comments mention stop/cover/.fit(
            (root / "tests" / "helpers.py").write_text(
                '"""Helper module mentioning stop, cover, and obj.fit(x) in docstring."""\n'
                "# Comment referencing stop, cover, and Runner.fit(1)\n"
                "def make_unrelated_value() -> int:\n"
                '    """Docstring mentioning stop and cover and .fit(."""\n'
                "    msg = 'prose stop cover .fit('\n"
                "    return len(msg)\n",
                encoding="utf-8",
            )
            (root / "tests" / "conftest.py").write_text(
                '"""Conftest docstring referencing stop and cover."""\n'
                "def benign_fixture() -> int:\n"
                '    """Should stop and cover .fit( in docstring only."""\n'
                "    # stop cover .fit(\n"
                "    return 42\n",
                encoding="utf-8",
            )

            # Unrelated test files that only mention stop, cover, and .fit( in prose/comments
            (root / "tests" / "test_prose_only.py").write_text(
                '"""Module docstring explaining stop, cover, and runner.fit(1)."""\n'
                "# Comment: verify stop and cover and obj.fit(x)\n"
                "class TestProse:\n"
                '    """Class docstring with stop, cover, and .fit(."""\n'
                "    def test_stop_and_cover_message(self) -> None:\n"
                '        """Function docstring: should stop and cover .fit(."""\n'
                "        cond = True  # stop cover .fit(\n"
                '        assert cond, "should stop and cover .fit("\n',
                encoding="utf-8",
            )
            (root / "tests" / "test_helper_prose_consumer.py").write_text(
                "from tests.helpers import make_unrelated_value\n"
                "def test_uses_helper(benign_fixture: int) -> None:\n"
                "    assert make_unrelated_value() > 0 and benign_fixture == 42\n",
                encoding="utf-8",
            )

            # Real code references that MUST be selected
            (root / "tests" / "test_real_call.py").write_text(
                "from pkg.hooks import stop\n"
                "def test_call_stop() -> None:\n"
                "    assert stop() == 1\n",
                encoding="utf-8",
            )
            (root / "tests" / "test_real_attr.py").write_text(
                "import pkg.hooks as hooks\n"
                "def test_attr_cover() -> None:\n"
                "    assert hooks.cover() == 2\n",
                encoding="utf-8",
            )
            (root / "tests" / "test_monkeypatch_obj.py").write_text(
                "import pkg.hooks as hooks\n"
                "def test_mp_obj(monkeypatch) -> None:\n"
                '    monkeypatch.setattr(hooks, "stop", lambda: 9)\n',
                encoding="utf-8",
            )
            (root / "tests" / "test_monkeypatch_dotted.py").write_text(
                "def test_mp_dotted(monkeypatch) -> None:\n"
                '    monkeypatch.setattr("pkg.hooks.cover", lambda: 9)\n',
                encoding="utf-8",
            )
            (root / "tests" / "test_mock_patch.py").write_text(
                "from unittest import mock\n"
                "def test_patch_stop() -> None:\n"
                '    with mock.patch("pkg.hooks.stop", return_value=7):\n'
                "        assert True\n",
                encoding="utf-8",
            )
            (root / "tests" / "test_real_fit.py").write_text(
                "from pkg.hooks import Runner\n"
                "def test_fit() -> None:\n"
                "    assert Runner().fit(3) == 4\n",
                encoding="utf-8",
            )
            (root / "tests" / "test_patch_object_fit.py").write_text(
                "from unittest.mock import patch\n"
                "from pkg.hooks import Runner\n"
                "def test_patch_fit() -> None:\n"
                '    with patch.object(Runner, "fit", return_value=99):\n'
                "        assert True\n",
                encoding="utf-8",
            )

            cfg = MergeGateConfig()
            idx = SelectorIndex.build(root, cfg)

            plan_stop = select_tests_for_changes(
                root,
                {"src/pkg/hooks.py": (hooks_base, hooks_base.replace("return 1", "return 10"))},
                cfg,
                index=idx,
            )
            self.assertEqual(
                plan_stop.selected,
                (
                    "tests/test_mock_patch.py",
                    "tests/test_monkeypatch_obj.py",
                    "tests/test_real_call.py",
                ),
            )

            plan_cover = select_tests_for_changes(
                root,
                {"src/pkg/hooks.py": (hooks_base, hooks_base.replace("return 2", "return 20"))},
                cfg,
                index=idx,
            )
            self.assertEqual(
                plan_cover.selected,
                (
                    "tests/test_monkeypatch_dotted.py",
                    "tests/test_real_attr.py",
                ),
            )

            plan_fit = select_tests_for_changes(
                root,
                {"src/pkg/hooks.py": (hooks_base, hooks_base.replace("return x + 1", "return x + 2"))},
                cfg,
                index=idx,
            )
            self.assertEqual(
                plan_fit.selected,
                (
                    "tests/test_patch_object_fit.py",
                    "tests/test_real_fit.py",
                ),
            )

            # Verify direct extract_code_references details (slices, usefixtures, replacement values)
            refs = extract_code_references(
                "import pytest\n"
                "@pytest.mark.usefixtures('shared_env', 'temp_dir')\n"
                "def test_fn(monkeypatch):\n"
                "    val = Outer.Inner.method()\n"
                '    monkeypatch.setattr("pkg.hooks.MODE", "prose_only_value")\n'
            )
            self.assertIsInstance(refs, CodeReferences)
            self.assertIn("shared_env", refs.idents)
            self.assertIn("temp_dir", refs.idents)
            self.assertIn("Outer.Inner", refs.dotted)
            self.assertIn("Inner.method", refs.dotted)
            self.assertIn("Outer.Inner.method", refs.dotted)
            self.assertIn("hooks.MODE", refs.dotted)
            self.assertNotIn("prose_only_value", refs.idents)
            self.assertNotIn("test_fn", refs.idents)

    def test_syntax_error_test_file_fallback_strips_prose(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src" / "pkg").mkdir(parents=True)
            (root / "tests").mkdir(parents=True)

            hooks_base = (
                "def stop() -> int:\n"
                "    return 1\n\n"
                "def cover() -> int:\n"
                "    return 2\n\n"
                "def active_hook() -> int:\n"
                "    return 3\n\n"
                "def patched_hook() -> int:\n"
                "    return 4\n"
            )
            (root / "src" / "pkg" / "hooks.py").write_text(hooks_base, encoding="utf-8")

            # Broken test file with SyntaxError: docstrings/comments/strings mention stop and cover
            # both before and after the syntax error line, while executable code calls active_hook().
            (root / "tests" / "test_broken_syntax.py").write_text(
                '"""Module docstring mentioning stop, cover, and obj.fit(1)."""\n'
                "# Leading comment with stop and cover\n"
                "def test_broken(monkeypatch):\n"
                '    monkeypatch.setattr(hooks, "patched_hook", lambda: 9)\n'
                "    assert active_hook( == 3\n"
                "    # Trailing comment after syntax error mentioning stop and cover\n"
                '    note = r"trailing prose stop and cover .fit("\n',
                encoding="utf-8",
            )

            cfg = MergeGateConfig()
            idx = SelectorIndex.build(root, cfg)

            plan_stop = select_tests_for_changes(
                root,
                {"src/pkg/hooks.py": (hooks_base, hooks_base.replace("return 1", "return 11"))},
                cfg,
                index=idx,
            )
            self.assertEqual(plan_stop.selected, ())

            plan_cover = select_tests_for_changes(
                root,
                {"src/pkg/hooks.py": (hooks_base, hooks_base.replace("return 2", "return 22"))},
                cfg,
                index=idx,
            )
            self.assertEqual(plan_cover.selected, ())

            plan_active = select_tests_for_changes(
                root,
                {"src/pkg/hooks.py": (hooks_base, hooks_base.replace("return 3", "return 33"))},
                cfg,
                index=idx,
            )
            self.assertEqual(plan_active.selected, ("tests/test_broken_syntax.py",))

            plan_patched = select_tests_for_changes(
                root,
                {"src/pkg/hooks.py": (hooks_base, hooks_base.replace("return 4", "return 44"))},
                cfg,
                index=idx,
            )
            self.assertEqual(plan_patched.selected, ("tests/test_broken_syntax.py",))


if __name__ == "__main__":
    unittest.main()
