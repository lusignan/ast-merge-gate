<p align="center">
  <img alt="ast-merge-gate" src="assets/opengraph.svg" width="70%">
</p>

Zero-dependency Python 3.9+ stdlib pre-merge and `PreToolUse` / `BeforeTool` gate (`v0.2.1`, `mypy --strict`, `0` LLM tokens) for **Claude Code** and **Google Antigravity (`agy`)** that diffs docstring-invariant Python ASTs across a 1-hop mock-aware reverse symbol index, skips unaffected tests, blocks test-AST reward-hacking mutations, and verifies trial merges in detached `git worktree` checkouts.

## Why this exists

- **Full-suite CI tax on non-semantic edits:** Coding agents frequently edit docstrings, comments, or isolated helpers; running the entire `pytest` suite on every agent turn wastes local compute, while naive `mod_x.py -> test_mod_x.py` filename matchers miss regressions routed through shared test helpers, `conftest.py` fixtures, or mock targets.
- **Test-AST reward hacking (fake-green passes):** Under autonomous retry loops, coding agents occasionally turn failing suites green by injecting `sys.exit(0)` / `os._exit(0)`, defining tautological `def __eq__(self, other): return True`, loosening `atol` / `rtol` floating-point assertions, or adding `@pytest.mark.skip` decorators.
- **Dirty working-tree merge collisions:** Parallel agent worktrees frequently diverge from the target branch; running verification directly inside a dirty working tree hides merge conflicts and untracked-file dependencies until after merge.

## Benchmarks and runtime overhead

Measured on **Python 3.14.3 (`Darwin arm64`)** via `PYTHONPATH=src python3 benchmarks/bench_merge_gate.py --iterations 300 --assert-p50-ms 25.0 --assert-p99-ms 100.0` (`57` unit tests, `mypy --strict`, `0` LLM tokens):

| Execution Mode / Scenario | Runs | Median (p50) | p95 | p99 |
| --- | ---: | ---: | ---: | ---: |
| Warm AST diff and 1-hop symbol selection (3 modules, in-process) | 300 | `1.635 ms` | `1.830 ms` | `1.947 ms` |
| Warm docstring/comment edit no-op (1 module, in-process) | 300 | `0.725 ms` | `0.840 ms` | `0.988 ms` |
| Cold CLI subprocess invocation (includes CPython interpreter startup) | 20 | `33.683 ms` | `34.335 ms` | `34.798 ms` |

### Real git history replay (`46.3%` test-run reduction)

Replayed non-mutating `parent -> child` commit transitions via `git diff-tree` and `git cat-file --batch` (`PYTHONPATH=src python3 benchmarks/bench_selection_recall.py --repo /path/to/repo`):

| Repository (Commit Range) | Transitions | Test Files | Full-Suite Runs | `ast-merge-gate` Runs | Execution Reduction | Zero-Test Skips | Fail-Closed Config/Trigger Commits |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `lusignan/eutectic` (`788f748..5794162`, 37 commits) | 36 | 12 | 432 | **232** | **46.3%** | 11 | 12 (`0` full-reach surprises) |
| `lusignan/ast-merge-gate` (`7de4c77..7190740`, 13 commits) | 12 | 5 | 60 | **34** | **43.3%** | 5 | 6 (`4` config/trigger, `2` full-reach) |

### Regression recall and test-tampering matrix (100 synthetic commits)

Fault-injection matrix from `PYTHONPATH=src python3 benchmarks/bench_selection_recall.py`:

| Metric | Baseline | With `ast-merge-gate` |
| --- | --- | --- |
| Test runs across `100` commits | `6,000` (full suite every commit) | **`252`** (**`95.80%` fewer**; `100.0%` [`25/25`] docstring and comment only commits skipped) |
| Regression recall (all `65` injected regressions) | `100.0%` (`65/65`) across all `6,000` full-suite runs | **`100.0%` (`65/65`)** in `252` selected runs |
| Regression recall on 1-hop shared helper changes | `0.0%` (`0/20`) with naive filename matching | **`100.0%` (`20/20`)**, **+100.0 percentage points** |
| Fake-green test tampering blocked (`sys.exit(0)`, tautological `__eq__`, loosened `atol`) | `0.0%` (`0/7`) caught by standard test runners | **`100.0%` (`7/7`)** at **`0.0%` (`0/93`)** false positives |

