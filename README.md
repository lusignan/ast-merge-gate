<p align="left">
  <a href="#readme"><img alt="ast-merge-gate" src="assets/logo.svg" height="72"></a>
</p>

# AST Merge Gate

**Zero-dependency AST-scoped test selector, ephemeral detached `git worktree` trial-merge runner, anti-Goodhart test-integrity gate, and `PreToolUse` / `BeforeTool` receipt guard for Google Antigravity, Claude Code, and Gemini CLI (`0` LLM tokens, pure Python 3.9+ stdlib).**

<p align="left">
  <a href="https://github.com/lusignan/ast-merge-gate/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/lusignan/ast-merge-gate/ci.yml?branch=main&style=flat-square&label=ci&labelColor=1E292D&color=9FBBCD" alt="CI"></a>
  <a href="#quick-start"><img src="https://img.shields.io/badge/harnesses-Antigravity%20%7C%20Claude%20Code%20%7C%20Gemini%20CLI-9FBBCD?style=flat-square&labelColor=1E292D" alt="Harnesses: Antigravity | Claude Code | Gemini CLI"></a>
  <a href="pyproject.toml"><img src="https://img.shields.io/badge/python-3.9%2B-9FBBCD?style=flat-square&labelColor=1E292D" alt="Python 3.9+"></a>
  <a href="pyproject.toml"><img src="https://img.shields.io/badge/dependencies-0%20(stdlib%20only)-9FBBCD?style=flat-square&labelColor=1E292D" alt="Zero Dependencies"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-9FBBCD?style=flat-square&labelColor=1E292D" alt="MIT License"></a>
</p>

---

## Why `ast-merge-gate`?

Merging feature or agent-authored worktree branches into `main` typically fails in one of two ways:

1. **Running the entire test suite on every small merge** burns minutes (or hours on data-heavy repositories) even when only one function or docstring changed.
2. **Running ad-hoc tests in the main checkout** risks mutating your working tree, silently skipping tests introduced on the branch, leaving stale editable `.pth` imports pointing at old code, or hitting OOM when background jobs are already running.

`ast-merge-gate` solves both cleanly in pure Python stdlib:

- **Comment- & Docstring-Invariant AST Diffing:** Formatting, comment, and docstring-only edits select `0` tests. Function, method, class-header/constructor, and module-constant edits emit exact canonical symbols; syntax errors fail closed (`*`).
- **Comment- & Docstring-Free AST Reverse Index + 1-Hop Helper Graph:** Indexes 300+ test files and `tests/` helper/fixture modules via executable-code AST scanning (`CodeReferences` / `extract_code_references`) in milliseconds (`p50 < 25 ms`), ignoring comments, docstrings, and prose string literals while still capturing dynamic `monkeypatch.setattr`, `mock.patch`, `patch.object`, and `usefixtures` string targets (with a lexical scrubber fallback on `SyntaxError` test files) and enforcing strict `>= 4`-char identifier and `< 4`-char `.name(` call boundaries.
- **Ephemeral Detached Worktree Trial Merge:** Creates a sibling detached worktree at `HEAD`, runs `git merge --no-ff --no-commit <branch>`, symlinks git-ignored data caches and `.venv` (while excluding `.git`, `.agents/state`, and caches), runs tests with `worktree/src` shadowing editable installs, and unlinks every symlink before removing and pruning the worktree.
- **Isolated Per-File Execution with Peak RSS, Skip Guard, & Optional Base Failure Discounting:** Runs each selected test file in its own subprocess (`pytest` when installed, or zero-dependency `unittest` + plain-function runner), tracks peak RSS, enforces expiring `ruled_failing` exemptions, lazily checks `HEAD` to fail closed on any newly introduced test skip (`NEW SKIP`), and optionally discounts pre-existing `HEAD` failures via `discount_base_failures` / `--discount-base-failures` (off by default, sharing a single cached `HEAD` worktree with skip verification).
- **Anti-Goodhart Test-Integrity Gate & Optional `--max-loc-delta` Simplicity Criterion:** Static AST checks (`fail_on_test_exploits`, enabled by default, opt-out via `--no-exploit-check`) reject newly introduced `sys.exit(0)` / `sys.exit()` / `os._exit(0)` calls in test files, newly introduced `def __eq__` methods returning unconditional `True` in any `.py` file, and loosened numeric `atol` / `rtol` tolerances in modified test functions. Optional `max_loc_delta` / `--max-loc-delta N` caps net non-blank, non-comment Python source LOC growth (`worktree` minus `HEAD`, crediting deleted files negatively).
- **Atomic PASS Receipt & Optional `PreToolUse` / `BeforeTool` Hook:** Writes an atomic `merge_gate_receipt.json` tied to `(head_sha, branch_sha, diff_sha256)`. Enable `"enforce_hook_before_merge": true` to have Google Antigravity, Claude Code, or Gemini CLI block `git merge <branch>` until a matching `PASS` receipt exists, with fast non-merge command short-circuiting and `posixpath.normpath` path canonicalization.

