<p align="left">
  <a href="#readme"><img alt="ast-merge-gate" src="assets/logo.svg" height="72"></a>
</p>

# AST Merge Gate

Merging agent-authored branches fails at two extremes: running the full test suite on every minor edit stalls velocity, while ad-hoc in-place testing mutates the main checkout and misses test tampering such as widened `atol`/`rtol` tolerances, `sys.exit(0)` exits, or silent skips. **`ast-merge-gate`** is a zero-dependency Python 3.9+ stdlib merge gate providing AST symbol-graph indexing, mock-aware 1-hop affected-target test selection, static anti-Goodhart test-integrity gating, ephemeral detached `git worktree` trial merges, and `PreToolUse` / `BeforeTool` merge-receipt enforcement at **`0` LLM tokens**.

<p align="left">
  <a href="https://github.com/lusignan/ast-merge-gate/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/lusignan/ast-merge-gate/ci.yml?branch=main&style=flat-square&label=ci&labelColor=1E292D&color=9FBBCD" alt="CI"></a>
  <a href="#quick-start"><img src="https://img.shields.io/badge/harnesses-Antigravity%20%7C%20Claude%20Code%20%7C%20Gemini%20CLI-9FBBCD?style=flat-square&labelColor=1E292D" alt="Harnesses: Antigravity | Claude Code | Gemini CLI"></a>
  <a href="pyproject.toml"><img src="https://img.shields.io/badge/python-3.9%2B-9FBBCD?style=flat-square&labelColor=1E292D" alt="Python 3.9+"></a>
  <a href="pyproject.toml"><img src="https://img.shields.io/badge/dependencies-0%20(stdlib%20only)-9FBBCD?style=flat-square&labelColor=1E292D" alt="Zero Dependencies"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-9FBBCD?style=flat-square&labelColor=1E292D" alt="MIT License"></a>
</p>

---

## Core Mechanisms

- **Comment- & Docstring-Invariant AST Symbol-Graph Diffing:** Formatting, comment, and docstring-only edits select `0` tests. Function, method, class-header/constructor, and module-constant edits emit canonical symbol keys; syntax errors fail closed to the full suite (`*`).
- **Mock-Aware Affected-Target Test Selection (1-Hop Reverse Index):** Indexes 300+ test files and `tests/` helper/fixture modules via executable-code AST scanning (`CodeReferences` / `extract_code_references`) at **`4.05 ms` warm p50** (`<25 ms` CI gate), ignoring comments, docstrings, and prose string literals while resolving dynamic `monkeypatch.setattr`, `unittest.mock.patch`, `patch.object`, and `usefixtures` string targets (with a lexical scrubber fallback on `SyntaxError` test files) and strict `>= 4`-char identifier / `< 4`-char `.name(` boundaries.
- **Static Anti-Goodhart Test-Integrity Gating & LOC Simplicity Budgets:** AST analysis (`fail_on_test_exploits`, enabled by default, opt-out via `--no-exploit-check`) rejects newly introduced `sys.exit(0)` / `sys.exit()` / `os._exit(0)` calls in test files, newly introduced `def __eq__` methods with unconditional `return True` in any `.py` file, and loosened numeric `atol` / `rtol` tolerances in modified test functions. Optional `max_loc_delta` / `--max-loc-delta N` caps net non-blank, non-comment Python source LOC growth (`worktree` minus `HEAD`, crediting deleted files negatively).
- **Ephemeral Detached Worktree Trial Merge:** Creates a sibling detached worktree at `HEAD`, runs `git merge --no-ff --no-commit <branch>`, symlinks git-ignored data caches and `.venv` (excluding `.git`, `.agents/state`, and caches), runs tests with `worktree/src` shadowing editable installs, and unlinks every symlink before removing and pruning the worktree.
- **Isolated Per-File Execution, Skip Guard & Optional Base Failure Discounting:** Runs each selected test file in its own subprocess (`pytest` when installed, or zero-dependency `unittest` + plain-function runner), tracks peak RSS, enforces time-bounded `ruled_failing` exemptions, lazily checks `HEAD` to fail closed on any newly introduced test skip (`NEW SKIP`), and optionally discounts pre-existing `HEAD` failures via `discount_base_failures` / `--discount-base-failures` (off by default, sharing one cached `HEAD` worktree with skip verification).
- **Atomic PASS Receipt & `PreToolUse` / `BeforeTool` Hook Guard:** Writes an atomic `merge_gate_receipt.json` bound to `(head_sha, branch_sha, diff_sha256)`. Enable `"enforce_hook_before_merge": true` so Google Antigravity, Claude Code, or Gemini CLI blocks `git merge <branch>` until a matching `PASS` receipt exists, with fast non-merge command short-circuiting and `posixpath.normpath` path canonicalization.