*A false positive is an honest commit that the tamper check wrongly blocks. Naive filename matching runs only `test_<module>.py` for each changed `<module>.py`.*

## How it works

1. **Docstring-invariant canonical AST diffing:** Parses pre- and post-edit Python files with `ast.parse()`, strips leading `ast.Expr(Constant(str))` docstring nodes exclusively from `Module`, `ClassDef`, `FunctionDef`, and `AsyncFunctionDef` bodies, and compares canonical `ast.dump()` digests so pure comment, whitespace, and docstring commits resolve in `0.725 ms` warm p50 and run `0` tests.
2. **Mock-aware 1-hop reverse symbol indexing:** Walks intra-repo `import` / `from ... import` edges, `__init__.py` package re-exports, directory-scoped `conftest.py` fixtures, 1-hop test-helper modules, and string-targeted `unittest.mock.patch` / `monkeypatch.setattr` targets to select affected `pytest` files, failing closed to the full suite when build/config files (`pyproject.toml`) change.
3. **Pre-merge test-AST integrity scan & detached worktree trial merge:** Inspects modified `tests/**/*.py` ASTs to reject early process exits, unconditional equality overrides, relaxed numeric tolerances, new skip markers, and `--max-loc-delta` breaches before executing selected tests inside an ephemeral detached `git worktree`.

Every CLI flag, exit code, and configuration key below was checked against `ast-merge-gate --help` and `examples/merge-gate.example.json`:

| Surface | Name | Behavior |
| --- | --- | --- |
| Argument | `branch` | Git branch or commit ref to trial-merge against `HEAD`. |
| Flag | `--list` | Print selected tests and triggering reasons; run nothing and write no receipt. |
| Flag | `--json` | Emit machine-readable JSON output. |
| Flag | `--jobs N` | Run up to `N` isolated per-file test subprocesses in parallel. |
| Flag | `--since REV` | Gate working-tree edits (including untracked `.py` files) relative to `REV` instead of trial-merging a branch. |
| Flag | `--in-place` | Inspect or test an already-staged merge in the current checkout without creating a worktree. |
| Flag | `--discount-base-failures` | Discount failures that already fail identically on the baseline ref. |
| Flag | `--max-loc-delta N` | Fail when net non-blank, non-comment Python source growth exceeds `N` lines. |
| Flag | `--no-exploit-check` | Disable the test-AST integrity scan for this run. |
| Flag | `--cwd CWD` | Working directory inside the target git repository. |
| Exit code | `0` | `PASS` or `LIST`: all selected tests passed; a real run writes an atomic receipt. |
| Exit code | `1` | `FAIL`: test failure, timeout, `NEW SKIP`, `TEST EXPLOIT`, `max_loc_delta` breach, expired `ruled_failing` entry, or missing `always_run` path. |
| Exit code | `2` | `REFUSED`: merge conflict, active driver process, free RAM below `min_free_ram_gb`, or invalid revision. |
| Config key | `full_suite_trigger_globs` | Paths whose change selects the whole suite (fail-closed). |
| Config key | `always_run` | Test paths pinned into every selection. |
| Config key | `ruled_failing` | Time-bounded exemptions with `reason` and `expires_on`. |

## Quickstart and hook setup

### 1. Install (`pip` or `uv`, zero runtime dependencies)

```bash
git clone https://github.com/lusignan/ast-merge-gate.git && cd ast-merge-gate
python3 -m pip install -e .
```

### 2. Configure repository triggers and diff bounds

