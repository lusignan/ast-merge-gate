"""Self-clean repository hygiene, IP firewall, SVG integrity, and Python 3.9 syntax checks."""
from __future__ import annotations

import ast
import json
import os
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

import ast_merge_gate
from ast_merge_gate.config import parse_pyproject_toml_fallback

REPO_ROOT = Path(__file__).resolve().parents[1]

# All forbidden tokens, path prefixes, SVG tags, and typography markers are encoded as UTF-8 hex
# so this test scans 100% of repository files including itself with zero self-exemptions.
_FORBIDDEN_DOMAIN_HEX: tuple[str, ...] = (
    "61706578",
    "702d61706578",
    "705f61706578",
    "6d6c62",
    "6d696c62",
    "7374617463617374",
    "70697463686572",
    "686974746572",
    "686f6d6572",
    "62756c6c70656e",
    "72656c6965766572",
    "70726f7370656374",
    "736b656e6573",
    "736f746f",
    "6c6f7476",
    "723738",
    "73373132",
    "73373133",
    "617474656d707433",
    "626174636831",
    "6e657874736561736f6e",
)
_FORBIDDEN_PATHS_HEX: tuple[str, ...] = (
    "2f55736572732f",
    "2f686f6d652f",
)
_FORBIDDEN_EMDASH_HEX = "e28094"
_FORBIDDEN_SVG_TAGS_HEX: tuple[str, ...] = (
    "3c74657874",
    "3c747370616e",
)

_EXPECTED_FILES: frozenset[str] = frozenset({
    ".github/workflows/ci.yml",
    ".gitignore",
    "LICENSE",
    "README.md",
    "plugin.json",
    "hooks.json",
    "pyproject.toml",
    "assets/favicon.svg",
    "assets/logo.svg",
    "assets/opengraph.svg",
    "benchmarks/bench_merge_gate.py",
    "benchmarks/bench_selection_recall.py",
    "docs/ARCHITECTURE.md",
    "examples/merge-gate.example.json",
    "hooks/merge_gate_hook.py",
    "rules/AGENTS.md",
    "skills/safe-worktree-merge/SKILL.md",
    "src/ast_merge_gate/__init__.py",
    "src/ast_merge_gate/__main__.py",
    "src/ast_merge_gate/adapters.py",
    "src/ast_merge_gate/ast_diff.py",
    "src/ast_merge_gate/cli.py",
    "src/ast_merge_gate/config.py",
    "src/ast_merge_gate/py.typed",
    "src/ast_merge_gate/runner.py",
    "src/ast_merge_gate/selector.py",
    "src/ast_merge_gate/worktree.py",
    "tests/__init__.py",
    "tests/test_ast_diff_and_selector.py",
    "tests/test_cli_and_hook_guard.py",
    "tests/test_ephemeral_worktree_merge.py",
    "tests/test_repo_hygiene.py",
    "tests/test_selection_recall_benchmark.py",
})

_SKIP_DIRS: frozenset[str] = frozenset({
    ".git",
    ".agents",
    ".claude",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "build",
    "dist",
    "htmlcov",
})


def _hex_decode(raw_hex: str) -> str:
    return bytes.fromhex(raw_hex).decode("utf-8")


def _iter_repo_files() -> list[str]:
    found: list[str] = []
    root_str = str(REPO_ROOT)
    for dirpath, dirnames, filenames in os.walk(root_str):
        rel_dir = os.path.relpath(dirpath, root_str).replace("\\", "/")
        dirnames[:] = [
            d
            for d in dirnames
            if d not in _SKIP_DIRS
            and not d.endswith(".egg-info")
        ]
        prefix = "" if rel_dir == "." else rel_dir + "/"
        for fname in filenames:
            if fname in (".DS_Store", ".git") or fname.endswith((".pyc", ".pyo", ".swp", ".tmp")):
                continue
            found.append(prefix + fname)
    found.sort()
    return found


