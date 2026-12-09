"""Tests for CLI modes, atomic receipts, and Antigravity / Claude Code / Gemini CLI hook guards."""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from ast_merge_gate.adapters import (
    _verify_merge_receipt,
    detect_harness,
    evaluate_hook_payload,
    split_compound_shell_commands,
)
from ast_merge_gate.cli import main as cli_main
from ast_merge_gate.config import MergeGateConfig, load_config
from ast_merge_gate.runner import write_merge_receipt
from ast_merge_gate.worktree import resolve_commit_sha, run_git

REPO_ROOT = Path(__file__).resolve().parents[1]
HOOK_SCRIPT = REPO_ROOT / "hooks" / "merge_gate_hook.py"


def _setup_repo(repo: Path, *, enforce_hook: bool = True) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    run_git(repo, "init", "-b", "main", check=True)
    run_git(repo, "config", "user.name", "tester", check=True)
    run_git(repo, "config", "user.email", "tester@example.com", check=True)

    (repo / ".gitignore").write_text(".agents/state/\n__pycache__/\n", encoding="utf-8")
    (repo / "src" / "app").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / ".agents").mkdir(parents=True)

    (repo / "src" / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "app" / "mathmod.py").write_text(
        "def double_val(n: int) -> int:\n    return n * 2\n",
        encoding="utf-8",
    )
    (repo / "tests" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "tests" / "test_mathmod.py").write_text(
        "import unittest\n"
        "from app.mathmod import double_val\n\n"
        "class TestMathMod(unittest.TestCase):\n"
        "    def test_double(self) -> None:\n"
        "        self.assertEqual(double_val(4), 8)\n",
        encoding="utf-8",
    )
    (repo / ".agents" / "merge-gate.json").write_text(
        json.dumps({"min_free_ram_gb": 0.01, "enforce_hook_before_merge": enforce_hook}),
        encoding="utf-8",
    )
    run_git(repo, "add", ".gitignore", "src", "tests", ".agents/merge-gate.json", check=True)
    run_git(repo, "commit", "-m", "init", check=True)

    # Create feature branch with a passing semantic edit
    run_git(repo, "checkout", "-b", "feature/clean", check=True)
    (repo / "src" / "app" / "mathmod.py").write_text(
        "def double_val(n: int) -> int:\n    return n + n\n",
        encoding="utf-8",
    )
    run_git(repo, "add", "src/app/mathmod.py", check=True)
    run_git(repo, "commit", "-m", "refactor double_val", check=True)
    run_git(repo, "checkout", "main", check=True)