---

## Quick Start

### Install (Editable or Direct Module Execution)

```bash
# Editable install (zero external runtime dependencies)
pip install -e /path/to/ast-merge-gate

# Or run directly from source without installing
PYTHONPATH=/path/to/ast-merge-gate/src python3 -m ast_merge_gate --help
```

### Common Commands

```bash
# 1. Preview selected tests and reasons for a feature branch (read-only, no receipt)
ast-merge-gate feature/parser-fix --list --json

# 2. Run isolated trial-merge gate in an ephemeral detached worktree
ast-merge-gate feature/parser-fix

# 3. Parallelize isolated per-file test subprocesses
ast-merge-gate feature/parser-fix --jobs 4

# 4. Gate local working-tree edits relative to a commit or tag (includes untracked .py files)
ast-merge-gate --since HEAD~1

# 5. Inspect or test an already-staged in-place merge without creating a worktree
ast-merge-gate feature/parser-fix --in-place

# 6. Opt in to discounting pre-existing HEAD failures while still failing closed on new regressions
ast-merge-gate feature/parser-fix --discount-base-failures

# 7. Enforce a net Python source LOC simplicity budget (and optionally bypass exploit checks)
ast-merge-gate feature/parser-fix --max-loc-delta 100
ast-merge-gate feature/parser-fix --no-exploit-check
```

### Exit Codes

| Exit Code | Status | Meaning |
|---|---|---|
| `0` | `PASS` / `LIST` | All selected tests passed (or `--list` succeeded). Writes atomic `PASS` receipt on real runs. |
| `1` | `FAIL` | Test failure, subprocess timeout, newly introduced skip (`NEW SKIP`), AST test-integrity exploit (`TEST EXPLOIT`), `max_loc_delta` budget breach, expired `ruled_failing`, or missing `always_run` path. |
| `2` | `REFUSED` | Merge conflict, active repository driver process, available RAM below `min_free_ram_gb`, or invalid CLI/git revision. |

---

## Configuration

Configure `ast-merge-gate` in `pyproject.toml` under `[tool.ast-merge-gate]`, in `.agents/merge-gate.json`, or both (`.agents/merge-gate.json` overlays `pyproject.toml`). Linked git worktrees automatically inherit the main repository's configuration as a base layer. See [examples/merge-gate.example.json](examples/merge-gate.example.json).

```json
{
  "source_globs": ["src/**/*.py"],
  "test_globs": ["tests/**/test_*.py", "tests/**/*_test.py"],
  "full_suite_trigger_globs": ["pyproject.toml", "conftest.py", "tests/conftest.py"],
  "always_run": [],
  "active_driver_patterns": [],
  "min_free_ram_gb": 2.0,
  "max_parallel_files": 1,
  "per_file_timeout_seconds": 300,
  "fail_on_new_skips": true,
  "fail_on_test_exploits": true,
  "max_loc_delta": null,
  "discount_base_failures": false,
  "ignore_symlink_excludes": [
    ".git",
    ".venv",
    "venv",
    ".claude",
    ".agents/state",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache"
  ],
  "test_env": {
    "PYTHONHASHSEED": "0",
    "OMP_NUM_THREADS": "1",
    "OPENBLAS_NUM_THREADS": "1",
    "VECLIB_MAXIMUM_THREADS": "1",
    "POLARS_MAX_THREADS": "1"
  },
  "receipt_path": ".agents/state/merge_gate_receipt.json",
  "enforce_hook_before_merge": false,
  "ruled_failing": {
    "tests/test_legacy.py::test_known_issue": {
      "reason": "Tracked upstream migration #42",
      "expires_on": "2026-12-31"
    }
  }
}
```

### Equivalent `pyproject.toml` Syntax (Python 3.9+ Compatible)

```toml
[tool.ast-merge-gate]
source_globs = ["src/**/*.py"]
test_globs = ["tests/**/test_*.py", "tests/**/*_test.py"]
always_run = ["tests/test_smoke.py"]
min_free_ram_gb = 2.0
fail_on_new_skips = true
fail_on_test_exploits = true
# max_loc_delta = 150
discount_base_failures = false
enforce_hook_before_merge = false

[tool.ast-merge-gate.test_env]
PYTHONHASHSEED = "0"
OMP_NUM_THREADS = "1"

[tool.ast-merge-gate.ruled_failing."tests/test_legacy.py::test_known_issue"]
reason = "Tracked upstream migration #42"
expires_on = "2026-12-31"
```

