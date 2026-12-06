---
name: safe-worktree-merge
description: Run AST-scoped isolated test verification inside an ephemeral detached git worktree trial merge before merging a feature branch into HEAD, with fail-closed skip detection, AST test-integrity exploit checks, optional LOC delta simplicity budgeting, and atomic PASS receipt verification.
---

# Safe Worktree Merge Skill

Use this skill before merging any feature or worker branch into the active integration branch (for example, `main`) in a Python repository.

## When to Invoke

- Before running `git merge <branch>` on a branch created by a developer, subagent, or parallel worktree worker.
- When verifying local working-tree edits relative to a baseline commit (`--since <rev>`).
- When triaging whether a branch introduces merge conflicts, semantic regressions, new test skips, test-integrity exploits, excessive source LOC bloat, or expired `ruled_failing` exemptions without dirtying the main checkout.

## Step-by-Step Procedure

### 1. Preview the AST Selection Plan (Fast Read-Only Check)

Inspect which files changed, which structural Python symbols changed, and which test files are selected without running tests or mutating any files:

```bash
ast-merge-gate <branch> --list --json
```

Verify:
- `full_suite_triggered` is `false` unless `pyproject.toml`, `conftest.py`, `tests/conftest.py`, or an unparseable Python file changed.
- `missing_always_run` is empty.
- No unexpected merge conflicts caused exit code `2`.

### 2. Execute the Isolated Ephemeral Trial-Merge Gate

Run the full merge gate (use `--jobs N` to parallelize isolated per-file subprocesses when RAM headroom permits):

```bash
ast-merge-gate <branch> --jobs 2

# Optional simplicity criterion: enforce net Python source LOC delta budget
ast-merge-gate <branch> --max-loc-delta 150
```

What happens under the hood:
1. Pre-flight checks confirm no active repository drivers match `active_driver_patterns` and free system RAM meets `min_free_ram_gb`.
2. A sibling detached worktree is created at `HEAD` and trial-merged via `git merge --no-ff --no-commit <branch>`.
3. Git-ignored data/cache directories and `.venv` are symlinked into the worktree while excluding `.git`, `.agents/state`, `.claude`, and tool caches.
4. Each selected test file runs in its own isolated Python subprocess (`pytest` when available, else zero-dependency `unittest` + plain-function runner) with `worktree/src` prepended to `PYTHONPATH`, deterministic env vars, per-file timeouts, and peak RSS measurement.
5. Any skipped test is checked lazily against a clean `HEAD` worktree; newly introduced skips fail closed (`NEW SKIP`).
6. AST test-integrity exploit checks (`fail_on_test_exploits`, default `true`, opt-out via `--no-exploit-check`) reject newly introduced `sys.exit(0)` / `sys.exit()` / `os._exit(0)` in test files, unconditional `def __eq__` returning `True` in any `.py` file, and relaxed numeric `atol`/`rtol` tolerances in modified test functions. If `max_loc_delta` / `--max-loc-delta N` is set, net non-blank, non-comment Python source LOC delta (`worktree` minus `HEAD`) is checked against `N`.
7. Every symlink is unlinked before removing and pruning the ephemeral worktree so main-checkout caches are never touched.
8. On exit code `0`, an atomic PASS receipt is written to `.agents/state/merge_gate_receipt.json`.

### 3. Handle Non-Zero Exit Codes

- **Exit `1` (`MERGE GATE FAILED`):**
  - Inspect failing test node IDs, `NEW SKIP` lines, `TEST EXPLOIT` violations, `LOC DELTA BUDGET EXCEEDED` errors, `EXPIRED RULED_FAILING` notices, or `MISSING ALWAYS_RUN` errors.
  - Fix the regression on `<branch>` and re-run `ast-merge-gate <branch>`. Do **not** silence failures by adding unreviewed skips, relaxing numeric test tolerances, short-circuiting exits, or extending expired `ruled_failing` entries without a documented reason.
- **Exit `2` (`MERGE GATE REFUSED`):**
  - **Merge conflict:** Rebase or resolve conflicts on `<branch>` against `HEAD`, then re-run the gate.
  - **Active driver / low RAM:** Wait for heavy jobs in the repository to finish or free memory before re-running.

### 4. Perform the Merge

Once `ast-merge-gate <branch>` returns `0` (`MERGE GATE PASSED`), merge normally:

```bash
git merge --no-ff <branch>
```

If `"enforce_hook_before_merge": true` is configured, the `PreToolUse` / `BeforeTool` hook (`./hooks/merge_gate_hook.py`) for Antigravity, Claude Code, and Gemini CLI automatically verifies that `.agents/state/merge_gate_receipt.json` records `status == "PASS"` for the exact `HEAD` and `<branch>` commit SHAs before allowing the merge command.