---

## Quick Start

### 1. Install (Editable or Direct Module Execution)

```bash
git clone https://github.com/lusignan/ast-merge-gate.git && cd ast-merge-gate
pip install -e .   # zero external runtime dependencies

# Or run directly from source without installing
PYTHONPATH=src python3 -m ast_merge_gate --help
```

### 2. Common CLI Commands

```bash
# 1. Preview selected tests and triggering reasons for a branch (read-only, no receipt)
ast-merge-gate feature/parser-fix --list --json

# 2. Run isolated trial-merge gate in an ephemeral detached worktree
ast-merge-gate feature/parser-fix

# 3. Parallelize isolated per-file test subprocesses
ast-merge-gate feature/parser-fix --jobs 4

# 4. Gate local working-tree edits relative to a commit or tag (includes untracked .py files)
ast-merge-gate --since HEAD~1

# 5. Inspect or test an already-staged in-place merge without creating a worktree
ast-merge-gate feature/parser-fix --in-place

# 6. Discount pre-existing HEAD failures while failing closed on new regressions
ast-merge-gate feature/parser-fix --discount-base-failures

# 7. Enforce a net Python source LOC simplicity budget (or opt out of exploit checks)
ast-merge-gate feature/parser-fix --max-loc-delta 100
ast-merge-gate feature/parser-fix --no-exploit-check
```

### 3. Exit Codes

| Exit Code | Status | Meaning |
|---|---|---|
| `0` | `PASS` / `LIST` | All selected tests passed (or `--list` succeeded). Writes atomic `PASS` receipt on real runs. |
| `1` | `FAIL` | Test failure, subprocess timeout, newly introduced skip (`NEW SKIP`), AST test-integrity exploit (`TEST EXPLOIT`), `max_loc_delta` budget breach, expired `ruled_failing`, or missing `always_run` path. |
| `2` | `REFUSED` | Merge conflict, active repository driver process, available RAM below `min_free_ram_gb`, or invalid CLI/git revision. |

### 4. Register Hook Guard in Antigravity, Claude Code & Gemini CLI

Enable receipt enforcement in your target repository's `.agents/merge-gate.json` (or `[tool.ast-merge-gate]`):

```json
{
  "enforce_hook_before_merge": true
}
```

- **Google Antigravity:** Clone into `~/.gemini/config/plugins/ast-merge-gate`. Antigravity loads `plugin.json`, `hooks.json` (`PreToolUse` on `run_command|Bash`), `rules/AGENTS.md`, and `skills/safe-worktree-merge/SKILL.md` automatically.
- **Claude Code (`.claude/settings.json`):**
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
- **Gemini CLI (`.gemini/settings.json`):**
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

`hooks/merge_gate_hook.py` imports only `ast_merge_gate.adapters` and short-circuits immediately when `"merge"` is absent from the command string. Safe flags (`git merge --no-commit`, `--abort`, `--quit`, `--continue`, `--help`) pass through; real `git merge <branch>` calls (including compound `cd ... && git merge` or `git -C ... merge` chains canonicalized via `posixpath.normpath`) are blocked until `.agents/state/merge_gate_receipt.json` carries `status == "PASS"` matching both `HEAD` and `<branch>^{commit}`. Gemini CLI receives `{}` on allow and `{"decision": "deny", "reason": "..."}` on deny.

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

