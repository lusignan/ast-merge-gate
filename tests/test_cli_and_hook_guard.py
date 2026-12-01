"""Tests for CLI modes, atomic receipts, and Antigravity / Claude Code PreToolUse hook guards."""
from __future__ import annotations

import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from ast_merge_gate.adapters import evaluate_hook_payload, split_compound_shell_commands
from ast_merge_gate.cli import main as cli_main
from ast_merge_gate.worktree import run_git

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
                "import unittest\nclass TestU(unittest.TestCase):\n    def test_u(self): self.assertTrue(True)\n",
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


if __name__ == "__main__":
    unittest.main()
