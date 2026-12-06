# AST Merge Gate Operating Policy

## Core Merge-Gate Principle

**AST Merge Gate** (`src/ast_merge_gate/`) is a zero-dependency Python stdlib merge-gate engine that verifies branch merges inside an ephemeral detached git worktree before touching the main checkout. Every merge candidate is analyzed at structural Python AST granularity so formatting, comment, and docstring-only edits trigger zero unnecessary test runs while semantic symbol changes resolve directly and through 1-hop test helpers.

## Mandatory Pre-Merge Workflow

1. **Preview Selection (`--list`):** Before executing a merge gate on a large branch, optionally preview the deterministic selection plan and triggering reasons via:
   ```bash
   ast-merge-gate <branch> --list --json
   ```
2. **Run Ephemeral Trial-Merge Gate:** Execute the isolated merge gate against `<branch>` without mutating `HEAD` or the main checkout:
   ```bash
   ast-merge-gate <branch>
   ```
   - Exits `0` (`MERGE GATE PASSED`) and atomically writes `.agents/state/merge_gate_receipt.json` bound to `head_sha`, `branch_sha`, and `diff_sha256`.
   - Exits `1` (`MERGE GATE FAILED`) on any test failure, timeout, newly introduced skip (`fail_on_new_skips`), AST test-integrity exploit violation (`fail_on_test_exploits`), source LOC budget breach (`max_loc_delta` / `--max-loc-delta`), expired `ruled_failing` exemption, or missing `always_run` test path.
   - Exits `2` (`MERGE GATE REFUSED`) on merge conflicts, active driver processes matching `active_driver_patterns`, available RAM below `min_free_ram_gb`, or invalid git revisions.
3. **Merge Only After Verified PASS:** After exit code `0`, perform the actual `git merge <branch>`. When `"enforce_hook_before_merge": true` is enabled in `.agents/merge-gate.json` or `[tool.ast-merge-gate]`, the optional `PreToolUse` / `BeforeTool` hook (`./hooks/merge_gate_hook.py`) for Google Antigravity, Claude Code, and Gemini CLI enforces that a matching `PASS` receipt exists for the exact current `HEAD` SHA and `<branch>` commit SHA before allowing `git merge`.

## Non-Negotiable Safety Invariants

- **Never Mutate the Main Checkout During Trial Verification:** Default mode creates a sibling detached worktree, trial-merges with `--no-ff --no-commit`, symlinks git-ignored caches (excluding VCS/state/cache directories), runs isolated per-file test subprocesses with `worktree/src` prepended to `PYTHONPATH`, and unlinks every symlink before calling `git worktree remove --force`.
- **Fail Closed on Ambiguity:** Syntax errors in source or helper files, changes to `full_suite_trigger_globs`, or missing `always_run` paths fall back to full-suite selection (`*`) rather than silently skipping verification.
- **No Silent Skip Regressions:** When `fail_on_new_skips` is `true`, any skipped test not identically skipped on `HEAD` fails the gate.
- **Anti-Goodhart Test-Integrity Gate:** When `fail_on_test_exploits` is `true` (default; override only when explicitly justified via `--no-exploit-check`), AST analysis rejects newly introduced `sys.exit(0)` / `sys.exit()` / `os._exit(0)` calls in test files, newly introduced `def __eq__` methods with unconditional `return True` in any Python file, and increased numeric literal `atol` or `rtol` tolerances in modified test functions relative to `HEAD`.
- **Optional Simplicity LOC Budget:** When `max_loc_delta` (or `--max-loc-delta N`) is set, net non-blank, non-comment Python source LOC (`worktree` minus `HEAD`, crediting deleted files negatively) must not exceed `max_loc_delta`.
- **Time-Bounded Exemptions Only:** Every `ruled_failing` entry requires both a non-empty `reason` and an ISO `YYYY-MM-DD` `expires_on` date; expired entries fail closed and newly passing entries emit stale-exemption notices.
- **Worktree Config Inheritance:** Linked git worktrees inherit the main repository's `pyproject.toml` and `.agents/merge-gate.json` as base layers while allowing worktree-local overrides, without ever walking above the repository boundary.
