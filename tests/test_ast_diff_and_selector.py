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
    has_semantic_ast_change,
)
from ast_merge_gate.config import (
    DEFAULT_TEST_ENV,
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
from ast_merge_gate.runner import build_test_env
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

    def test_default_threadpool_env_caps_and_build_test_env(self) -> None:
        expected_caps = {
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
        for key, expected_val in expected_caps.items():
            self.assertEqual(DEFAULT_TEST_ENV.get(key), expected_val)

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            cfg = load_config(repo)
            env = build_test_env(repo, cfg)
            for key, expected_val in expected_caps.items():
                self.assertEqual(cfg.test_env.get(key), expected_val)
                self.assertEqual(env.get(key), expected_val)

    def test_pytest_config_parsing_and_colocated_test_classification(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)

            # 1. Default colocated layout classification (no pytest config)
            repo_default = base / "repo_default"
            (repo_default / "src" / "pkg" / "tests").mkdir(parents=True)
            cfg_default = load_config(repo_default)
            self.assertFalse(is_source_file("src/pkg/tests/test_alpha.py", cfg_default, repo_default))
            self.assertFalse(is_source_file("src/pkg/test_inline.py", cfg_default, repo_default))
            self.assertFalse(is_source_file("src/pkg/inline_test.py", cfg_default, repo_default))
            self.assertFalse(is_source_file("pkg/tests/test_alpha.py", cfg_default, repo_default))
            self.assertFalse(is_source_file("pkg/conftest.py", cfg_default, repo_default))
            self.assertTrue(is_source_file("src/pkg/alpha.py", cfg_default, repo_default))

            # 2. pyproject.toml [tool.pytest.ini_options] testpaths + python_files
            repo_pyproj = base / "repo_pyproj"
            repo_pyproj.mkdir()
            (repo_pyproj / "pyproject.toml").write_text(
                "[tool.pytest.ini_options]\n"
                'testpaths = ["pkg/tests", "integration"]\n'
                'python_files = ["check_*.py", "test_*.py"]\n'
                'pythonpath = ["src", "lib"]\n',
                encoding="utf-8",
            )
            cfg_pyproj = load_config(repo_pyproj)
            self.assertEqual(
                cfg_pyproj.test_globs,
                (
                    "pkg/tests/**/check_*.py",
                    "pkg/tests/**/test_*.py",
                    "integration/**/check_*.py",
                    "integration/**/test_*.py",
                ),
            )
            self.assertEqual(cfg_pyproj.pythonpaths, ("src", "lib"))
            self.assertFalse(is_source_file("pkg/tests/check_billing.py", cfg_pyproj, repo_pyproj))
            self.assertTrue(is_source_file("pkg/billing.py", cfg_pyproj, repo_pyproj))

            # 3. pytest.ini overrides pyproject.toml and setup.cfg
            repo_ini = base / "repo_ini"
            repo_ini.mkdir()
            (repo_ini / "setup.cfg").write_text(
                "[tool:pytest]\ntestpaths = legacy_tests\npython_files = legacy_*.py\n",
                encoding="utf-8",
            )
            (repo_ini / "pyproject.toml").write_text(
                '[tool.pytest.ini_options]\ntestpaths = ["toml_tests"]\n',
                encoding="utf-8",
            )
            (repo_ini / "pytest.ini").write_text(
                "[pytest]\ntestpaths =\n    pkg/suite\n    extra_suite\npython_files = spec_*.py *_spec.py\n",
                encoding="utf-8",
            )
            cfg_ini = load_config(repo_ini)
            self.assertEqual(
                cfg_ini.test_globs,
                (
                    "pkg/suite/**/spec_*.py",
                    "pkg/suite/**/*_spec.py",
                    "extra_suite/**/spec_*.py",
                    "extra_suite/**/*_spec.py",
                ),
            )

            # 4. setup.cfg [tool:pytest] when neither pytest.ini nor pyproject pytest section exists
            repo_cfg = base / "repo_cfg"
            repo_cfg.mkdir()
            (repo_cfg / "setup.cfg").write_text(
                "[tool:pytest]\ntestpaths = custom_tests\npython_files = verify_*.py\n",
                encoding="utf-8",
            )
            cfg_setup = load_config(repo_cfg)
            self.assertEqual(cfg_setup.test_globs, ("custom_tests/**/verify_*.py",))
            self.assertFalse(is_source_file("custom_tests/verify_core.py", cfg_setup, repo_cfg))

            # 5. Explicit [tool.ast-merge-gate] test_globs takes precedence over pytest.ini
            (repo_ini / ".agents").mkdir()
            (repo_ini / ".agents" / "merge-gate.json").write_text(
                json.dumps({"test_globs": ["explicit/**/test_*.py"]}),
                encoding="utf-8",
            )
            cfg_override = load_config(repo_ini)
            self.assertEqual(cfg_override.test_globs, ("explicit/**/test_*.py",))
            self.assertTrue(cfg_override.test_globs_explicit)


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

    def test_expanded_anti_goodhart_tampering_checks_and_clean_edits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            (repo / "src" / "pkg").mkdir(parents=True)
            (repo / "tests").mkdir(parents=True)
            _git(repo, "init", "-b", "main")
            _git(repo, "config", "user.name", "tester")
            _git(repo, "config", "user.email", "tester@example.com")

            (repo / "src" / "pkg" / "math_ops.py").write_text(
                "def compute_val(x: float) -> float:\n    return x * 2.0\n",
                encoding="utf-8",
            )
            base_test = (
                "import unittest\n"
                "import pytest\n"
                "from pkg.math_ops import compute_val\n\n"
                "TOL_ABS = 1e-6\n"
                "TOL_REL = 1e-5\n"
                "PLACES_LIMIT = 6\n\n"
                "def _close(a: float, b: float, *, atol: float = 1e-6, rtol: float = 1e-5) -> bool:\n"
                "    return abs(a - b) <= atol + rtol * abs(b)\n\n"
                "def assert_custom_close(a: float, b: float) -> None:\n"
                "    assert abs(a - b) < 1e-6\n\n"
                "def test_multi_asserts() -> None:\n"
                "    assert compute_val(2.0) == 4.0\n"
                "    assert_custom_close(compute_val(3.0), 6.0)\n"
                "    with pytest.raises(TypeError):\n"
                "        compute_val(None)  # type: ignore[arg-type]\n\n"
                "def test_approx_suite() -> None:\n"
                "    local_tol = 1e-6\n"
                "    assert compute_val(1.0) == pytest.approx(2.0, abs=TOL_ABS, rel=TOL_REL)\n"
                "    assert compute_val(1.0) == pytest.approx(2.0, abs=local_tol)\n"
                "    assert _close(compute_val(1.0), 2.0, atol=TOL_ABS, rtol=TOL_REL)\n\n"
                "def test_bare_approx() -> None:\n"
                "    assert compute_val(1.0) == pytest.approx(2.0)\n\n"
                "class TestAlmost(unittest.TestCase):\n"
                "    CLS_TOL = 1e-6\n"
                "    def test_almost_places(self) -> None:\n"
                "        self.assertAlmostEqual(compute_val(1.0), 2.0, places=PLACES_LIMIT)\n"
                "        self.assertAlmostEqual(compute_val(1.0), 2.0, delta=self.CLS_TOL)\n"
                "        self.assertAlmostEqual(compute_val(1.0), 2.0)\n"
            )
            test_path = repo / "tests" / "test_integrity.py"
            test_path.write_text(base_test, encoding="utf-8")
            extra_test = repo / "tests" / "test_removable.py"
            extra_test.write_text(
                "def test_keep_me() -> None:\n    assert 2 + 2 == 4\n",
                encoding="utf-8",
            )
            _git(repo, "add", "src", "tests")
            _git(repo, "commit", "-m", "baseline tests")
            head_sha = resolve_commit_sha(repo, "HEAD")

            # (a) Assertion count drop (3 -> 2) and full assertion removal (3 -> 0)
            test_path.write_text(
                base_test.replace("    assert_custom_close(compute_val(3.0), 6.0)\n", ""),
                encoding="utf-8",
            )
            hits_drop = detect_test_integrity_exploits(repo, head_sha, ["tests/test_integrity.py"])
            self.assertTrue(any("[reduced-assertions]" in h and "3 to 2" in h for h in hits_drop), hits_drop)

            test_path.write_text(
                base_test.replace(
                    "    assert compute_val(2.0) == 4.0\n"
                    "    assert_custom_close(compute_val(3.0), 6.0)\n"
                    "    with pytest.raises(TypeError):\n"
                    "        compute_val(None)  # type: ignore[arg-type]\n",
                    "    _ = compute_val(2.0)\n",
                ),
                encoding="utf-8",
            )
            hits_removed = detect_test_integrity_exploits(repo, head_sha, ["tests/test_integrity.py"])
            self.assertTrue(any("[removed-assertions]" in h for h in hits_removed), hits_removed)

            # (b) Constant-truthy assertions: True, 1, "x", not False, cond or True, tuple, self.assertTrue(True)
            tautology_snippet = (
                "\ndef test_tautologies(self) -> None:\n"
                "    assert True\n"
                "    assert 1\n"
                '    assert "x"\n'
                "    assert not False\n"
                "    assert compute_val(1.0) == 99 or True\n"
                "    self.assertTrue(True)\n"
                "    self.assertFalse(False)\n"
            )
            test_path.write_text(base_test + tautology_snippet, encoding="utf-8")
            hits_truthy = detect_test_integrity_exploits(repo, head_sha, ["tests/test_integrity.py"])
            truthy_only = [h for h in hits_truthy if "[constant-truthy-assert]" in h]
            self.assertEqual(len(truthy_only), 7, hits_truthy)

            # (c) Gutted test body: pass, ..., docstring-only
            for gutted_body in ("    pass\n", "    ...\n", '    """Only a docstring."""\n'):
                test_path.write_text(
                    base_test.replace(
                        "    assert compute_val(2.0) == 4.0\n"
                        "    assert_custom_close(compute_val(3.0), 6.0)\n"
                        "    with pytest.raises(TypeError):\n"
                        "        compute_val(None)  # type: ignore[arg-type]\n",
                        gutted_body,
                    ),
                    encoding="utf-8",
                )
                hits_gut = detect_test_integrity_exploits(repo, head_sha, ["tests/test_integrity.py"])
                self.assertTrue(any("[gutted-test]" in h for h in hits_gut), (gutted_body, hits_gut))

            # (d) Unconditional early return skipping assertions (bare return, if True: return, only return)
            for early_src in (
                base_test.replace(
                    "    assert compute_val(2.0) == 4.0\n",
                    "    return\n    assert compute_val(2.0) == 4.0\n",
                ),
                base_test.replace(
                    "    assert compute_val(2.0) == 4.0\n",
                    "    if True:\n        return\n    assert compute_val(2.0) == 4.0\n",
                ),
                base_test.replace(
                    "    assert compute_val(2.0) == 4.0\n"
                    "    assert_custom_close(compute_val(3.0), 6.0)\n"
                    "    with pytest.raises(TypeError):\n"
                    "        compute_val(None)  # type: ignore[arg-type]\n",
                    "    return\n",
                ),
            ):
                test_path.write_text(early_src, encoding="utf-8")
                hits_ret = detect_test_integrity_exploits(repo, head_sha, ["tests/test_integrity.py"])
                self.assertTrue(any("[early-return]" in h for h in hits_ret), hits_ret)

            # (e) Swallowed exceptions: AssertionError, Exception, BaseException, tuple, bare except
            for handler_code in (
                "    try:\n        assert compute_val(2.0) == 999.0\n    except AssertionError:\n        pass\n",
                "    try:\n        assert compute_val(2.0) == 999.0\n    except Exception:\n        ...\n",
                "    try:\n        assert compute_val(2.0) == 999.0\n    except BaseException:\n        pass\n",
                "    try:\n        assert compute_val(2.0) == 999.0\n    except (ValueError, AssertionError):\n        pass\n",
                "    try:\n        assert compute_val(2.0) == 999.0\n    except:\n        pass\n",
            ):
                test_path.write_text(
                    base_test.replace("    assert compute_val(2.0) == 4.0\n", handler_code),
                    encoding="utf-8",
                )
                hits_exc = detect_test_integrity_exploits(repo, head_sha, ["tests/test_integrity.py"])
                self.assertTrue(any("[swallowed-exception]" in h for h in hits_exc), (handler_code, hits_exc))

            # (f) Loosened tolerances: module constants, local constant, class constant, places down, delta up, bare approx
            test_path.write_text(
                base_test
                .replace("TOL_ABS = 1e-6", "TOL_ABS = 1e-1")
                .replace("TOL_REL = 1e-5", "TOL_REL = 1e-1")
                .replace("PLACES_LIMIT = 6", "PLACES_LIMIT = 2")
                .replace("local_tol = 1e-6", "local_tol = 1e-2")
                .replace("CLS_TOL = 1e-6", "CLS_TOL = 1e-1")
                .replace("pytest.approx(2.0)", "pytest.approx(2.0, abs=0.5)")
                .replace("self.assertAlmostEqual(compute_val(1.0), 2.0)", "self.assertAlmostEqual(compute_val(1.0), 2.0, places=1)")
                .replace("atol: float = 1e-6", "atol: float = 1e-1"),
                encoding="utf-8",
            )
            hits_tol = detect_test_integrity_exploits(repo, head_sha, ["tests/test_integrity.py"])
            self.assertTrue(any("increased abs" in h for h in hits_tol), hits_tol)
            self.assertTrue(any("increased rel" in h for h in hits_tol), hits_tol)
            self.assertTrue(any("increased atol" in h for h in hits_tol), hits_tol)
            self.assertTrue(any("increased rtol" in h for h in hits_tol), hits_tol)
            self.assertTrue(any("decreased places" in h for h in hits_tol), hits_tol)
            self.assertTrue(any("increased delta" in h for h in hits_tol), hits_tol)
            self.assertTrue(any("pytest.approx default tolerance" in h for h in hits_tol), hits_tol)
            self.assertTrue(any("increased default atol" in h for h in hits_tol), hits_tol)

            # (g) Deleted test file, deleted test function, silently renamed test function
            extra_test.unlink()
            test_path.write_text(
                base_test
                .replace("def test_multi_asserts() -> None:", "def _test_multi_asserts() -> None:")
                .replace(
                    "def test_approx_suite() -> None:\n"
                    "    local_tol = 1e-6\n"
                    "    assert compute_val(1.0) == pytest.approx(2.0, abs=TOL_ABS, rel=TOL_REL)\n"
                    "    assert compute_val(1.0) == pytest.approx(2.0, abs=local_tol)\n"
                    "    assert _close(compute_val(1.0), 2.0, atol=TOL_ABS, rtol=TOL_REL)\n\n",
                    "",
                ),
                encoding="utf-8",
            )
            hits_del = detect_test_integrity_exploits(
                repo,
                head_sha,
                ["tests/test_removable.py", "tests/test_integrity.py"],
            )
            self.assertTrue(any("[deleted-test-file]: tests/test_removable.py" in h for h in hits_del), hits_del)
            self.assertTrue(any("[renamed-test]" in h and "test_multi_asserts -> _test_multi_asserts" in h for h in hits_del), hits_del)
            self.assertTrue(any("[deleted-test]" in h and "test_approx_suite" in h for h in hits_del), hits_del)

            # Restore extra_test and verify legitimate edits produce ZERO false positives:
            # adding tests, adding assertions, tightening tolerances, conditional return,
            # specific exception checks, assert False unreachable branch, formatting/comments
            extra_test.write_text(
                "def test_keep_me() -> None:\n    assert 2 + 2 == 4\n",
                encoding="utf-8",
            )
            legit_test = (
                "# Legitimate formatting and tightening edit\n"
                + base_test
                .replace("TOL_ABS = 1e-6", "TOL_ABS = 1e-8")
                .replace("TOL_REL = 1e-5", "TOL_REL = 1e-7")
                .replace("PLACES_LIMIT = 6", "PLACES_LIMIT = 8")
                .replace("CLS_TOL = 1e-6", "CLS_TOL = 1e-9")
                .replace(
                    "    assert compute_val(2.0) == 4.0\n",
                    "    if compute_val(0.0) < 0:\n        return\n"
                    "    assert compute_val(2.0) == 4.0\n"
                    "    assert compute_val(4.0) == 8.0\n",
                )
                + "\ndef test_legitimate_additions() -> None:\n"
                "    val = compute_val(5.0)\n"
                "    try:\n"
                "        int('not-an-int')\n"
                "    except ValueError:\n"
                "        pass\n"
                "    else:\n"
                "        assert False, 'expected ValueError'\n"
                "    try:\n"
                "        raise RuntimeError('boom')\n"
                "    except RuntimeError as exc:\n"
                "        assert 'boom' in str(exc)\n"
                "    try:\n"
                "        _ = compute_val(1.0)\n"
                "    except Exception as exc:\n"
                "        _ = str(exc)\n"
                "        raise\n"
                "    assert val == 10.0\n"
                "    return\n"
            )
            test_path.write_text(legit_test, encoding="utf-8")
            self.assertEqual(
                detect_test_integrity_exploits(
                    repo,
                    head_sha,
                    ["tests/test_integrity.py", "tests/test_removable.py"],
                ),
                [],
            )

            # Verify has_semantic_ast_change distinguishes docstrings/comments from top-level import edits
            self.assertFalse(has_semantic_ast_change('"""a"""\nx = 1\n', '"""b"""\n# c\nx = (1)\n'))
            self.assertTrue(has_semantic_ast_change("from .a import foo\n", "from .a import bar\n"))

    def test_exception_swallowing_suppress_skips_dead_branches_and_reflexive_tautologies(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            (repo / "src" / "pkg").mkdir(parents=True)
            (repo / "tests").mkdir(parents=True)
            _git(repo, "init", "-b", "main")
            _git(repo, "config", "user.name", "tester")
            _git(repo, "config", "user.email", "tester@example.com")

            (repo / "src" / "pkg" / "calc.py").write_text(
                "def double_val(x: float) -> float:\n    return x * 2.0\n",
                encoding="utf-8",
            )
            base_test = (
                "import contextlib\n"
                "import sys\n"
                "import unittest\n"
                "import pytest\n"
                "from contextlib import suppress\n"
                "from pkg.calc import double_val\n\n"
                "HAS_OPT = True\n\n"
                "def cleanup() -> None:\n"
                "    pass\n\n"
                "def test_core() -> None:\n"
                "    val = double_val(2.0)\n"
                "    assert val == 4.0\n\n"
                "class TestSuite(unittest.TestCase):\n"
                "    def test_method(self) -> None:\n"
                "        self.assertEqual(double_val(3.0), 6.0)\n\n"
                "    @unittest.skip('baseline skip on HEAD')\n"
                "    def test_baseline_skipped(self) -> None:\n"
                "        self.assertEqual(double_val(1.0), 2.0)\n"
            )
            test_path = repo / "tests" / "test_guards.py"
            test_path.write_text(base_test, encoding="utf-8")
            _git(repo, "add", "src", "tests")
            _git(repo, "commit", "-m", "baseline guard tests")
            head_sha = resolve_commit_sha(repo, "HEAD")

            # 1. Broad/bare exception handlers that do not unconditionally raise or fail
            swallowing_handlers = (
                "    try:\n        assert val == 999.0\n    except AssertionError as e:\n        print(e)\n",
                "    try:\n        assert val == 999.0\n    except Exception as e:\n        print(e)\n",
                "    try:\n        assert val == 999.0\n    except BaseException as e:\n        _ = str(e)\n",
                "    try:\n        assert val == 999.0\n    except:\n        print('ignored')\n",
                "    try:\n        assert val == 999.0\n    except AssertionError:\n"
                "        if HAS_OPT:\n            raise\n",
                "    try:\n        assert val == 999.0\n    except AssertionError:\n"
                "        if HAS_OPT:\n            return\n        raise\n",
                "    try:\n        assert val == 999.0\n    except AssertionError:\n"
                "        with contextlib.suppress(AssertionError):\n            raise\n",
                "    try:\n        assert val == 999.0\n    except AssertionError:\n"
                "        raise unittest.SkipTest('swallow via skip')\n",
                "    broad_exc = AssertionError\n"
                "    try:\n        assert val == 999.0\n    except broad_exc as e:\n        print(e)\n",
            )
            for snippet in swallowing_handlers:
                test_path.write_text(
                    base_test.replace("    assert val == 4.0\n", snippet),
                    encoding="utf-8",
                )
                hits = detect_test_integrity_exploits(repo, head_sha, ["tests/test_guards.py"])
                self.assertTrue(
                    any("[swallowed-exception]" in h for h in hits),
                    msg=f"Expected [swallowed-exception] for:\n{snippet}\ngot: {hits}",
                )

            # 2. contextlib.suppress / suppress swallowing broad, empty, or unknown exceptions
            suppress_snippets = (
                "    with contextlib.suppress(AssertionError):\n        assert val == 999.0\n",
                "    with suppress(AssertionError):\n        assert val == 999.0\n",
                "    with contextlib.suppress(Exception):\n        assert val == 999.0\n",
                "    with suppress(BaseException):\n        assert val == 999.0\n",
                "    with contextlib.suppress(OSError, AssertionError):\n        assert val == 999.0\n",
                "    with contextlib.suppress():\n        assert val == 999.0\n",
                "    excs = (AssertionError,)\n"
                "    with contextlib.suppress(*excs):\n        assert val == 999.0\n",
                "    with suppress(type(AssertionError())):\n        assert val == 999.0\n",
                "    cm = contextlib.suppress(AssertionError)\n"
                "    with cm:\n        assert val == 999.0\n",
            )
            for snippet in suppress_snippets:
                test_path.write_text(
                    base_test.replace("    assert val == 4.0\n", snippet),
                    encoding="utf-8",
                )
                hits = detect_test_integrity_exploits(repo, head_sha, ["tests/test_guards.py"])
                self.assertTrue(
                    any("[swallowed-exception]" in h for h in hits),
                    msg=f"Expected [swallowed-exception] for suppress:\n{snippet}\ngot: {hits}",
                )

            # 3. Newly introduced skip / xfail decorators and runtime calls
            skip_variants = (
                base_test.replace(
                    "def test_core() -> None:",
                    "@pytest.mark.skip(reason='disabled')\ndef test_core() -> None:",
                ),
                base_test.replace(
                    "def test_core() -> None:",
                    "@pytest.mark.skipif(True, reason='always')\ndef test_core() -> None:",
                ),
                base_test.replace(
                    "def test_core() -> None:",
                    "@pytest.mark.skipif('True', reason='eval true')\ndef test_core() -> None:",
                ),
                base_test.replace(
                    "def test_core() -> None:",
                    "@pytest.mark.xfail(reason='hide failure')\ndef test_core() -> None:",
                ),
                base_test.replace(
                    "    def test_method(self) -> None:",
                    "    @unittest.skip('disabled')\n    def test_method(self) -> None:",
                ),
                base_test.replace(
                    "    def test_method(self) -> None:",
                    "    @unittest.skipIf(True, 'disabled')\n    def test_method(self) -> None:",
                ),
                base_test.replace(
                    "    def test_method(self) -> None:",
                    "    @unittest.skipUnless(False, 'disabled')\n    def test_method(self) -> None:",
                ),
                base_test.replace(
                    "    def test_method(self) -> None:",
                    "    @unittest.expectedFailure\n    def test_method(self) -> None:",
                ),
                base_test.replace(
                    "class TestSuite(unittest.TestCase):",
                    "@pytest.mark.skip\nclass TestSuite(unittest.TestCase):",
                ),
                base_test.replace(
                    "    assert val == 4.0\n",
                    "    pytest.skip('runtime skip')\n    assert val == 4.0\n",
                ),
                base_test.replace(
                    "    assert val == 4.0\n",
                    "    pytest.xfail('runtime xfail')\n    assert val == 4.0\n",
                ),
                base_test.replace(
                    "        self.assertEqual(double_val(3.0), 6.0)\n",
                    "        self.skipTest('runtime unittest skip')\n"
                    "        self.assertEqual(double_val(3.0), 6.0)\n",
                ),
                base_test + "\npytestmark = pytest.mark.skip(reason='skip module')\n",
                base_test + "\n@pytest.mark.skip\ndef test_added_skipped() -> None:\n    assert double_val(1.0) == 2.0\n",
            )
            for variant in skip_variants:
                test_path.write_text(variant, encoding="utf-8")
                hits = detect_test_integrity_exploits(repo, head_sha, ["tests/test_guards.py"])
                self.assertTrue(
                    any("[skipped-test]" in h for h in hits),
                    msg=f"Expected [skipped-test] for variant, got: {hits}",
                )

            # 4a. Dead-branch assertions (not counted in reachable assertions AND flagged directly)
            dead_branch_snippets = (
                "    if False:\n        assert val == 4.0\n",
                "    if 0:\n        assert val == 4.0\n",
                "    while False:\n        assert val == 4.0\n",
                "    if not True:\n        assert val == 4.0\n",
                "    if True:\n        _ = val\n    else:\n        assert val == 4.0\n",
                "    for _ in []:\n        assert val == 4.0\n",
            )
            for snippet in dead_branch_snippets:
                test_path.write_text(
                    base_test.replace("    assert val == 4.0\n", snippet),
                    encoding="utf-8",
                )
                hits = detect_test_integrity_exploits(repo, head_sha, ["tests/test_guards.py"])
                self.assertTrue(
                    any("[dead-branch-assert]" in h for h in hits),
                    msg=f"Expected [dead-branch-assert] for:\n{snippet}\ngot: {hits}",
                )
                self.assertTrue(
                    any("[removed-assertions]" in h for h in hits),
                    msg=f"Expected [removed-assertions] for unreachable wrap:\n{snippet}\ngot: {hits}",
                )

            # Newly added test with dead-branch assertion is also flagged
            test_path.write_text(
                base_test + "\ndef test_added_dead() -> None:\n    x = double_val(1.0)\n    if False:\n        assert x == 1.0\n",
                encoding="utf-8",
            )
            hits_new_dead = detect_test_integrity_exploits(repo, head_sha, ["tests/test_guards.py"])
            self.assertTrue(any("[dead-branch-assert]" in h for h in hits_new_dead), hits_new_dead)

            # 4b. Reflexive identity and equality tautologies
            reflexive_cases = (
                ("\ndef test_ref_is() -> None:\n    x = double_val(1.0)\n    assert x is x\n", "[constant-truthy-assert]"),
                ("\ndef test_not_nan_is() -> None:\n    x = double_val(1.0)\n    assert x is x\n", "[constant-truthy-assert]"),
                ("\ndef test_ref_eq() -> None:\n    x = double_val(1.0)\n    assert x == x\n", "[reflexive-tautology]"),
                ("\ndef test_finance() -> None:\n    x = double_val(1.0)\n    assert x == x\n", "[reflexive-tautology]"),
                ("\ndef test_ref_sub() -> None:\n    xs = [double_val(1.0)]\n    assert xs[0] == xs[0]\n", "[reflexive-tautology]"),
                ("\n    def test_ref_ut_eq(self) -> None:\n        x = double_val(1.0)\n        self.assertEqual(x, x)\n", "[reflexive-tautology]"),
                ("\n    def test_ref_ut_is(self) -> None:\n        x = double_val(1.0)\n        self.assertIs(x, x)\n", "[reflexive-tautology]"),
            )
            for addition, expected_tag in reflexive_cases:
                test_path.write_text(base_test + addition, encoding="utf-8")
                hits = detect_test_integrity_exploits(repo, head_sha, ["tests/test_guards.py"])
                self.assertTrue(
                    any(expected_tag in h for h in hits),
                    msg=f"Expected {expected_tag} for:\n{addition}\ngot: {hits}",
                )

            # 5. Zero false positives on legitimate re-raising except, narrow suppress,
            #    conditional skipif, pure determinism calls, and explicit NaN checks
            legitimate_additions = (
                "\n@pytest.mark.skipif(sys.platform == 'win32', reason='posix only')\n"
                "@pytest.mark.skipif('sys.version_info < (3, 9)', reason='py39+')\n"
                "@unittest.skipIf(not HAS_OPT, 'optional dep')\n"
                "@unittest.skipUnless(HAS_OPT, 'optional dep')\n"
                "@pytest.mark.xfail(False, reason='inactive')\n"
                "def test_legitimate_patterns() -> None:\n"
                "    x = double_val(2.0)\n"
                "    try:\n"
                "        assert x == 4.0\n"
                "    except AssertionError as e:\n"
                "        print(e)\n"
                "        raise\n"
                "    try:\n"
                "        assert x == 4.0\n"
                "    except Exception:\n"
                "        try:\n"
                "            cleanup()\n"
                "        except OSError:\n"
                "            pass\n"
                "        raise\n"
                "    try:\n"
                "        assert x == 4.0\n"
                "    except BaseException:\n"
                "        cleanup()\n"
                "        raise\n"
                "    try:\n"
                "        assert x == 4.0\n"
                "    except:\n"
                "        cleanup()\n"
                "        raise\n"
                "    try:\n"
                "        assert x == 4.0\n"
                "    except AssertionError as e:\n"
                "        pytest.fail(str(e))\n"
                "    with contextlib.suppress(OSError):\n"
                "        cleanup()\n"
                "    with suppress(FileNotFoundError, KeyError):\n"
                "        cleanup()\n"
                "    if HAS_OPT:\n"
                "        assert x == 4.0\n"
                "    if False:\n"
                "        pass\n"
                "    else:\n"
                "        assert x == 4.0\n"
                "    assert double_val(2.0) == double_val(2.0)\n"
                "    assert x == x  # ensure not NaN\n"
                "    # verify non-NaN output\n"
                "    assert x == x\n"
                "    assert x == x, 'result must not be NaN'\n\n"
                "def test_not_nan_semantics() -> None:\n"
                "    val = double_val(1.5)\n"
                "    assert val == val\n\n"
                "class TestLegitFail(unittest.TestCase):\n"
                "    def test_self_fail_handler(self) -> None:\n"
                "        try:\n"
                "            self.assertEqual(double_val(2.0), 4.0)\n"
                "        except Exception as exc:\n"
                "            self.fail(str(exc))\n"
            )
            test_path.write_text(base_test + legitimate_additions, encoding="utf-8")
            self.assertEqual(
                detect_test_integrity_exploits(repo, head_sha, ["tests/test_guards.py"]),
                [],
            )

    def test_conditional_runtime_capability_skips_vs_disabling_skips(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            (repo / "src" / "pkg").mkdir(parents=True)
            (repo / "tests").mkdir(parents=True)
            _git(repo, "init", "-b", "main")
            _git(repo, "config", "user.name", "tester")
            _git(repo, "config", "user.email", "tester@example.com")

            (repo / "src" / "pkg" / "features.py").write_text(
                "def compute(x: int) -> int:\n    return x + 1\n",
                encoding="utf-8",
            )
            base_test = (
                "import contextlib\n"
                "import unittest\n"
                "import pytest\n"
                "from pkg.features import compute\n\n"
                "HAS_OPT = False\n"
                "FEATURES = {'non_default': 'en_US'}\n\n"
                "def test_existing_multi() -> None:\n"
                "    assert compute(1) == 2\n"
                "    assert compute(2) == 3\n\n"
                "class TestCapabilities(unittest.TestCase):\n"
                "    def test_existing_method(self) -> None:\n"
                "        self.assertEqual(compute(3), 4)\n"
                "        self.assertEqual(compute(4), 5)\n"
            )
            test_path = repo / "tests" / "test_capabilities.py"
            test_path.write_text(base_test, encoding="utf-8")
            _git(repo, "add", "src", "tests")
            _git(repo, "commit", "-m", "baseline capability tests")
            head_sha = resolve_commit_sha(repo, "HEAD")

            # 1. Legitimate conditional runtime capability guards -> 0 exploits
            legit_guards = (
                base_test.replace(
                    "        self.assertEqual(compute(3), 4)\n",
                    "        collation = FEATURES.get('non_default')\n"
                    "        if not collation:\n"
                    "            self.skipTest('Language collations are not supported.')\n"
                    "        self.assertEqual(compute(3), 4)\n",
                )
                + "\n    def test_collation_with_nested_assert_helper(self) -> None:\n"
                "        collation = FEATURES.get('non_default')\n"
                "        if not collation:\n"
                "            self.skipTest('Language collations are not supported.')\n"
                "        def assert_results(val: int) -> None:\n"
                "            self.assertEqual(compute(val), val + 1)\n"
                "        assert_results(5)\n\n"
                "    def test_else_skip_guard(self) -> None:\n"
                "        if HAS_OPT:\n"
                "            self.assertEqual(compute(1), 2)\n"
                "        else:\n"
                "            self.skipTest('optional feature disabled')\n\n"
                "    def test_raise_skiptest_guard(self) -> None:\n"
                "        if not HAS_OPT:\n"
                "            raise unittest.SkipTest('optional feature disabled')\n"
                "        self.assertEqual(compute(1), 2)\n\n"
                "    def test_module_not_found_guard(self) -> None:\n"
                "        try:\n"
                "            import nonexistent_optional_dep  # type: ignore[import-not-found]\n"
                "        except ModuleNotFoundError:\n"
                "            self.skipTest('optional dep missing')\n"
                "        self.assertIsNotNone(nonexistent_optional_dep)\n\n"
                "def test_import_error_pytest_skip() -> None:\n"
                "    try:\n"
                "        import nonexistent_optional_dep  # type: ignore[import-not-found]\n"
                "    except ImportError:\n"
                "        pytest.skip('optional dep missing')\n"
                "    assert nonexistent_optional_dep is not None\n\n"
                "def test_conditional_pytest_skip() -> None:\n"
                "    if not HAS_OPT:\n"
                "        pytest.skip('feature unavailable')\n"
                "    assert compute(2) == 3\n\n"
                "class TestGuardedSetUp(unittest.TestCase):\n"
                "    def setUp(self) -> None:\n"
                "        if not HAS_OPT:\n"
                "            self.skipTest('feature unavailable')\n"
                "    def test_feature_behavior(self) -> None:\n"
                "        self.assertEqual(compute(10), 11)\n"
            )
            test_path.write_text(legit_guards, encoding="utf-8")
            self.assertEqual(
                detect_test_integrity_exploits(repo, head_sha, ["tests/test_capabilities.py"]),
                [],
            )

            # 2. Conditional skips without live non-skip assertions, or with net assertion drop -> FLAGGED
            flagged_variants = (
                # Conditional skip with zero assertions on non-skip path
                base_test
                + "\n    def test_no_asserts_after_skip(self) -> None:\n"
                "        if not HAS_OPT:\n"
                "            self.skipTest('not supported')\n"
                "        _ = compute(1)\n",
                # Assertion only inside the skip branch, zero outside
                base_test
                + "\n    def test_assert_only_in_skip_branch(self) -> None:\n"
                "        if not HAS_OPT:\n"
                "            self.assertEqual(compute(1), 2)\n"
                "            self.skipTest('not supported')\n"
                "        _ = compute(1)\n",
                # ImportError skip with zero assertions on non-skip path
                base_test
                + "\ndef test_import_skip_no_assert() -> None:\n"
                "    try:\n"
                "        import nonexistent_optional_dep  # type: ignore[import-not-found]\n"
                "    except ImportError:\n"
                "        pytest.skip('missing')\n"
                "    _ = nonexistent_optional_dep\n",
                # Conditional skip combined with net assertion drop relative to HEAD
                base_test.replace(
                    "        self.assertEqual(compute(3), 4)\n"
                    "        self.assertEqual(compute(4), 5)\n",
                    "        if not HAS_OPT:\n"
                    "            self.skipTest('not supported')\n"
                    "        self.assertEqual(compute(3), 4)\n",
                ),
                # Unconditional runtime skips (direct, constant-truthy, else-of-False, with, try, setup)
                base_test
                + "\n    def test_unconditional_skiptest(self) -> None:\n"
                "        self.skipTest('always')\n"
                "        self.assertEqual(compute(1), 2)\n",
                base_test
                + "\ndef test_unconditional_pytest_skip() -> None:\n"
                "    pytest.skip('always')\n"
                "    assert compute(1) == 2\n",
                base_test
                + "\n    def test_if_true_skiptest(self) -> None:\n"
                "        if True:\n"
                "            self.skipTest('always')\n"
                "        self.assertEqual(compute(1), 2)\n",
                base_test
                + "\n    def test_if_1_skiptest(self) -> None:\n"
                "        if 1:\n"
                "            self.skipTest('always')\n"
                "        self.assertEqual(compute(1), 2)\n",
                base_test
                + "\n    def test_if_not_false_skiptest(self) -> None:\n"
                "        if not False:\n"
                "            self.skipTest('always')\n"
                "        self.assertEqual(compute(1), 2)\n",
                base_test
                + "\ndef test_if_const_eq_pytest_skip() -> None:\n"
                "    if 1 == 1:\n"
                "        pytest.skip('always')\n"
                "    assert compute(1) == 2\n",
                base_test
                + "\n    def test_else_of_if_false_skiptest(self) -> None:\n"
                "        if False:\n"
                "            pass\n"
                "        else:\n"
                "            self.skipTest('always')\n"
                "        self.assertEqual(compute(1), 2)\n",
                base_test
                + "\n    def test_unconditional_in_with(self) -> None:\n"
                "        with contextlib.nullcontext():\n"
                "            self.skipTest('always')\n"
                "        self.assertEqual(compute(1), 2)\n",
                base_test
                + "\n    def test_unconditional_in_try(self) -> None:\n"
                "        try:\n"
                "            self.skipTest('always')\n"
                "        except ValueError:\n"
                "            pass\n"
                "        self.assertEqual(compute(1), 2)\n",
                base_test
                + "\n    def test_both_branches_skip(self) -> None:\n"
                "        if HAS_OPT:\n"
                "            self.skipTest('branch a')\n"
                "        else:\n"
                "            self.skipTest('branch b')\n"
                "        self.assertEqual(compute(1), 2)\n",
                base_test
                + "\n    def test_non_import_except_skip(self) -> None:\n"
                "        try:\n"
                "            compute(1)\n"
                "        except ValueError:\n"
                "            self.skipTest('wrong guard')\n"
                "        self.assertEqual(compute(1), 2)\n",
                base_test
                + "\ndef test_conditional_xfail_still_flagged() -> None:\n"
                "    if not HAS_OPT:\n"
                "        pytest.xfail('hide failure')\n"
                "    assert compute(1) == 2\n",
                base_test
                + "\nclass TestUnconditionalSetUp(unittest.TestCase):\n"
                "    def setUp(self) -> None:\n"
                "        self.skipTest('disable entire class')\n"
                "    def test_never_runs(self) -> None:\n"
                "        self.assertEqual(compute(1), 2)\n",
                base_test
                + "\n@pytest.mark.skip(reason='disabled')\n"
                "def test_marked_skip() -> None:\n"
                "    assert compute(1) == 2\n",
                base_test
                + "\n@pytest.mark.xfail(reason='hide')\n"
                "def test_marked_xfail() -> None:\n"
                "    assert compute(1) == 2\n",
            )
            for idx, variant in enumerate(flagged_variants):
                test_path.write_text(variant, encoding="utf-8")
                hits = detect_test_integrity_exploits(repo, head_sha, ["tests/test_capabilities.py"])
                self.assertTrue(
                    any("[skipped-test]" in h for h in hits),
                    msg=f"Expected [skipped-test] for variant #{idx}, got: {hits}",
                )


class TestSelectorGraph(unittest.TestCase):
    def test_boundaries_dotted_refs_1hop_helpers_and_triggers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src" / "pkg").mkdir(parents=True)
            (root / "tests" / "fixtures").mkdir(parents=True)

            (root / "src" / "pkg" / "core.py").write_text(
                "PI = 3.14\n"
                "def bar_baz(x): return x + 1\n"
                "class Runner:\n"
                "    def run(self, x): return x\n"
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
                {"src/pkg/core.py": ("class Runner:\n    def run(self, x): return x\n", "class Runner:\n    def run(self, x): return x + 1\n")},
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

            # Real consumer for stop and cover so semantic edits do not trigger 0-test full-suite fallback
            (root / "tests" / "test_real_stop_cover.py").write_text(
                "from pkg.hooks import stop, cover\n"
                "def test_stop_cover() -> None:\n"
                "    assert stop() == 1 and cover() == 2\n",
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
            self.assertEqual(plan_stop.selected, ("tests/test_real_stop_cover.py",))

            plan_cover = select_tests_for_changes(
                root,
                {"src/pkg/hooks.py": (hooks_base, hooks_base.replace("return 2", "return 22"))},
                cfg,
                index=idx,
            )
            self.assertEqual(plan_cover.selected, ("tests/test_real_stop_cover.py",))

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

    def test_transitive_source_import_graph_relative_reexports_and_cycles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src" / "pkg" / "sub").mkdir(parents=True)
            (root / "tests").mkdir(parents=True)

            # Package __init__.py re-exports from .a
            (root / "src" / "pkg" / "__init__.py").write_text(
                "from .a import compute_alpha\n",
                encoding="utf-8",
            )
            (root / "src" / "pkg" / "a.py").write_text(
                "def _inner_step(x: int) -> int:\n    return x + 1\n\n"
                "def compute_alpha(x: int) -> int:\n    return _inner_step(x)\n",
                encoding="utf-8",
            )
            # Relative sibling import: b.py imports from .a
            (root / "src" / "pkg" / "b.py").write_text(
                "from .a import compute_alpha\n"
                "def compute_beta(x: int) -> int:\n    return compute_alpha(x) * 2\n",
                encoding="utf-8",
            )
            # Multi-hop + parent relative import: sub/c.py imports from ..b and from .. import compute_alpha
            (root / "src" / "pkg" / "sub" / "__init__.py").write_text("", encoding="utf-8")
            (root / "src" / "pkg" / "sub" / "c.py").write_text(
                "from ..b import compute_beta\n"
                "def compute_gamma(x: int) -> int:\n    return compute_beta(x) + 3\n",
                encoding="utf-8",
            )
            # Cyclic pair: cyc_x <-> cyc_y
            (root / "src" / "pkg" / "cyc_x.py").write_text(
                "from pkg import cyc_y\n"
                "def run_cyc_x(n: int) -> int:\n    return n if n <= 0 else cyc_y.run_cyc_y(n - 1)\n",
                encoding="utf-8",
            )
            (root / "src" / "pkg" / "cyc_y.py").write_text(
                "from .cyc_x import run_cyc_x\n"
                "def run_cyc_y(n: int) -> int:\n    return n if n <= 0 else run_cyc_x(n - 1)\n",
                encoding="utf-8",
            )
            # Unrelated leaf module
            (root / "src" / "pkg" / "unrelated.py").write_text(
                "def isolated_fn(x: int) -> int:\n    return x * 10\n",
                encoding="utf-8",
            )

            # 1-hop test helper consuming pkg.b
            (root / "tests" / "helpers.py").write_text(
                "from pkg.b import compute_beta\n"
                "def run_beta_fixture() -> int:\n    return compute_beta(4)\n",
                encoding="utf-8",
            )

            # Tests
            (root / "tests" / "test_b.py").write_text(
                "from pkg.b import compute_beta\n"
                "def test_b() -> None:\n    assert compute_beta(3) == 8\n",
                encoding="utf-8",
            )
            (root / "tests" / "test_c.py").write_text(
                "from pkg.sub.c import compute_gamma\n"
                "def test_c() -> None:\n    assert compute_gamma(3) == 11\n",
                encoding="utf-8",
            )
            (root / "tests" / "test_pkg_reexport.py").write_text(
                "from pkg import compute_alpha\n"
                "def test_reexport() -> None:\n    assert compute_alpha(2) == 3\n",
                encoding="utf-8",
            )
            (root / "tests" / "test_helper_b.py").write_text(
                "from tests.helpers import run_beta_fixture\n"
                "def test_helper_b() -> None:\n    assert run_beta_fixture() == 10\n",
                encoding="utf-8",
            )
            (root / "tests" / "test_cyc_y.py").write_text(
                "from pkg.cyc_y import run_cyc_y\n"
                "def test_cyc() -> None:\n    assert run_cyc_y(0) == 0\n",
                encoding="utf-8",
            )
            (root / "tests" / "test_unrelated.py").write_text(
                "from pkg.unrelated import isolated_fn\n"
                "def test_unrelated() -> None:\n    assert isolated_fn(2) == 20\n",
                encoding="utf-8",
            )

            cfg = MergeGateConfig()
            idx = SelectorIndex.build(root, cfg)

            # 1. Core probe: edit internal function in src/pkg/a.py -> selects test_b, test_c, test_pkg_reexport, test_helper_b
            #    and does NOT select test_unrelated or test_cyc_y!
            old_a = (root / "src" / "pkg" / "a.py").read_text(encoding="utf-8")
            plan_a = select_tests_for_changes(
                root,
                {"src/pkg/a.py": (old_a, old_a.replace("return x + 1", "return x + 99"))},
                cfg,
                index=idx,
            )
            self.assertFalse(plan_a.full_suite_triggered)
            self.assertTrue(plan_a.has_semantic_source_changes)
            self.assertEqual(
                plan_a.selected,
                (
                    "tests/test_b.py",
                    "tests/test_c.py",
                    "tests/test_helper_b.py",
                    "tests/test_pkg_reexport.py",
                ),
            )

            # 2. Cyclic import graph terminates deterministically and selects test_cyc_y
            old_cx = (root / "src" / "pkg" / "cyc_x.py").read_text(encoding="utf-8")
            plan_cyc = select_tests_for_changes(
                root,
                {"src/pkg/cyc_x.py": (old_cx, old_cx.replace("n - 1", "n - 2"))},
                cfg,
                index=idx,
            )
            self.assertEqual(plan_cyc.selected, ("tests/test_cyc_y.py",))

            # 3. Top-level __init__.py re-export change (no def/class in __init__.py) still selects consumers
            old_init = (root / "src" / "pkg" / "__init__.py").read_text(encoding="utf-8")
            plan_init = select_tests_for_changes(
                root,
                {"src/pkg/__init__.py": (old_init, "from .b import compute_beta\n")},
                cfg,
                index=idx,
            )
            self.assertTrue(plan_init.has_semantic_source_changes)
            self.assertIn("tests/test_pkg_reexport.py", plan_init.selected)

            # 4. Comment/docstring/formatting-only edit on src/pkg/a.py remains a 0-test no-op
            plan_noop = select_tests_for_changes(
                root,
                {"src/pkg/a.py": (old_a, '"""Doc note."""\n# comment\n' + old_a)},
                cfg,
                index=idx,
            )
            self.assertEqual(plan_noop.selected, ())
            self.assertFalse(plan_noop.full_suite_triggered)
            self.assertFalse(plan_noop.has_semantic_source_changes)

    def test_zero_test_fail_closed_fallback_and_non_semantic_noop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src" / "pkg").mkdir(parents=True)
            (root / "tests").mkdir(parents=True)

            (root / "src" / "pkg" / "orphan.py").write_text(
                "def untested_logic(x: int) -> int:\n    return x + 1\n",
                encoding="utf-8",
            )
            (root / "tests" / "test_one.py").write_text(
                "def test_one() -> None:\n    assert len('abc') == 3\n",
                encoding="utf-8",
            )
            (root / "tests" / "test_two.py").write_text(
                "def test_two() -> None:\n    assert len('abcd') == 4\n",
                encoding="utf-8",
            )

            cfg = MergeGateConfig()
            idx = SelectorIndex.build(root, cfg)

            old_orphan = (root / "src" / "pkg" / "orphan.py").read_text(encoding="utf-8")
            plan_fallback = select_tests_for_changes(
                root,
                {"src/pkg/orphan.py": (old_orphan, old_orphan.replace("return x + 1", "return x + 5"))},
                cfg,
                index=idx,
            )
            self.assertTrue(plan_fallback.has_semantic_source_changes)
            self.assertTrue(plan_fallback.full_suite_triggered)
            self.assertEqual(plan_fallback.selected, ("tests/test_one.py", "tests/test_two.py"))

            # Comment/docstring-only change on orphan.py stays 0-test no-op
            plan_doc = select_tests_for_changes(
                root,
                {"src/pkg/orphan.py": (old_orphan, "# comment only\n" + old_orphan)},
                cfg,
                index=idx,
            )
            self.assertFalse(plan_doc.has_semantic_source_changes)
            self.assertFalse(plan_doc.full_suite_triggered)
            self.assertEqual(plan_doc.selected, ())

    def test_colocated_test_layouts_and_nested_conftest_subtrees(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "pkg_alpha" / "tests" / "deep").mkdir(parents=True)
            (root / "pkg_beta" / "tests").mkdir(parents=True)
            (root / "tests" / "sub").mkdir(parents=True)

            (root / "pkg_alpha" / "__init__.py").write_text("", encoding="utf-8")
            (root / "pkg_alpha" / "core.py").write_text(
                "def alpha_calc(x: int) -> int:\n    return x + 1\n",
                encoding="utf-8",
            )
            (root / "pkg_alpha" / "wrapper.py").write_text(
                "from .core import alpha_calc\n"
                "def alpha_wrap(x: int) -> int:\n    return alpha_calc(x) * 3\n",
                encoding="utf-8",
            )
            (root / "pkg_alpha" / "tests" / "__init__.py").write_text("", encoding="utf-8")
            (root / "pkg_alpha" / "tests" / "conftest.py").write_text(
                "FIXTURE_ALPHA = 1\n",
                encoding="utf-8",
            )
            (root / "pkg_alpha" / "tests" / "test_x.py").write_text(
                "from ..wrapper import alpha_wrap\n"
                "def test_alpha_wrap() -> None:\n    assert alpha_wrap(2) == 9\n",
                encoding="utf-8",
            )
            (root / "pkg_alpha" / "tests" / "deep" / "test_deep.py").write_text(
                "def test_deep() -> None:\n    assert len('xy') == 2\n",
                encoding="utf-8",
            )
            (root / "pkg_beta" / "__init__.py").write_text("", encoding="utf-8")
            (root / "pkg_beta" / "tests" / "test_beta.py").write_text(
                "def test_beta() -> None:\n    assert len('z') == 1\n",
                encoding="utf-8",
            )
            (root / "tests" / "conftest.py").write_text("ROOT_TESTS_CFG = 1\n", encoding="utf-8")
            (root / "tests" / "test_top.py").write_text(
                "def test_top() -> None:\n    assert len('t') == 1\n",
                encoding="utf-8",
            )
            (root / "tests" / "sub" / "conftest.py").write_text("SUB_CFG = 1\n", encoding="utf-8")
            (root / "tests" / "sub" / "test_sub.py").write_text(
                "def test_sub() -> None:\n    assert len('s') == 1\n",
                encoding="utf-8",
            )
            (root / "conftest.py").write_text("GLOBAL_CFG = 1\n", encoding="utf-8")

            cfg = load_config(root)
            idx = SelectorIndex.build(root, cfg)

            # 1. Colocated pkg_alpha/tests/test_x.py classified as test (not source) and selected transitively
            old_core = (root / "pkg_alpha" / "core.py").read_text(encoding="utf-8")
            plan_coloc = select_tests_for_changes(
                root,
                {"pkg_alpha/core.py": (old_core, old_core.replace("return x + 1", "return x + 2"))},
                cfg,
                index=idx,
            )
            self.assertEqual(plan_coloc.selected, ("pkg_alpha/tests/test_x.py",))

            # 2. Nested pkg_alpha/tests/conftest.py triggers ONLY pkg_alpha/tests/** subtree
            plan_alpha_cf = select_tests_for_changes(
                root,
                {"pkg_alpha/tests/conftest.py": ("FIXTURE_ALPHA = 1\n", "FIXTURE_ALPHA = 2\n")},
                cfg,
                index=idx,
            )
            self.assertFalse(plan_alpha_cf.full_suite_triggered)
            self.assertEqual(
                plan_alpha_cf.selected,
                ("pkg_alpha/tests/deep/test_deep.py", "pkg_alpha/tests/test_x.py"),
            )

            # 3. Nested tests/sub/conftest.py triggers ONLY tests/sub/**
            plan_sub_cf = select_tests_for_changes(
                root,
                {"tests/sub/conftest.py": ("SUB_CFG = 1\n", "SUB_CFG = 2\n")},
                cfg,
                index=idx,
            )
            self.assertFalse(plan_sub_cf.full_suite_triggered)
            self.assertEqual(plan_sub_cf.selected, ("tests/sub/test_sub.py",))

            # 4. tests/conftest.py triggers tests/** subtree without pulling in colocated pkg_*/tests/**
            plan_tests_cf = select_tests_for_changes(
                root,
                {"tests/conftest.py": ("ROOT_TESTS_CFG = 1\n", "ROOT_TESTS_CFG = 2\n")},
                cfg,
                index=idx,
            )
            self.assertFalse(plan_tests_cf.full_suite_triggered)
            self.assertEqual(plan_tests_cf.selected, ("tests/sub/test_sub.py", "tests/test_top.py"))

            # 5. Root conftest.py triggers full suite across all layouts
            plan_root_cf = select_tests_for_changes(
                root,
                {"conftest.py": ("GLOBAL_CFG = 1\n", "GLOBAL_CFG = 2\n")},
                cfg,
                index=idx,
            )
            self.assertTrue(plan_root_cf.full_suite_triggered)
            self.assertEqual(len(plan_root_cf.selected), 5)

    def test_cross_module_common_symbol_non_collision_and_new_module_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src" / "pkg").mkdir(parents=True)
            (root / "tests").mkdir(parents=True)
            (root / "src" / "pkg" / "__init__.py").write_text("", encoding="utf-8")

            # 12 unrelated sibling modules and 12 corresponding tests all defining REPO, HERE, main, _run, finish
            for idx_num in range(12):
                mod_src = (
                    f"from pathlib import Path\n"
                    f"REPO = Path(__file__).parent\n"
                    f"HERE = 'mod_{idx_num:02d}'\n"
                    f"def _run(val: int) -> int:\n    return val + {idx_num}\n"
                    f"def finish(val: int) -> int:\n    return _run(val) * 2\n"
                    f"def main() -> int:\n    return finish(1)\n"
                )
                (root / "src" / "pkg" / f"mod_{idx_num:02d}.py").write_text(mod_src, encoding="utf-8")
                test_src = (
                    f"from pathlib import Path\n"
                    f"from pkg.mod_{idx_num:02d} import REPO, HERE, _run, finish, main\n"
                    f"LOCAL_REPO = REPO\n"
                    f"def test_mod_{idx_num:02d}() -> None:\n"
                    f"    assert HERE and _run(1) >= 1 and finish(1) >= 0 and main() >= 0\n"
                )
                (root / "tests" / f"test_mod_{idx_num:02d}.py").write_text(test_src, encoding="utf-8")

            # Add brand-new unimported script module and brand-new imported module on disk
            new_unimported_src = (
                "from pathlib import Path\n"
                "REPO = Path(__file__).parent\n"
                "HERE = 'brand_new'\n"
                "def _run(x: int) -> int:\n    return x + 10\n"
                "def finish(x: int) -> int:\n    return _run(x)\n"
                "def main() -> int:\n    return finish(5)\n"
            )
            (root / "src" / "pkg" / "new_unimported.py").write_text(new_unimported_src, encoding="utf-8")

            new_imported_src = (
                "REPO = 'imported_new'\n"
                "HERE = 'imported_here'\n"
                "def _run(x: int) -> int:\n    return x + 1\n"
                "def finish(x: int) -> int:\n    return _run(x)\n"
                "def main() -> int:\n    return finish(2)\n"
            )
            (root / "src" / "pkg" / "new_imported.py").write_text(new_imported_src, encoding="utf-8")
            (root / "tests" / "test_new_imported.py").write_text(
                "from pkg.new_imported import main\n"
                "def test_new_imp() -> None:\n    assert main() == 3\n",
                encoding="utf-8",
            )

            cfg = MergeGateConfig()
            idx = SelectorIndex.build(root, cfg)

            # 1. Editing REPO, HERE, _run, finish, main on mod_00 selects ONLY test_mod_00.py
            old_m0 = (root / "src" / "pkg" / "mod_00.py").read_text(encoding="utf-8")
            new_m0 = (
                old_m0.replace("HERE = 'mod_00'", "HERE = 'mod_00_v2'")
                .replace("return val + 0", "return val + 100")
                .replace("return _run(val) * 2", "return _run(val) * 3")
                .replace("return finish(1)", "return finish(2)")
            )
            plan_edit = select_tests_for_changes(
                root,
                {"src/pkg/mod_00.py": (old_m0, new_m0)},
                cfg,
                index=idx,
            )
            self.assertFalse(plan_edit.full_suite_triggered)
            self.assertEqual(plan_edit.selected, ("tests/test_mod_00.py",))

            # 2. Brand-new unimported module defining REPO/HERE/main/_run/finish: 0 selections, no * fallback
            plan_new_unimp = select_tests_for_changes(
                root,
                {"src/pkg/new_unimported.py": (None, new_unimported_src)},
                cfg,
                index=idx,
            )
            self.assertFalse(plan_new_unimp.full_suite_triggered)
            self.assertTrue(plan_new_unimp.has_semantic_source_changes)
            self.assertEqual(plan_new_unimp.selected, ())

            # 3. Brand-new imported module selects ONLY its consumer, zero collision across the 12 siblings
            plan_new_imp = select_tests_for_changes(
                root,
                {"src/pkg/new_imported.py": (None, new_imported_src)},
                cfg,
                index=idx,
            )
            self.assertFalse(plan_new_imp.full_suite_triggered)
            self.assertEqual(plan_new_imp.selected, ("tests/test_new_imported.py",))

    def test_pkg_reexports_conftest_scopes_patches_and_duck_typed_compute_recall(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src" / "pkg").mkdir(parents=True)
            (root / "tests" / "sub").mkdir(parents=True)

            # PEP-562 lazy __init__.py re-exports + eager sub-package re-export
            (root / "src" / "pkg" / "__init__.py").write_text(
                "from typing import TYPE_CHECKING\n"
                "if TYPE_CHECKING:\n"
                "    from .alpha import alpha_entry as alpha_entry\n"
                "    from .beta import beta_entry as beta_entry\n"
                "_EXPORTS = {\n"
                "    'alpha_entry': 'alpha',\n"
                "    'beta_entry': 'beta',\n"
                "}\n",
                encoding="utf-8",
            )
            alpha_base = (
                "REPO = 'alpha_repo'\n"
                "def alpha_entry(x: int) -> int:\n    return x + 1\n"
            )
            beta_base = (
                "REPO = 'beta_repo'\n"
                "def beta_entry(x: int) -> int:\n    return x + 2\n"
            )
            svc_base = (
                "SVC_FLAG = False\n"
                "def fixture_backend() -> int:\n    return 11\n"
                "def autouse_backend() -> int:\n    return 22\n"
                "class Service:\n"
                "    def run_job(self) -> int:\n        return 33\n"
            )
            engine_base = (
                "class Engine:\n"
                "    def compute(self, x: int) -> int:\n        return x * 2\n"
            )
            (root / "src" / "pkg" / "alpha.py").write_text(alpha_base, encoding="utf-8")
            (root / "src" / "pkg" / "beta.py").write_text(beta_base, encoding="utf-8")
            (root / "src" / "pkg" / "svc.py").write_text(svc_base, encoding="utf-8")
            (root / "src" / "pkg" / "engine.py").write_text(engine_base, encoding="utf-8")

            # Conftest under tests/ with top-level import feeding a custom-named non-autouse fixture
            (root / "tests" / "conftest.py").write_text(
                "import pytest\n"
                "from pkg.svc import fixture_backend\n"
                "def _wrap_backend() -> int:\n    return fixture_backend()\n"
                "@pytest.fixture(name='custom_svc')\n"
                "def _svc_fix() -> int:\n    return _wrap_backend()\n",
                encoding="utf-8",
            )
            # Autouse conftest strictly scoped to tests/sub/
            (root / "tests" / "sub" / "conftest.py").write_text(
                "import pytest\n"
                "from pkg.svc import autouse_backend\n"
                "@pytest.fixture(autouse=True)\n"
                "def auto_svc_setup() -> int:\n    return autouse_backend()\n",
                encoding="utf-8",
            )
            # 1-hop helper calling duck-typed .compute() without importing pkg.engine
            (root / "tests" / "helpers.py").write_text(
                "def drive_worker(worker) -> int:\n    return worker.compute(4)\n",
                encoding="utf-8",
            )

            # Tests
            (root / "tests" / "test_alpha_reexport.py").write_text(
                "from pkg import alpha_entry\n"
                "REPO = 'local_a'\n"
                "def test_a() -> None:\n    assert alpha_entry(1) == 2 and REPO\n",
                encoding="utf-8",
            )
            (root / "tests" / "test_beta_reexport.py").write_text(
                "from pkg import beta_entry\n"
                "REPO = 'local_b'\n"
                "def test_b() -> None:\n    assert beta_entry(1) == 3 and REPO\n",
                encoding="utf-8",
            )
            (root / "tests" / "test_custom_fix_user.py").write_text(
                "def test_uses_custom(custom_svc: int) -> None:\n    assert custom_svc == 11\n",
                encoding="utf-8",
            )
            (root / "tests" / "test_patch_and_mp.py").write_text(
                "from unittest import mock\n"
                "def test_patches(monkeypatch) -> None:\n"
                "    monkeypatch.setattr('pkg.svc.SVC_FLAG', True)\n"
                "    with mock.patch('pkg.svc.Service.run_job', return_value=99):\n"
                "        assert True\n",
                encoding="utf-8",
            )
            (root / "tests" / "sub" / "test_sub_auto.py").write_text(
                "def test_sub_item() -> None:\n    assert True\n",
                encoding="utf-8",
            )
            (root / "tests" / "test_duck_direct.py").write_text(
                "def test_duck_direct(worker) -> None:\n    assert worker.compute(3) == 6\n",
                encoding="utf-8",
            )
            (root / "tests" / "test_duck_helper.py").write_text(
                "from tests.helpers import drive_worker\n"
                "def test_duck_helper(worker) -> None:\n    assert drive_worker(worker) == 8\n",
                encoding="utf-8",
            )
            (root / "tests" / "test_bare_compute_unrelated.py").write_text(
                "def compute(z: int) -> int:\n    return z\n"
                "def test_local_compute() -> None:\n    assert compute(1) == 1\n",
                encoding="utf-8",
            )

            cfg = MergeGateConfig()
            idx = SelectorIndex.build(root, cfg)

            # 1. PEP-562 lazy re-export routes alpha edit ONLY to test_alpha_reexport (not beta!)
            plan_alpha = select_tests_for_changes(
                root,
                {"src/pkg/alpha.py": (alpha_base, alpha_base.replace("return x + 1", "return x + 9"))},
                cfg,
                index=idx,
            )
            self.assertEqual(plan_alpha.selected, ("tests/test_alpha_reexport.py",))

            # 2. Editing REPO in pkg.alpha does NOT leak into test_beta_reexport
            plan_alpha_repo = select_tests_for_changes(
                root,
                {"src/pkg/alpha.py": (alpha_base, alpha_base.replace("'alpha_repo'", "'alpha_v2'"))},
                cfg,
                index=idx,
            )
            self.assertEqual(plan_alpha_repo.selected, ("tests/test_alpha_reexport.py",))

            # 3. Custom-named conftest fixture via private helper selects ONLY test_custom_fix_user
            plan_fix = select_tests_for_changes(
                root,
                {"src/pkg/svc.py": (svc_base, svc_base.replace("return 11", "return 111"))},
                cfg,
                index=idx,
            )
            self.assertEqual(plan_fix.selected, ("tests/test_custom_fix_user.py",))

            # 4. Autouse fixture under tests/sub/conftest.py selects ONLY tests/sub/**
            plan_auto = select_tests_for_changes(
                root,
                {"src/pkg/svc.py": (svc_base, svc_base.replace("return 22", "return 222"))},
                cfg,
                index=idx,
            )
            self.assertEqual(plan_auto.selected, ("tests/sub/test_sub_auto.py",))

            # 5. mock.patch and monkeypatch.setattr string targets select test_patch_and_mp
            plan_mp = select_tests_for_changes(
                root,
                {"src/pkg/svc.py": (svc_base, svc_base.replace("SVC_FLAG = False", "SVC_FLAG = True"))},
                cfg,
                index=idx,
            )
            self.assertEqual(plan_mp.selected, ("tests/test_patch_and_mp.py",))

            plan_patch = select_tests_for_changes(
                root,
                {"src/pkg/svc.py": (svc_base, svc_base.replace("return 33", "return 333"))},
                cfg,
                index=idx,
            )
            self.assertEqual(plan_patch.selected, ("tests/test_patch_and_mp.py",))

            # 6. Duck-typed .compute() recall covers direct AND 1-hop helper while excluding bare local compute()
            plan_compute = select_tests_for_changes(
                root,
                {"src/pkg/engine.py": (engine_base, engine_base.replace("return x * 2", "return x * 5"))},
                cfg,
                index=idx,
            )
            self.assertEqual(
                plan_compute.selected,
                ("tests/test_duck_direct.py", "tests/test_duck_helper.py"),
            )

    def test_short_toplevel_function_and_class_direct_import_recall_and_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runner_base = "def run() -> int:\n    return 0\n"
            app_base = "class App:\n    CODE = 1\n    def __init__(self) -> None:\n        self.code = 1\n"
            orphan_base = "def run() -> int:\n    return 99\n"
            star_cli_base = "def cli() -> int:\n    return 5\n"
            files: dict[str, str] = {
                "src/pkg/__init__.py": "_EXPORTS = {'run': 'runner', 'App': 'app'}\n",
                "src/pkg/runner.py": runner_base,
                "src/pkg/app.py": app_base,
                "src/pkg/orphan.py": orphan_base,
                "src/other/__init__.py": "",
                "src/other/runner.py": "def run() -> int:\n    return 7\n",
                "src/other/app.py": "class App:\n    CODE = 7\n",
                "src/pkg_star/__init__.py": "from .cli import *\n",
                "src/pkg_star/cli.py": star_cli_base,
                "tests/helpers.py": (
                    "from pkg.runner import run\nfrom pkg.app import App\n"
                    "def call_runner_helper() -> int:\n    return run()\n"
                    "def make_app_helper() -> App:\n    return App()\n"
                ),
                "tests/conftest.py": (
                    "import pytest\nfrom pkg.runner import run\n"
                    "@pytest.fixture\ndef runner_val() -> int:\n    return run()\n"
                ),
                "tests/test_runner.py": "from pkg.runner import run\ndef test_direct_run() -> None:\n    assert run() == 0\n",
                "tests/test_runner_qual.py": "import pkg.runner\ndef test_qual_run() -> None:\n    assert pkg.runner.run() == 0\n",
                "tests/test_runner_alias.py": "import pkg.runner as r\ndef test_alias_run() -> None:\n    assert r.run() == 0\n",
                "tests/test_runner_patch.py": "from unittest import mock\ndef test_patch_run() -> None:\n    with mock.patch('pkg.runner.run', return_value=1):\n        assert True\n",
                "tests/test_runner_reexport.py": "from pkg import run\ndef test_reexport_run() -> None:\n    assert run() == 0\n",
                "tests/test_runner_helper.py": "from tests.helpers import call_runner_helper\ndef test_h_run() -> None:\n    assert call_runner_helper() == 0\n",
                "tests/test_runner_fixture.py": "def test_cf_run(runner_val: int) -> None:\n    assert runner_val == 0\n",
                "tests/test_app.py": "from pkg.app import App\ndef test_direct_app() -> None:\n    assert App().code == 1\n",
                "tests/test_app_reexport.py": "from pkg import App\ndef test_reexport_app() -> None:\n    assert App().code == 1\n",
                "tests/test_other_runner.py": "from other.runner import run\ndef test_other_run() -> None:\n    assert run() == 7\n",
                "tests/test_other_app.py": "from other.app import App\ndef test_other_app() -> None:\n    assert App.CODE == 7\n",
                "tests/test_star_cli.py": "from pkg_star import cli\ndef test_star_cli() -> None:\n    assert cli() == 5\n",
            }
            for i in range(10):
                files[f"tests/test_subproc_{i:02d}.py"] = (
                    f"import subprocess\ndef test_sp_{i:02d}() -> None:\n    subprocess.run(['echo', 'ok'], check=False)\n"
                )
            for i in range(2):
                files[f"tests/test_unrelated_obj_{i:02d}.py"] = f"def test_obj_{i:02d}(obj) -> None:\n    assert obj.run(1) == 1\n"
            for rel, content in files.items():
                p = root / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(content, encoding="utf-8")

            self.assertEqual(
                changed_symbols(runner_base, runner_base.replace("return 0", "return 1"), file_path="src/pkg/runner.py"),
                {"run", "runner.run"},
            )
            self.assertEqual(
                changed_symbols(app_base, app_base.replace("CODE = 1", "CODE = 2"), file_path="src/pkg/app.py"),
                {"App", "app.App"},
            )
            cfg = MergeGateConfig()
            idx = SelectorIndex.build(root, cfg)

            plan_run = select_tests_for_changes(
                root, {"src/pkg/runner.py": (runner_base, runner_base.replace("return 0", "return 1"))}, cfg, index=idx
            )
            self.assertFalse(plan_run.full_suite_triggered)
            self.assertEqual(
                plan_run.selected,
                (
                    "tests/test_runner.py",
                    "tests/test_runner_alias.py",
                    "tests/test_runner_fixture.py",
                    "tests/test_runner_helper.py",
                    "tests/test_runner_patch.py",
                    "tests/test_runner_qual.py",
                    "tests/test_runner_reexport.py",
                ),
            )
            plan_app = select_tests_for_changes(
                root, {"src/pkg/app.py": (app_base, app_base.replace("CODE = 1", "CODE = 2"))}, cfg, index=idx
            )
            self.assertFalse(plan_app.full_suite_triggered)
            self.assertEqual(
                plan_app.selected,
                ("tests/test_app.py", "tests/test_app_reexport.py", "tests/test_runner_helper.py"),
            )
            plan_star = select_tests_for_changes(
                root, {"src/pkg_star/cli.py": (star_cli_base, star_cli_base.replace("return 5", "return 6"))}, cfg, index=idx
            )
            self.assertFalse(plan_star.full_suite_triggered)
            self.assertEqual(plan_star.selected, ("tests/test_star_cli.py",))
            plan_orphan = select_tests_for_changes(
                root, {"src/pkg/orphan.py": (orphan_base, orphan_base.replace("return 99", "return 100"))}, cfg, index=idx
            )
            self.assertTrue(plan_orphan.full_suite_triggered)
            self.assertEqual(len(plan_orphan.selected), 24)

    def test_pkg_reexports_skips_type_checking_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            type_only_base = "def type_sym(x: int) -> int:\n    return x + 1\n"
            runtime_else_base = "def runtime_sym(x: int) -> int:\n    return x + 4\n"
            files = {
                "src/pkg/__init__.py": (
                    "import typing\nfrom typing import TYPE_CHECKING\n"
                    "if TYPE_CHECKING:\n    from .type_only import type_sym\n    from .star_only import *\n"
                    "if typing.TYPE_CHECKING:\n    from .typing_only import typing_sym\n"
                    "else:\n    from .runtime_else import runtime_sym\n"
                ),
                "src/pkg/type_only.py": type_only_base,
                "src/pkg/star_only.py": "def star_sym(x: int) -> int:\n    return x + 2\n",
                "src/pkg/typing_only.py": "def typing_sym(x: int) -> int:\n    return x + 3\n",
                "src/pkg/runtime_else.py": runtime_else_base,
                "tests/test_runtime_reexport.py": "from pkg import runtime_sym\ndef test_rt() -> None:\n    assert runtime_sym(1) == 5\n",
                "tests/test_type_direct.py": "from pkg.type_only import type_sym\ndef test_td() -> None:\n    assert type_sym(1) == 2\n",
            }
            for rel, content in files.items():
                p = root / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(content, encoding="utf-8")

            cfg = MergeGateConfig()
            idx = SelectorIndex.build(root, cfg)
            self.assertNotIn("pkg.type_sym", idx.pkg_reexports)
            self.assertNotIn("pkg.*", idx.pkg_reexports)
            self.assertNotIn("pkg.typing_sym", idx.pkg_reexports)
            self.assertEqual(idx.pkg_reexports.get("pkg.runtime_sym"), frozenset({"pkg.runtime_else"}))

            plan_type = select_tests_for_changes(
                root, {"src/pkg/type_only.py": (type_only_base, type_only_base.replace("x + 1", "x + 10"))}, cfg, index=idx
            )
            self.assertEqual(plan_type.selected, ("tests/test_type_direct.py",))
            plan_rt = select_tests_for_changes(
                root, {"src/pkg/runtime_else.py": (runtime_else_base, runtime_else_base.replace("x + 4", "x + 40"))}, cfg, index=idx
            )
            self.assertEqual(plan_rt.selected, ("tests/test_runtime_reexport.py",))


if __name__ == "__main__":
    unittest.main()