## Cloud CI/CD, Machine-Readable Receipts & MCP Interoperability

- **Containerized CI/CD Ready:** Pure Python 3.9+ stdlib (`dependencies = []`, `mypy --strict` across `9` source modules) runs identically on local hosts and ephemeral `GitHub Actions`, `Azure DevOps`, or `Docker` runners via `ast-merge-gate <branch> --list --json` and `ast-merge-gate <branch> --json`.
- **Structured Receipts & Fast Hook Dispatch:** Emits deterministic JSON selection plans and atomic `merge_gate_receipt.json` files (`head_sha`, `branch_sha`, `diff_sha256`, selected files, exploit findings, peak RSS), and runs alongside `MCP` tool servers either standalone via `hooks/merge_gate_hook.py` or in-process inside [`eutectic/hooks/suite_dispatch.py`](https://github.com/lusignan/eutectic/blob/main/hooks/suite_dispatch.py).

---

## Latency Benchmarks & Development

Measured live on **Python 3.14.3 (`Darwin arm64`, synthetic 200-module / 300-test / 1-helper repository)** via `PYTHONPATH=src python3 benchmarks/bench_merge_gate.py --assert-p50-ms 25.0 --assert-p99-ms 100.0` (`36` unit tests, `5,476` `src/` LOC, `mypy --strict` pass, `0` LLM tokens):

| Scenario | Iterations | p50 (ms) | p95 (ms) | p99 (ms) | Max (ms) |
|---|---:|---:|---:|---:|---:|
| `cold_index_and_select` (3 modules) | 25 | 62.342 | 86.406 | 95.682 | 97.696 |
| `warm_ast_diff_and_select` (3 modules) | 50 | 4.048 | 10.368 | 18.025 | 22.647 |
| `warm_docstring_only_noop` (1 module) | 50 | 0.838 | 1.274 | 1.945 | 2.545 |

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

## Composable Control-Plane Suite ([`github.com/lusignan`](https://github.com/lusignan))

| Package | Lifecycle Boundary | Deterministic Guarantee (`0` LLM Tokens) | Latency & Suite |
|---|---|---|---|
| [`eutectic`](https://github.com/lusignan/eutectic) | `PreToolUse` / `PostToolUse` / `BeforeTool` | Asymmetric multi-model role routing, prefix-cache hysteresis, POLA sandboxes, `Builder != Auditor` AST audit packets & JSONL replay | `0.476 ms` p50 · `140` tests |
| **[`ast-merge-gate`](https://github.com/lusignan/ast-merge-gate)** | `PreToolUse` / `BeforeTool` / Merge CLI | Docstring-invariant AST symbol-graph diffing, mock-aware 1-hop test selection, anti-Goodhart test-integrity gate & detached `git worktree` trial merges | `<25 ms` gate (`4.05 ms` p50) · `36` tests |
| [`epistemic-hooks`](https://github.com/lusignan/epistemic-hooks) | `PreToolUse` / `PostToolUse` / `Stop` / CI | Holdout-vault locks, monotonic trial ledger + anti-noise deflated `z`-hurdles, session numeric/citation provenance & 15-check Git ancestry auditing | `0.228 ms` p50 · `74` tests |
| [`execution-governor`](https://github.com/lusignan/execution-governor) | `PreInvocation` / `PreToolUse` / `Stop` | Cross-repo `fcntl`/`msvcrt` CPU/RAM lease broker, live RSS watchdog, SHA-256 preflight gate, ratchet stall breaker & worktree port isolation | `0.240 ms` p50 · `42` tests |
| [`git-ledger-rotate`](https://github.com/lusignan/git-ledger-rotate) | `PreToolUse` / `BeforeTool` / `pre-commit` | `merge=union` Retained-Anchor archival rotation across unmerged branches, path-contained manifest checks & SHA-256 frozen-shard seals | `<15 ms` gate (`3.04 ms` hook p50) · `25` tests |

---

## License

MIT License. Copyright (c) 2026 Zac de Lusignan. See [LICENSE](LICENSE).