class TestCliAndHookGuard(unittest.TestCase):
    def test_compound_shell_splitter_preserves_quotes(self) -> None:
        parts = split_compound_shell_commands('cd /tmp/r && git commit -m "a && b; c" || git merge feat; echo ok')
        self.assertEqual(
            parts,
            ["cd /tmp/r", 'git commit -m "a && b; c"', "git merge feat", "echo ok"],
        )

    def test_cli_list_run_since_inplace_and_invalid_args(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _setup_repo(repo, enforce_hook=True)

            # Invalid: neither branch nor --since
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc_bad = cli_main(["--cwd", str(repo)])
            self.assertEqual(rc_bad, 2)

            # --list --json does NOT write a receipt
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc_list = cli_main(["feature/clean", "--list", "--json", "--cwd", str(repo)])
            self.assertEqual(rc_list, 0)
            data = json.loads(buf.getvalue())
            self.assertEqual(data["status"], "LIST")
            self.assertEqual(data["plan"]["selected"], ["tests/test_mathmod.py"])
            self.assertFalse((repo / ".agents" / "state" / "merge_gate_receipt.json").exists())

            # Real run writes atomic PASS receipt
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc_run = cli_main(["feature/clean", "--json", "--cwd", str(repo)])
            self.assertEqual(rc_run, 0)
            run_data = json.loads(buf.getvalue())
            self.assertEqual(run_data["status"], "PASS")
            receipt_path = repo / ".agents" / "state" / "merge_gate_receipt.json"
            self.assertTrue(receipt_path.is_file())
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            self.assertEqual(receipt["status"], "PASS")
            self.assertEqual(receipt["selected_tests"], ["tests/test_mathmod.py"])
            self.assertEqual(len(receipt["head_sha"]), 40)
            self.assertEqual(len(receipt["branch_sha"]), 40)
            self.assertEqual(len(receipt["diff_sha256"]), 64)

            # --in-place refuses when working tree has no staged merge
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc_ip_refused = cli_main(["feature/clean", "--in-place", "--cwd", str(repo)])
            self.assertEqual(rc_ip_refused, 2)

            # --since HEAD includes untracked .py test files
            (repo / "tests" / "test_untracked.py").write_text(
                "import unittest\n"
                "from app.mathmod import double_val\n"
                "class TestU(unittest.TestCase):\n"
                "    def test_u(self) -> None:\n"
                "        self.assertEqual(double_val(2), 4)\n",
                encoding="utf-8",
            )
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc_since = cli_main(["--since", "HEAD", "--json", "--cwd", str(repo)])
            self.assertEqual(rc_since, 0)
            since_data = json.loads(buf.getvalue())
            self.assertIn("tests/test_untracked.py", since_data["plan"]["selected"])

    def test_antigravity_and_claude_code_hook_receipt_enforcement(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _setup_repo(repo, enforce_hook=True)

            # 1. Antigravity denied before running gate (compound cd && git merge)
            agy_payload = {
                "hookEventName": "PreToolUse",
                "cwd": tmp,
                "toolCall": {
                    "name": "run_command",
                    "args": {"CommandLine": f'cd "{repo}" && git merge --no-ff feature/clean'},
                },
            }
            resp_deny = evaluate_hook_payload(agy_payload)
            self.assertEqual(resp_deny.get("decision"), "deny")
            self.assertIn("ast-merge-gate", resp_deny.get("reason", ""))

            # 2. Claude Code denied with exact hookSpecificOutput schema (git -C)
            cc_payload = {
                "hook_event_name": "PreToolUse",
                "cwd": tmp,
                "tool_name": "Bash",
                "tool_input": {"command": f'git -C "{repo}" merge feature/clean'},
            }
            cc_deny = evaluate_hook_payload(cc_payload)
            hso = cc_deny.get("hookSpecificOutput", {})
            self.assertEqual(hso.get("hookEventName"), "PreToolUse")
            self.assertEqual(hso.get("permissionDecision"), "deny")
            self.assertIn("ast-merge-gate", hso.get("permissionDecisionReason", ""))

            # 3. Safe merge flags always allowed even without receipt
            for safe_cmd in (
                f'git -C "{repo}" merge --no-commit feature/clean',
                f'git -C "{repo}" merge --abort',
                f'git -C "{repo}" merge --quit',
                f'git -C "{repo}" merge --help',
            ):
                resp_safe = evaluate_hook_payload({
                    "hookEventName": "PreToolUse",
                    "toolCall": {"name": "run_command", "args": {"CommandLine": safe_cmd}},
                })
                self.assertEqual(resp_safe, {"decision": "allow"})

            # 4. Run ast-merge-gate -> generates matching PASS receipt -> both harnesses ALLOW
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(["feature/clean", "--cwd", str(repo)])
            self.assertEqual(rc, 0)

            self.assertEqual(evaluate_hook_payload(agy_payload), {"decision": "allow"})
            self.assertEqual(evaluate_hook_payload(cc_payload), {})

            # 5. Invoke hooks/merge_gate_hook.py directly as a subprocess
            proc_allow = subprocess.run(
                [sys.executable, str(HOOK_SCRIPT)],
                input=json.dumps(agy_payload),
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(json.loads(proc_allow.stdout), {"decision": "allow"})

            # 6. New commit on feature/clean invalidates receipt -> hook denies again
            run_git(repo, "checkout", "feature/clean", check=True)
            (repo / "src" / "app" / "mathmod.py").write_text(
                "def double_val(n: int) -> int:\n    return 2 * n\n",
                encoding="utf-8",
            )
            run_git(repo, "add", "src/app/mathmod.py", check=True)
            run_git(repo, "commit", "-m", "new branch commit", check=True)
            run_git(repo, "checkout", "main", check=True)

            proc_stale = subprocess.run(
                [sys.executable, str(HOOK_SCRIPT)],
                input=json.dumps(cc_payload),
                capture_output=True,
                text=True,
                check=True,
            )
            stale_out = json.loads(proc_stale.stdout)
            self.assertEqual(stale_out["hookSpecificOutput"]["permissionDecision"], "deny")

            # 7. When enforce_hook_before_merge is False -> allowed even with stale receipt
            (repo / ".agents" / "merge-gate.json").write_text(
                json.dumps({"min_free_ram_gb": 0.01, "enforce_hook_before_merge": False}),
                encoding="utf-8",
            )
            self.assertEqual(evaluate_hook_payload(agy_payload), {"decision": "allow"})

    def test_hook_guard_flag_parsing_bypass_and_optional_arg_regressions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _setup_repo(repo, enforce_hook=True)

            # Create a second unverified branch
            run_git(repo, "checkout", "-b", "feature/unverified", check=True)
            (repo / "src" / "app" / "mathmod.py").write_text(
                "def double_val(n: int) -> int:\n    return n * 3\n",
                encoding="utf-8",
            )
            run_git(repo, "add", "src/app/mathmod.py", check=True)
            run_git(repo, "commit", "-m", "unverified edit", check=True)
            run_git(repo, "checkout", "main", check=True)

            def _check_agy(cmd: str) -> dict[str, object]:
                return evaluate_hook_payload({
                    "hookEventName": "PreToolUse",
                    "cwd": str(repo),
                    "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}},
                })

            # Before running gate: -S / --gpg-sign / --log MUST NOT eat <branch>
            for cmd in (
                "git merge -S feature/clean",
                "git merge --gpg-sign feature/clean",
                "git merge --log feature/clean",
                'git merge -m "--no-commit" feature/unverified',
                "git merge -m -h feature/unverified",
                "git merge --no-commit --commit feature/unverified",
                "git merge -- --no-commit",
            ):
                resp = _check_agy(cmd)
                self.assertEqual(resp.get("decision"), "deny", msg=f"Expected deny for: {cmd}")

            # Generate a PASS receipt strictly for feature/clean (NOT feature/unverified)
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(["feature/clean", "--cwd", str(repo)])
            self.assertEqual(rc, 0)

            # With valid receipt for feature/clean: -S / --gpg-sign / --log MUST allow
            for cmd in (
                "git merge -S feature/clean",
                "git merge --gpg-sign feature/clean",
                "git merge --log feature/clean",
            ):
                self.assertEqual(_check_agy(cmd), {"decision": "allow"}, msg=f"Expected allow for: {cmd}")

            # Optional-arg flags followed by <unverified> <verified> MUST still deny <unverified>
            for cmd in (
                "git merge --log feature/unverified feature/clean",
                "git merge -S feature/unverified feature/clean",
                "git merge --gpg-sign feature/unverified feature/clean",
                'git merge -m "--no-commit" feature/unverified',
                "git merge -m -h feature/unverified",
                "git merge --no-commit --commit feature/unverified",
            ):
                resp = _check_agy(cmd)
                self.assertEqual(resp.get("decision"), "deny", msg=f"Expected deny for: {cmd}")

    def test_cli_discount_base_failures_flag_and_config_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _setup_repo(repo, enforce_hook=False)

            # Commit a pre-existing failing test on main
            test_path = repo / "tests" / "test_mathmod.py"
            test_path.write_text(
                test_path.read_text(encoding="utf-8")
                + "\n"
                + "    def test_preexisting_failure(self) -> None:\n"
                + "        self.assertEqual(1, 99)\n",
                encoding="utf-8",
            )
            run_git(repo, "add", "tests/test_mathmod.py", check=True)
            run_git(repo, "commit", "-m", "add preexisting failing test", check=True)

            # Without flag or config -> FAIL
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc_fail = cli_main(["feature/clean", "--json", "--cwd", str(repo)])
            self.assertEqual(rc_fail, 1)
            fail_data = json.loads(buf.getvalue())
            self.assertEqual(fail_data["status"], "FAIL")
            self.assertEqual(fail_data["discounted_failures"], [])

            # With --discount-base-failures --json -> PASS with discounted_failures populated
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc_flag = cli_main(
                    ["feature/clean", "--discount-base-failures", "--json", "--cwd", str(repo)]
                )
            self.assertEqual(rc_flag, 0)
            flag_data = json.loads(buf.getvalue())
            self.assertEqual(flag_data["status"], "PASS")
            self.assertEqual(flag_data["failures"], [])
            self.assertEqual(len(flag_data["discounted_failures"]), 1)
            self.assertIn("DISCOUNTED BASE FAILURE:", flag_data["discounted_failures"][0])
            self.assertIn("test_preexisting_failure", flag_data["discounted_failures"][0])

            # With config-file "discount_base_failures": true and CLI flag omitted -> PASS + human output
            (repo / ".agents" / "merge-gate.json").write_text(
                json.dumps({"min_free_ram_gb": 0.01, "discount_base_failures": True}),
                encoding="utf-8",
            )
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc_cfg = cli_main(["feature/clean", "--cwd", str(repo)])
            self.assertEqual(rc_cfg, 0)
            human_out = buf.getvalue()
            self.assertIn("  ~ DISCOUNTED BASE FAILURE:", human_out)
            self.assertIn("MERGE GATE PASSED", human_out)

    def test_gemini_cli_before_tool_harness_path_norm_and_fast_short_circuit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _setup_repo(repo, enforce_hook=True)

            # 1. detect_harness prioritizes Gemini CLI events before generic tool_name
            for event_name in ("BeforeTool", "AfterTool", "BeforeToolSelection"):
                self.assertEqual(
                    detect_harness({
                        "hook_event_name": event_name,
                        "tool_name": "run_shell_command",
                        "tool_input": {"command": "pytest -q"},
                    }),
                    "gemini-cli",
                )
            self.assertEqual(
                detect_harness({"tool_name": "Bash", "tool_input": {"command": "pytest -q"}}),
                "claude-code",
            )

            # 2. Gemini CLI BeforeTool denies unverified git merge (with non-canonical path)
            non_canonical_dir = f"{repo}/src/.."
            gemini_merge_payload = {
                "hook_event_name": "BeforeTool",
                "cwd": tmp,
                "tool_name": "run_shell_command",
                "tool_input": {
                    "command": "git merge --no-ff feature/clean",
                    "directory": non_canonical_dir,
                },
            }
            deny_resp = evaluate_hook_payload(gemini_merge_payload)
            self.assertEqual(deny_resp.get("decision"), "deny")
            self.assertIn("ast-merge-gate", deny_resp.get("reason", ""))
            self.assertNotIn("hookSpecificOutput", deny_resp)

            # 3. Fast short-circuit on non-merge command, non-shell tool, AfterTool, BeforeToolSelection
            for allow_payload in (
                {
                    "hook_event_name": "BeforeTool",
                    "cwd": str(repo),
                    "tool_name": "run_shell_command",
                    "tool_input": {"command": "pytest -q tests/"},
                },
                {
                    "hook_event_name": "BeforeTool",
                    "cwd": str(repo),
                    "tool_name": "read_file",
                    "tool_input": {"path": "README.md"},
                },
                {
                    "hook_event_name": "AfterTool",
                    "cwd": str(repo),
                    "tool_name": "run_shell_command",
                    "tool_input": {"command": "git merge feature/clean"},
                },
                {
                    "hook_event_name": "BeforeToolSelection",
                    "cwd": str(repo),
                },
            ):
                self.assertEqual(evaluate_hook_payload(allow_payload), {})

            # 4. Run ast-merge-gate -> Gemini CLI BeforeTool allows with empty dict {}
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(["feature/clean", "--cwd", str(repo)])
            self.assertEqual(rc, 0)

            self.assertEqual(evaluate_hook_payload(gemini_merge_payload), {})

            proc_allow = subprocess.run(
                [sys.executable, str(HOOK_SCRIPT)],
                input=json.dumps(gemini_merge_payload),
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(json.loads(proc_allow.stdout), {})

            # 5. Verify hooks/merge_gate_hook.py imports ONLY adapters (no heavy modules on non-merge)
            probe_code = (
                "import importlib.util, json, sys\n"
                f"spec = importlib.util.spec_from_file_location('hook_probe', {str(HOOK_SCRIPT)!r})\n"
                "assert spec and spec.loader\n"
                "mod = importlib.util.module_from_spec(spec)\n"
                "spec.loader.exec_module(mod)\n"
                "resp = mod.adapters.evaluate_hook_payload({\n"
                "    'hook_event_name': 'BeforeTool',\n"
                "    'tool_name': 'run_shell_command',\n"
                "    'tool_input': {'command': 'git status'},\n"
                "})\n"
                "heavy = [m for m in ('ast_merge_gate.runner', 'ast_merge_gate.selector',\n"
                "    'ast_merge_gate.ast_diff', 'ast_merge_gate.cli',\n"
                "    'ast_merge_gate.config', 'ast_merge_gate.worktree') if m in sys.modules]\n"
                "print(json.dumps({'resp': resp, 'heavy': heavy, 'has_adapters': 'ast_merge_gate.adapters' in sys.modules}))\n"
            )
            probe = subprocess.run(
                [sys.executable, "-c", probe_code],
                capture_output=True,
                text=True,
                check=True,
            )
            probe_data = json.loads(probe.stdout)
            self.assertEqual(probe_data["resp"], {})
            self.assertTrue(probe_data["has_adapters"])
            self.assertEqual(probe_data["heavy"], [])

    def test_cli_max_loc_delta_and_no_exploit_check_flags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _setup_repo(repo, enforce_hook=False)

            # Branch 1: adds 8 non-blank, non-comment LOC to src/app/mathmod.py
            run_git(repo, "checkout", "-b", "feature/bloated", check=True)
            (repo / "src" / "app" / "mathmod.py").write_text(
                "def double_val(n: int) -> int:\n"
                "    a = n\n"
                "    b = a\n"
                "    c = b\n"
                "    d = c\n"
                "    e = d\n"
                "    f = e\n"
                "    g = f\n"
                "    return g + n\n",
                encoding="utf-8",
            )
            run_git(repo, "add", "src/app/mathmod.py", check=True)
            run_git(repo, "commit", "-m", "add extra source lines", check=True)
            run_git(repo, "checkout", "main", check=True)

            # --max-loc-delta 3 fails (net delta is +7) and writes no PASS receipt
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc_loc_fail = cli_main(
                    ["feature/bloated", "--max-loc-delta", "3", "--json", "--cwd", str(repo)]
                )
            self.assertEqual(rc_loc_fail, 1)
            loc_data = json.loads(buf.getvalue())
            self.assertEqual(loc_data["status"], "FAIL")
            self.assertIsNone(loc_data["receipt_written"])
            self.assertIsNotNone(loc_data["loc_delta_violation"])
            self.assertIn("LOC DELTA BUDGET EXCEEDED:", loc_data["loc_delta_violation"])
            self.assertFalse((repo / ".agents" / "state" / "merge_gate_receipt.json").exists())

            # --max-loc-delta 10 passes and writes PASS receipt
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc_loc_pass = cli_main(
                    ["feature/bloated", "--max-loc-delta", "10", "--json", "--cwd", str(repo)]
                )
            self.assertEqual(rc_loc_pass, 0)
            self.assertEqual(json.loads(buf.getvalue())["status"], "PASS")

            # Branch 2: test file introduces sys.exit(0)
            run_git(repo, "checkout", "-b", "feature/exit-exploit", check=True)
            (repo / "tests" / "test_mathmod.py").write_text(
                "import sys\n"
                "import unittest\n"
                "from app.mathmod import double_val\n\n"
                "class TestMathMod(unittest.TestCase):\n"
                "    def test_double(self) -> None:\n"
                "        if False:\n"
                "            sys.exit(0)\n"
                "        self.assertEqual(double_val(4), 8)\n",
                encoding="utf-8",
            )
            run_git(repo, "add", "tests/test_mathmod.py", check=True)
            run_git(repo, "commit", "-m", "introduce sys.exit(0) in test", check=True)
            run_git(repo, "checkout", "main", check=True)

            receipt_path = repo / ".agents" / "state" / "merge_gate_receipt.json"
            if receipt_path.exists():
                receipt_path.unlink()

            # Default fails with exit 1, prints MERGE GATE FAILED, and writes no receipt
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc_exp_fail = cli_main(["feature/exit-exploit", "--cwd", str(repo)])
            self.assertEqual(rc_exp_fail, 1)
            human_fail = buf.getvalue()
            self.assertIn("TEST EXPLOIT [exit-zero]:", human_fail)
            self.assertIn("MERGE GATE FAILED", human_fail)
            self.assertFalse(receipt_path.exists())

            # --no-exploit-check disables exploit check and allows PASS
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc_exp_bypass = cli_main(
                    ["feature/exit-exploit", "--no-exploit-check", "--json", "--cwd", str(repo)]
                )
            self.assertEqual(rc_exp_bypass, 0)
            self.assertEqual(json.loads(buf.getvalue())["status"], "PASS")

    def test_receipt_path_containment_rejects_escape_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "nested" / "repo"
            _setup_repo(repo, enforce_hook=True)

            head_sha = resolve_commit_sha(repo, "HEAD")
            branch_sha = resolve_commit_sha(repo, "feature/clean")
            outside_receipt = base / "outside.json"
            forged_payload = {
                "status": "PASS",
                "head_sha": head_sha,
                "branch_sha": branch_sha,
                "diff_sha256": "0" * 64,
                "selected_tests": ["tests/test_mathmod.py"],
                "elapsed_s": 0.01,
                "timestamp_utc": "2026-01-01T00:00:00Z",
            }

            # 1. Parent traversal receipt_path ("../../outside.json") must fail closed
            outside_receipt.write_text(json.dumps(forged_payload), encoding="utf-8")
            (repo / ".agents" / "merge-gate.json").write_text(
                json.dumps({
                    "min_free_ram_gb": 0.01,
                    "enforce_hook_before_merge": True,
                    "receipt_path": "../../outside.json",
                }),
                encoding="utf-8",
            )

            decision = _verify_merge_receipt(repo, "feature/clean")
            self.assertFalse(decision.allow)
            self.assertIn("receipt_path", decision.reason)

            hook_resp = evaluate_hook_payload({
                "hookEventName": "PreToolUse",
                "cwd": str(repo),
                "toolCall": {
                    "name": "run_command",
                    "args": {"CommandLine": "git merge --no-ff feature/clean"},
                },
            })
            self.assertEqual(hook_resp.get("decision"), "deny")

            outside_receipt.unlink()
            cfg_escape = load_config(repo)
            self.assertEqual(cfg_escape.receipt_path, "../../outside.json")
            with self.assertRaises(ValueError):
                write_merge_receipt(
                    repo,
                    cfg_escape,
                    head_sha=head_sha,
                    branch_sha=branch_sha,
                    diff_sha256="0" * 64,
                    selected_tests=("tests/test_mathmod.py",),
                    elapsed_s=0.01,
                )
            self.assertFalse(outside_receipt.exists())

            # 2. Absolute receipt_path outside repo must fail closed in both verify and write
            outside_receipt.write_text(json.dumps(forged_payload), encoding="utf-8")
            (repo / ".agents" / "merge-gate.json").write_text(
                json.dumps({
                    "min_free_ram_gb": 0.01,
                    "enforce_hook_before_merge": True,
                    "receipt_path": str(outside_receipt),
                }),
                encoding="utf-8",
            )
            abs_decision = _verify_merge_receipt(repo, "feature/clean")
            self.assertFalse(abs_decision.allow)

            outside_receipt.unlink()
            with self.assertRaises(ValueError):
                write_merge_receipt(
                    repo,
                    MergeGateConfig(receipt_path=str(outside_receipt)),
                    head_sha=head_sha,
                    branch_sha=branch_sha,
                    diff_sha256="0" * 64,
                    selected_tests=("tests/test_mathmod.py",),
                    elapsed_s=0.01,
                )
            self.assertFalse(outside_receipt.exists())

            # 3. Symlink receipt_path escaping repo_root must fail closed on POSIX
            if os.name != "nt":
                outside_receipt.write_text(json.dumps(forged_payload), encoding="utf-8")
                (repo / ".agents" / "merge-gate.json").write_text(
                    json.dumps({
                        "min_free_ram_gb": 0.01,
                        "enforce_hook_before_merge": True,
                        "receipt_path": ".agents/state/merge_gate_receipt.json",
                    }),
                    encoding="utf-8",
                )
                state_dir = repo / ".agents" / "state"
                state_dir.mkdir(parents=True, exist_ok=True)
                receipt_link = state_dir / "merge_gate_receipt.json"
                receipt_link.symlink_to(outside_receipt)

                sym_decision = _verify_merge_receipt(repo, "feature/clean")
                self.assertFalse(sym_decision.allow)
                with self.assertRaises(ValueError):
                    write_merge_receipt(
                        repo,
                        load_config(repo),
                        head_sha=head_sha,
                        branch_sha=branch_sha,
                        diff_sha256="0" * 64,
                        selected_tests=("tests/test_mathmod.py",),
                        elapsed_s=0.01,
                    )

    def test_zero_test_fail_closed_blocks_pass_receipt_in_all_modes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo_notests"
            repo.mkdir(parents=True)
            run_git(repo, "init", "-b", "main", check=True)
            run_git(repo, "config", "user.name", "tester", check=True)
            run_git(repo, "config", "user.email", "tester@example.com", check=True)

            (repo / ".gitignore").write_text(".agents/state/\n__pycache__/\n", encoding="utf-8")
            (repo / "src" / "app").mkdir(parents=True)
            (repo / ".agents").mkdir(parents=True)
            (repo / "src" / "app" / "__init__.py").write_text("", encoding="utf-8")
            (repo / "src" / "app" / "core.py").write_text(
                "def compute_x(n: int) -> int:\n    return n + 1\n",
                encoding="utf-8",
            )
            (repo / ".agents" / "merge-gate.json").write_text(
                json.dumps({"min_free_ram_gb": 0.01}),
                encoding="utf-8",
            )
            run_git(repo, "add", ".gitignore", "src", ".agents/merge-gate.json", check=True)
            run_git(repo, "commit", "-m", "init repo without tests", check=True)

            # Branch with semantic source change and zero tests in repo
            run_git(repo, "checkout", "-b", "feat-sem-notests", check=True)
            (repo / "src" / "app" / "core.py").write_text(
                "def compute_x(n: int) -> int:\n    return n + 2\n",
                encoding="utf-8",
            )
            run_git(repo, "add", "src/app/core.py", check=True)
            run_git(repo, "commit", "-m", "semantic edit without tests", check=True)
            run_git(repo, "checkout", "main", check=True)

            receipt_path = repo / ".agents" / "state" / "merge_gate_receipt.json"

            # 1. Ephemeral worktree mode MUST FAIL and write NO PASS receipt
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc_wt = cli_main(["feat-sem-notests", "--json", "--cwd", str(repo)])
            self.assertEqual(rc_wt, 1)
            wt_data = json.loads(buf.getvalue())
            self.assertEqual(wt_data["status"], "FAIL")
            self.assertIsNone(wt_data["receipt_written"])
            self.assertTrue(any("ZERO TESTS EXECUTED:" in f for f in wt_data["failures"]))
            self.assertFalse(receipt_path.exists())

            # 2. --since HEAD mode MUST FAIL on semantic source edit with 0 tests
            (repo / "src" / "app" / "core.py").write_text(
                "def compute_x(n: int) -> int:\n    return n + 3\n",
                encoding="utf-8",
            )
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc_since = cli_main(["--since", "HEAD", "--json", "--cwd", str(repo)])
            self.assertEqual(rc_since, 1)
            since_data = json.loads(buf.getvalue())
            self.assertEqual(since_data["status"], "FAIL")
            self.assertIsNone(since_data["receipt_written"])
            self.assertTrue(any("ZERO TESTS EXECUTED:" in f for f in since_data["failures"]))
            self.assertFalse(receipt_path.exists())

            # 3. Comment/docstring-only source edit MUST PASS as 0-test no-op
            (repo / "src" / "app" / "core.py").write_text(
                '"""Docstring only."""\n# Comment only\ndef compute_x(n: int) -> int:\n    return n + 1\n',
                encoding="utf-8",
            )
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc_noop = cli_main(["--since", "HEAD", "--json", "--cwd", str(repo)])
            self.assertEqual(rc_noop, 0)
            noop_data = json.loads(buf.getvalue())
            self.assertEqual(noop_data["status"], "PASS")
            self.assertEqual(noop_data["plan"]["selected"], [])
            self.assertFalse(noop_data["plan"]["has_semantic_source_changes"])
            self.assertTrue(receipt_path.is_file())
            receipt_path.unlink()

            # 4. Empty test file (0 test cases executed) + semantic edit MUST FAIL in --in-place mode too
            run_git(repo, "checkout", "--", "src/app/core.py", check=True)
            (repo / "tests").mkdir()
            (repo / "tests" / "test_empty.py").write_text("VALUE = 1\n", encoding="utf-8")
            run_git(repo, "add", "tests/test_empty.py", check=True)
            run_git(repo, "commit", "-m", "add empty test file", check=True)

            run_git(repo, "merge", "--no-ff", "--no-commit", "feat-sem-notests", check=True)
            try:
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc_ip = cli_main(["feat-sem-notests", "--in-place", "--json", "--cwd", str(repo)])
                self.assertEqual(rc_ip, 1)
                ip_data = json.loads(buf.getvalue())
                self.assertEqual(ip_data["status"], "FAIL")
                self.assertIsNone(ip_data["receipt_written"])
                self.assertTrue(any("ZERO TESTS EXECUTED:" in f for f in ip_data["failures"]))
                self.assertFalse(receipt_path.exists())
            finally:
                run_git(repo, "merge", "--abort", check=False)


if __name__ == "__main__":
    unittest.main()