Drop `.agents/merge-gate.json` at your repository root (or use `[tool.ast-merge-gate]` in `pyproject.toml`; linked git worktrees inherit the main checkout's file as a base layer). Every key is optional; see [`examples/merge-gate.example.json`](examples/merge-gate.example.json) for the full schema:

```json
{
  "source_globs": ["src/**/*.py"],
  "test_globs": ["tests/**/test_*.py", "tests/**/*_test.py"],
  "full_suite_trigger_globs": ["pyproject.toml", "conftest.py", "tests/conftest.py"],
  "always_run": ["tests/test_smoke.py"],
  "min_free_ram_gb": 2.0,
  "per_file_timeout_seconds": 300,
  "fail_on_new_skips": true,
  "fail_on_test_exploits": true,
  "max_loc_delta": 150,
  "enforce_hook_before_merge": true
}
```

Smoke test the selection plan for a branch without touching the checkout or writing a receipt, then run the full trial merge:

```bash
ast-merge-gate feature/parser-fix --list --json
ast-merge-gate feature/parser-fix --jobs 4
```

### 3. Register the merge-receipt hook

With `"enforce_hook_before_merge": true`, the hook blocks `git merge <branch>` until `.agents/state/merge_gate_receipt.json` holds a `PASS` receipt that matches both `HEAD` and `<branch>^{commit}`. Safe flags (`--no-commit`, `--abort`, `--quit`, `--continue`, `--help`) pass through.

**Claude Code (`.claude/settings.json`):**

```json
{
  "hooks": {
    "PreToolUse": [
      {
        "matcher": "Bash",
        "hooks": [
          {
            "type": "command",
            "command": "python3 /path/to/ast-merge-gate/hooks/merge_gate_hook.py",
            "timeout": 10
          }
        ]
      }
    ]
  }
}
```

**Google Antigravity:** clone into `~/.gemini/config/plugins/ast-merge-gate`. Antigravity loads `plugin.json`, `rules/AGENTS.md`, `skills/safe-worktree-merge/SKILL.md`, and the bundled `hooks.json`:

```json
{
  "ast-merge-gate": {
    "PreToolUse": [
      {
        "matcher": "run_command|Bash",
        "hooks": [
          {
            "type": "command",
            "command": "python3 ./hooks/merge_gate_hook.py",
            "timeout": 10
          }
        ]
      }
    ]
  }
}
```

**Gemini CLI (`.gemini/settings.json`):** the same script reads `BeforeTool` payloads and answers `{}` on allow or `{"decision": "deny", "reason": "..."}` on deny.

```json
{
  "hooks": {
    "BeforeTool": [
      {
        "matcher": "run_shell_command",
        "hooks": [
          {
            "type": "command",
            "command": "python3 /path/to/ast-merge-gate/hooks/merge_gate_hook.py",
            "timeout": 10
          }
        ]
      }
    ]
  }
}
```

## Explicit non-goals and limitations

- **1-hop inner-loop filter, not a sound transitive call-graph analyzer:** Static 1-hop symbol indexing operates within a `< 25 ms` inner-loop budget; an internal behavior change in `C()` called indirectly via `test_A -> A() -> B() -> C()` without modifying `A` or `B` is outside 1-hop reach. Always run the full `pytest` suite in final merge CI, and pin high-fan-in core modules via `always_run` or `full_suite_trigger_globs`.
- **Dynamic dispatch fallback:** Runtime string concatenation in `importlib.import_module`, dynamic `getattr` registries, C-extension side effects, and variable-bound `patch.object` targets cannot be resolved statically and require `always_run` pinning or full-suite fallback.
- **Residual test-tampering vectors:** Static test-AST scanning blocks `sys.exit(0)`, `__eq__` overrides, loosened `atol`/`rtol` literals, and added skip decorators, but cannot detect semantic test hollowing such as mocking the target function under test, swallowing `AssertionError` inside custom helper wrappers, or zeroing fixture inputs.

## Architecture

See [`docs/`](docs/) for full CLI flags, JSON hook payload schemas, and synthetic fault-injection corpus methodology.

Architected and specified by Zac de Lusignan under deterministic AST, `mypy --strict`, and invariant test gates. Zero-dependency Python 3.9+ stdlib implementation synthesized with coding-agent assistance and verified against reproducible local benchmarks.