---

## Optional `PreToolUse` / `BeforeTool` Receipt Guard (Antigravity, Claude Code & Gemini CLI)

`ast-merge-gate` ships with `plugin.json`, `hooks.json`, and `./hooks/merge_gate_hook.py` supporting **Google Antigravity** (`PreToolUse` / `run_command`), **Claude Code** (`PreToolUse` / `Bash`), and **Gemini CLI** (`BeforeTool` / `run_shell_command`, plus pass-through `AfterTool` and `BeforeToolSelection`).

1. Enable enforcement in your target repository's `.agents/merge-gate.json` (or `[tool.ast-merge-gate]`):
   ```json
   {
     "enforce_hook_before_merge": true
   }
   ```
2. Install the plugin (or wire `./hooks/merge_gate_hook.py` in your harness `PreToolUse` / `BeforeTool` hook config). The hook imports only `ast_merge_gate.adapters` and immediately short-circuits whenever `"merge"` is absent from the command string.
3. Safe flags (`git merge --no-commit`, `--abort`, `--quit`, `--continue`, `--help`) are always allowed. Any real `git merge <branch>` (including compound chains like `cd /path/to/repo && git merge feature` or `git -C /path/to/repo merge feature`, with paths canonicalized via `posixpath.normpath`) is blocked until `.agents/state/merge_gate_receipt.json` contains `status == "PASS"` matching both `HEAD` and `<branch>^{commit}`. Gemini CLI receives `{}` on allow and `{"decision": "deny", "reason": "..."}` on deny.

---

## Benchmarks & Development

```bash
# Compile all Python modules
python3 -m compileall -q src hooks benchmarks tests

# Run zero-dependency unittest suite
PYTHONPATH=src python3 -m unittest discover -s tests -v

# Run synthetic 200-module / 300-test latency benchmark with p50/p99 gates
PYTHONPATH=src python3 benchmarks/bench_merge_gate.py --assert-p50-ms 25.0 --assert-p99-ms 100.0

# Optional dev checks (ruff + mypy --strict + pytest)
ruff check src tests benchmarks hooks
mypy --strict src
pytest -q
```

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for full algorithmic details, [rules/AGENTS.md](rules/AGENTS.md) for agent policy guidance, and [skills/safe-worktree-merge/SKILL.md](skills/safe-worktree-merge/SKILL.md) for the step-by-step merge workflow skill.

---

## Related Control-Plane Packages

| Package | Lifecycle Boundary | Deterministic Guarantee (`0` LLM Tokens) |
|---|---|---|
| [`eutectic`](https://github.com/lusignan/eutectic) | `PreToolUse` / `PostToolUse` / `BeforeTool` | Role-separated multi-LLM alloy assignment, Layer-3 POLA & test locks, `Builder != Auditor` AST audit packets, cache hysteresis & pace-deficit quota state machine |
| [`execution-governor`](https://github.com/lusignan/execution-governor) | `PreInvocation` / `PreToolUse` / `Stop` | Cross-repo CPU/RAM lease broker, live RSS watchdog, SHA-256 preflight gate, ratchet stall circuit breaker, worktree port isolation & Dual-ETA clock |
| [`epistemic-hooks`](https://github.com/lusignan/epistemic-hooks) | `PreToolUse` / `PostToolUse` / `Stop` / CI | Holdout data vault lock, monotonic trial counter + deflated z-hurdles, session numeric-provenance verification, query-first guards & 15-check Git-preregistered auditing |
| **[`ast-merge-gate`](https://github.com/lusignan/ast-merge-gate)** | `PreToolUse` / `BeforeTool` / Merge CLI | Comment/docstring-invariant AST symbol diffing, `<25 ms` 1-hop reverse test index, anti-Goodhart test-integrity gate, LOC delta budget & detached `git worktree` trial-merge receipts |
| [`git-ledger-rotate`](https://github.com/lusignan/git-ledger-rotate) | `PreToolUse` / `BeforeTool` / `pre-commit` | `merge=union` Retained-Anchor archival rotation across unmerged branches, path-contained manifest checks & SHA-256 frozen-shard immutability guards |

---

## License

MIT License. Copyright (c) 2026 Zac de Lusignan. See [LICENSE](LICENSE).