class TestRepoHygiene(unittest.TestCase):
    def test_exact_expected_file_tree(self) -> None:
        actual = set(_iter_repo_files())
        missing = sorted(_EXPECTED_FILES - actual)
        extra = sorted(actual - _EXPECTED_FILES)
        self.assertEqual(missing, [], f"Missing expected files: {missing}")
        self.assertEqual(extra, [], f"Unexpected extra files: {extra}")
        self.assertEqual(len(actual), 33)

    def test_zero_forbidden_domain_tokens_paths_and_emdashes(self) -> None:
        domain_tokens = tuple(_hex_decode(h) for h in _FORBIDDEN_DOMAIN_HEX)
        path_tokens = tuple(_hex_decode(h) for h in _FORBIDDEN_PATHS_HEX)
        emdash = _hex_decode(_FORBIDDEN_EMDASH_HEX)

        violations: list[str] = []
        for rel in _iter_repo_files():
            text = (REPO_ROOT / rel).read_text(encoding="utf-8")
            low = text.lower()
            for tok in domain_tokens:
                if tok in low:
                    violations.append(f"{rel}: forbidden domain substring detected")
            for p_tok in path_tokens:
                if p_tok in text:
                    violations.append(f"{rel}: machine home path detected")
            if emdash in text:
                violations.append(f"{rel}: U+2014 em-dash detected")

        self.assertEqual(violations, [], "\n".join(violations))

    def test_svg_assets_valid_pure_paths_and_exact_dimensions(self) -> None:
        forbidden_tags = tuple(_hex_decode(h) for h in _FORBIDDEN_SVG_TAGS_HEX)
        expected_dims = {
            "assets/favicon.svg": ("32", "32", "0 0 32 32"),
            "assets/logo.svg": ("512", "512", "0 0 512 512"),
            "assets/opengraph.svg": ("1280", "640", "0 0 1280 640"),
        }
        for rel, (width, height, viewbox) in expected_dims.items():
            raw = (REPO_ROOT / rel).read_text(encoding="utf-8")
            low = raw.lower()
            for tag in forbidden_tags:
                self.assertNotIn(tag, low, f"{rel} contains forbidden SVG typography tag")
            self.assertNotIn("gradient", low, f"{rel} contains forbidden gradient")
            self.assertNotIn("opacity", low, f"{rel} contains forbidden opacity attribute")
            for color in ("#F6F7F2", "#1E292D", "#9FBBCD"):
                self.assertIn(color, raw, f"{rel} missing Bauhaus palette color {color}")
            root = ET.fromstring(raw)
            self.assertEqual(root.attrib.get("width"), width)
            self.assertEqual(root.attrib.get("height"), height)
            self.assertEqual(root.attrib.get("viewBox"), viewbox)
            self.assertEqual(root.attrib.get("role"), "img")
            self.assertEqual(root.attrib.get("aria-label"), "ast-merge-gate")

    def test_json_manifests_valid(self) -> None:
        for rel in ("plugin.json", "hooks.json", "examples/merge-gate.example.json"):
            data = json.loads((REPO_ROOT / rel).read_text(encoding="utf-8"))
            self.assertIsInstance(data, dict)

    def test_version_parity_and_public_exports(self) -> None:
        pyproject_data = parse_pyproject_toml_fallback(
            (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
        )
        project_tbl = pyproject_data.get("project")
        self.assertIsInstance(project_tbl, dict)
        assert isinstance(project_tbl, dict)
        pyproject_version = project_tbl.get("version")
        plugin_version = json.loads(
            (REPO_ROOT / "plugin.json").read_text(encoding="utf-8")
        ).get("version")
        arch_text = (REPO_ROOT / "docs" / "ARCHITECTURE.md").read_text(encoding="utf-8")

        self.assertEqual(ast_merge_gate.__version__, "0.2.1")
        self.assertEqual(pyproject_version, ast_merge_gate.__version__)
        self.assertEqual(plugin_version, ast_merge_gate.__version__)
        self.assertIn(f"v{ast_merge_gate.__version__}", arch_text)

        for sym in ("ScopedSymbolDiff", "changed_symbols_detailed", "reap_stale_worktrees"):
            self.assertIn(sym, ast_merge_gate.__all__)
            self.assertTrue(hasattr(ast_merge_gate, sym), f"Missing lazy export {sym}")

    def test_python_files_py39_compat_and_future_annotations(self) -> None:
        match_cls = getattr(ast, "Match", None)
        for rel in _iter_repo_files():
            if not rel.endswith(".py"):
                continue
            src = (REPO_ROOT / rel).read_text(encoding="utf-8")
            tree = ast.parse(src, filename=rel)
            has_future = any(
                isinstance(stmt, ast.ImportFrom)
                and stmt.module == "__future__"
                and any(alias.name == "annotations" for alias in stmt.names)
                for stmt in tree.body[:3]
            )
            self.assertTrue(has_future, f"{rel} missing `from __future__ import annotations`")
            if match_cls is not None:
                for node in ast.walk(tree):
                    self.assertFalse(isinstance(node, match_cls), f"{rel} uses Python 3.10+ match/case")


if __name__ == "__main__":
    unittest.main()
