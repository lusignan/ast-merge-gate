<p align="left">
  <a href="#readme"><img alt="ast-merge-gate" src="assets/logo.svg" height="96"></a>
</p>

Merging agent-authored branches breaks at two extremes. Running a full test suite on every small edit stalls velocity, while ad-hoc in-place testing mutates the main checkout and misses weakened test assertions (`atol` or `rtol` loosening, `sys.exit(0)`, or silent skips). **`ast-merge-gate`** is a zero-dependency Python 3.9+ standard-library merge gate that diffs Python Abstract Syntax Trees (ASTs) to select affected tests, blocks test-assertion tampering, and validates candidate merges inside ephemeral detached `git worktree` checkouts at **`2.227 ms` warm 3-module selection p50** and **`0` Large Language Model (LLM) tokens**.

<p align="left">
  <a href="https://github.com/lusignan/ast-merge-gate/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/lusignan/ast-merge-gate/ci.yml?branch=main&style=flat-square&label=ci&labelColor=1E292D&color=9FBBCD" alt="CI"></a>
  <a href="#quickstart--hook-setup"><img src="https://img.shields.io/badge/harnesses-Claude%20Code%20%7C%20Google%20Antigravity%20%7C%20Gemini%20CLI-9FBBCD?style=flat-square&labelColor=1E292D" alt="Harnesses: Claude Code | Google Antigravity | Gemini CLI"></a>
  <a href="pyproject.toml"><img src="https://img.shields.io/badge/python-3.9%2B-9FBBCD?style=flat-square&labelColor=1E292D" alt="Python 3.9+"></a>
  <a href="pyproject.toml"><img src="https://img.shields.io/badge/dependencies-0%20(stdlib%20only)-9FBBCD?style=flat-square&labelColor=1E292D" alt="Zero Dependencies"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-9FBBCD?style=flat-square&labelColor=1E292D" alt="MIT License"></a>
</p>

---

## Benchmarks & runtime overhead

Measured on **Python 3.14.3 (`Darwin arm64`)** via `PYTHONPATH=src python3 benchmarks/bench_merge_gate.py --assert-p50-ms 25.0 --assert-p99-ms 100.0` for `ast-merge-gate v0.2.1` (`10,347` lines of code (LOC) across `9` Python modules in `src/ast_merge_gate/`, `57` unit tests, `mypy --strict`, **`0` LLM tokens**):

| Scenario | Iterations | Median (p50, ms) | p95 (ms) | p99 (ms) |
|---|---:|---:|---:|---:|
| Cold repository index and AST selection (3 modules) | 25 | 80.814 | 108.333 | 110.139 |
| Warm AST diff and symbol selection (3 modules) | 50 | 2.227 | 2.260 | 2.354 |
| Warm docstring edit no-op (1 module) | 50 | 0.961 | 1.137 | 1.252 |

*Synthetic benchmark repository: 200 Python modules, 300 test files, and 1 shared helper module on Python 3.14.3 (`Darwin arm64`). Latencies measure wall-clock time in milliseconds with garbage collection paused around timed loops.*

Pure comment and docstring edits resolve in **`0.961 ms` p50** and run `0` tests. Semantic edits resolve affected tests across direct imports, intra-repo package re-exports, 1-hop test helpers, `conftest.py` fixtures, and `unittest.mock.patch` or `monkeypatch.setattr` targets in **`2.227 ms` p50**.

### Outcome benchmark: fault, exploit, and skip matrix

Measured on **Python 3.14.3 (`Darwin arm64`)** via `PYTHONPATH=src python3 benchmarks/bench_selection_recall.py --assert-recall 1.0 --assert-exploit-recall 1.0 --assert-min-reduction 0.80` across 100 deterministic commits:

| Change Category | Commits | Full Test Suite (60 tests per commit) | Naive Filename Matcher (`mod_X.py -> test_mod_X.py`) | `ast-merge-gate` (AST, 1-hop helper, and exploit scan) |
|---|---:|---|---|---|
| Non-semantic edits (docs, comments, docstrings, whitespace) | 25 | 1,500 runs (`0/25` skipped) | 20 wasted runs (`5/25` skipped) | **`0` runs (`25/25` skipped, `100.0%`, `0` false blocks)** |
| Direct symbol regressions (`mod_00..mod_39`) | 45 | `45/45` (`100.0%`, 2,700 runs) | `45/45` (`100.0%`, 45 runs) | **`45/45` (`100.0%`, 45 runs)** |
| 1-hop test-helper regressions (`mod_40..59 -> helper_k -> test_flow_k`) | 20 | `20/20` (`100.0%`, 1,200 runs) | `0/20` (`0.0%`, `20` escaped, 0 runs) | **`20/20` (`100.0%`, 20 runs)** |
| Fake-green test-tampering exploits (verified exit `0` under `unittest`) | 7 | `0/7` (`0.0%`, 420 runs) | `0/7` (`0.0%`, 7 runs) | **`7/7` (`100.0%`, `0/93` false positives, 7 runs)** |
| Configuration and build full-suite triggers (`pyproject.toml`) | 3 | `3/3` (`100.0%`, 180 runs) | `0/3` (`0.0%`, 0 runs) | **`3/3` (`100.0%` fail-closed, 180 runs)** |

*Synthetic Git repository: 60 source modules, 20 helper modules, and 60 test files on Python 3.14.3 (`Darwin arm64`), totaling 6,000 possible full-suite test-file runs across 100 commits.*

Across all 100 commits, `ast-merge-gate` achieves a **`95.80%` test-run reduction** (`252` runs versus `6,000` full-suite runs) at **`2,317.32 ms`** total overhead (`23.17 ms` mean per commit: `256.41 ms` index and AST selection, `2,060.91 ms` Git-backed AST exploit scan, `0` LLM tokens). It skips all `25/25` non-semantic commits with `0` false blocks, catches **`45/45` (`100.0%`)** direct regressions and **`20/20` (`100.0%`)** 1-hop helper regressions (naive filename matching catches `0/20`), runs the full suite on **`3/3`** `pyproject.toml` changes, and blocks **`7/7` (`100.0%`)** fake-green exploits (`3` `sys.exit(0)` or `os._exit(0)` calls, `2` unconditional `def __eq__: return True` definitions, and `2` loosened `atol` tolerances from `1e-6` to `1e-1`) with **`0/93` false positives**.

**Scope boundary:** Static AST resolution covers direct symbol imports, intra-repo package `__init__.py` re-exports, directory-scoped `conftest.py` fixtures, and 1-hop test helpers. Pin deeper `>= 2`-hop indirect chains or dynamic `getattr` and registry dispatch with `always_run` or `full_suite_trigger_globs`.

### Real git history replay

Replayed across real consecutive `parent -> child` commits on `HEAD` using `git diff-tree` and `git cat-file --batch` without modifying the working tree. Reproduce on any Git checkout with `PYTHONPATH=src python3 benchmarks/bench_selection_recall.py --repo /path/to/repo`:

| Repository (Commit Range) | Commit Transitions | Test Files | Full-Suite Runs | `ast-merge-gate` Runs | Execution Reduction | Zero-Test Skips (`0` runs) | Strict-Subset Code Commits | Fail-Closed Full-Suite Commits |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| [`lusignan/eutectic`](https://github.com/lusignan/eutectic) (`788f748..5794162`, `37` commits) | 36 | 12 | 432 | **232** | **46.3%** | 11 | 13 | 12 (`12` config/trigger, `0` full-reach surprises) |
| [`lusignan/ast-merge-gate`](https://github.com/lusignan/ast-merge-gate) (`7de4c77..7190740`, `13` commits) | 12 | 5 | 60 | **34** | **43.3%** | 5 | 1 | 6 (`4` config/trigger, `2` full-reach) |

*Non-mutating commit-stream replay on Python 3.14.3 (`Darwin arm64`) counting selected test-file executions against full-suite runs (`transitions x test files`).*

On [`lusignan/eutectic`](https://github.com/lusignan/eutectic) (`37` commits, `36` transitions, `12` test files), import-scoped symbol propagation cuts test-file executions by **`46.3%`** (`232` versus `432`), skipping `11` non-semantic commits, running strict subsets on `13` code commits, and producing **`0` full-reach surprises**. On [`lusignan/ast-merge-gate`](https://github.com/lusignan/ast-merge-gate) (`13` commits, `12` transitions, `5` test files), replay cuts test-file executions by **`43.3%`** (`34` versus `60`) with `5` zero-test skips.

---

## Quickstart & hook setup

### 1. Install from source

```bash
git clone https://github.com/lusignan/ast-merge-gate.git && cd ast-merge-gate
pip install -e .   # zero external runtime dependencies

# Or run directly from source without installing
PYTHONPATH=src python3 -m ast_merge_gate --help
```

### 2. Common CLI commands

```bash
# 1. Preview selected tests and triggering reasons for a branch (no checkout mutation, no receipt)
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

### 3. Exit codes

| Exit Code | Status | Meaning |
|---|---|---|
| `0` | `PASS` / `LIST` | All selected tests passed (or `--list` succeeded). Writes an atomic `PASS` receipt on real runs. |
| `1` | `FAIL` | Test failure, subprocess timeout, newly introduced skip (`NEW SKIP`), AST test-integrity exploit (`TEST EXPLOIT`), `max_loc_delta` budget breach, expired `ruled_failing`, or missing `always_run` path. |
| `2` | `REFUSED` | Merge conflict, active repository driver process, available RAM below `min_free_ram_gb`, or invalid Command-Line Interface (CLI) / Git revision. |

### 4. Register the hook guard

Configure receipt enforcement for **Claude Code**, **Google Antigravity**, and **Gemini CLI** by enabling `enforce_hook_before_merge` in your target repository's `.agents/merge-gate.json` (or `[tool.ast-merge-gate]`):

```json
{
  "enforce_hook_before_merge": true
}
```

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
- **Google Antigravity:** Clone into `~/.gemini/config/plugins/ast-merge-gate`. Antigravity loads `plugin.json`, `hooks.json` (`PreToolUse` on `run_command|Bash`), `rules/AGENTS.md`, and `skills/safe-worktree-merge/SKILL.md` automatically.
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

`hooks/merge_gate_hook.py` imports `ast_merge_gate.adapters` and returns allow at once when `"merge"` is absent from the command string. Safe flags (`git merge --no-commit`, `--abort`, `--quit`, `--continue`, `--help`) pass through. Real `git merge <branch>` calls (including compound `cd ... && git merge` or `git -C ... merge` chains canonicalized via `posixpath.normpath`) are blocked until `.agents/state/merge_gate_receipt.json` carries `status == "PASS"` matching both `HEAD` and `<branch>^{commit}`. Gemini CLI receives `{}` on allow and `{"decision": "deny", "reason": "..."}` on deny.

---

## Configuration

Configure `ast-merge-gate` in `pyproject.toml` under `[tool.ast-merge-gate]`, in `.agents/merge-gate.json`, or in both (`.agents/merge-gate.json` overlays `pyproject.toml`). Linked Git worktrees inherit the main repository's configuration as a base layer. See [examples/merge-gate.example.json](examples/merge-gate.example.json).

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

### Configuration in `pyproject.toml` (Python 3.9+ compatible)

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

## Architecture & internals

### AST selection, test-tampering guards, and isolated trial merges

- **Import-scoped AST symbol diffing (`ScopedSymbolDiff`, `changed_symbols_detailed`):** Formatting, comment, and docstring edits select `0` tests. `changed_symbols_detailed()` partitions structural edits into `module_scoped_symbols` (module constants such as `REPO` or `HERE` and top-level functions such as `main` or `decide`), `class_and_method_symbols` (qualified `Class.method` and duck-typed `.method` calls), and `class_symbols`. Syntax errors fail closed to the full suite (`*`).
- **Scoped reverse test index and 1-hop helper graph:** Parses test files and `tests/` helpers into executable code references (`CodeReferences`, `extract_code_references`), ignoring comments, docstrings, and prose strings while resolving dynamic `monkeypatch.setattr`, `unittest.mock.patch`, `patch.object`, and `usefixtures` string targets (with a lexical scrubber fallback on `SyntaxError` test files). Module constants and top-level functions propagate strictly to tests that can reach the modified module directly or transitively across the intra-repo import graph, package `__init__.py` re-exports (`TYPE_CHECKING`-guarded imports skipped), 1-hop `tests/` helpers, directory-scoped `conftest.py` fixture and `autouse` scopes, and patch targets. Duck-typed class methods (`.method`) preserve attribute-call recall, and brand-new unimported modules skip unrelated tests.
- **Test-assertion tampering guard and LOC budget:** Enabled by default (`fail_on_test_exploits`, opt-out via `--no-exploit-check`), static AST diff analysis rejects newly introduced `sys.exit(0)`, `sys.exit()`, or `os._exit(0)` calls in test files, newly introduced `def __eq__` methods with unconditional `return True` in any `.py` file, and loosened numeric `atol` or `rtol` tolerances in modified test functions. Optional `max_loc_delta` (`--max-loc-delta N`) caps net non-blank, non-comment Python source LOC growth (`worktree` minus `HEAD`, crediting deleted files negatively).
- **Signal-shielded worktree trial merge and dead-PID reaping:** Creates a sibling detached worktree at `HEAD`, runs `git merge --no-ff --no-commit <branch>`, and symlinks git-ignored data caches and `.venv` (excluding `.git`, `.agents/state`, and caches). Runs each selected test file in its own subprocess (`pytest` or stdlib `unittest`) with `worktree/src` shadowing editable installs, tracks peak resident set size (RSS), enforces time-bounded `ruled_failing` exemptions, checks `HEAD` on demand to fail closed on any `NEW SKIP`, and supports `--discount-base-failures`. Teardown shields `SIGINT` and `SIGTERM` with `SIG_IGN` across child `git` processes (`start_new_session=True`) and runs symlink-and-junction-first `_unlink_all_links_in_tree()` before worktree removal. At startup, `reap_stale_worktrees()` inspects `.owner_pid` markers (via `os.kill(pid, 0)` on POSIX and Win32 `OpenProcess` + `STILL_ACTIVE` checks on Windows) and reaps orphaned worktrees left by dead process IDs (PIDs) without traversing main-checkout symlink targets.
- **Atomic PASS receipt and merge-hook guard:** Writes an atomic `merge_gate_receipt.json` bound to `(head_sha, branch_sha, diff_sha256)`. With `"enforce_hook_before_merge": true`, **Claude Code**, **Google Antigravity**, and **Gemini CLI** block `git merge <branch>` until a matching `PASS` receipt exists.

### CI/CD, receipts, and MCP interoperability

- **Containerized CI/CD ready:** Pure Python 3.9+ standard library (`dependencies = []`, `mypy --strict` across `9` source modules) runs identically on local hosts and ephemeral GitHub Actions, Azure DevOps, or Docker Continuous Integration and Continuous Delivery (CI/CD) runners via `ast-merge-gate <branch> --list --json` and `ast-merge-gate <branch> --json`.
- **Structured receipts and fast hook dispatch:** Emits deterministic JSON selection plans and atomic `merge_gate_receipt.json` files (`head_sha`, `branch_sha`, `diff_sha256`, selected files, exploit findings, peak RSS). Runs alongside Model Context Protocol (MCP) tool servers standalone via `hooks/merge_gate_hook.py` or in-process inside [`eutectic/hooks/suite_dispatch.py`](https://github.com/lusignan/eutectic/blob/main/hooks/suite_dispatch.py).

### Development & verification

```bash
# Compile all Python modules
python3 -m compileall -q src hooks benchmarks tests

# Run zero-dependency unittest suite
PYTHONPATH=src python3 -m unittest discover -s tests -v

# Run synthetic 200-module / 300-test latency benchmark with p50/p99 gates
PYTHONPATH=src python3 benchmarks/bench_merge_gate.py --assert-p50-ms 25.0 --assert-p99-ms 100.0

# Run per-category fault/exploit matrix and real git-history replay benchmark
PYTHONPATH=src python3 benchmarks/bench_selection_recall.py --assert-recall 1.0 --assert-exploit-recall 1.0 --assert-min-reduction 0.80
# Replay any external git checkout without mutating its working tree:
PYTHONPATH=src python3 benchmarks/bench_selection_recall.py --repo /path/to/repo --max-commits 50

# Optional dev checks (ruff + mypy --strict + pytest)
ruff check src tests benchmarks hooks
mypy --strict src benchmarks
pytest -q
```

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for full algorithmic details, [rules/AGENTS.md](rules/AGENTS.md) for agent policy guidance, and [skills/safe-worktree-merge/SKILL.md](skills/safe-worktree-merge/SKILL.md) for the step-by-step merge workflow skill.

---

## Composable control-plane suite ([`github.com/lusignan`](https://github.com/lusignan))

| Package | Lifecycle Boundary | What It Enforces (`0` LLM Tokens) | Source Size and Tests | Median Latency (p50) |
|---|---|---|---|---|
| [`eutectic`](https://github.com/lusignan/eutectic) (`v0.4.2`) | `PreToolUse` / `PostToolUse` / `BeforeTool` | Configurable multi-model routing, prompt-cache preservation, monotonic Turn-1 delta worker horizons, `16 MiB` C11 daemon transport with fallback, read/test sandboxes, isolated AST diff audits, and JSONL replay | `27,053` LOC, `18` modules, `227` tests | `0.292 ms` warm router / `2.455 ms` 5-stage C-shim CLI |
| **[`ast-merge-gate`](https://github.com/lusignan/ast-merge-gate)** (`v0.2.1`) | `PreToolUse` / `BeforeTool` / Merge CLI | Import-scoped AST symbol diffing, 1-hop reverse test selection, test-tampering guard, and signal-shielded `git worktree` trial merges | `10,347` LOC, `9` modules, `57` tests | `2.227 ms` warm 3-module p50 |
| [`epistemic-hooks`](https://github.com/lusignan/epistemic-hooks) (`v0.3.2`) | `PreToolUse` / `PostToolUse` / `Stop` / CI | Holdout-directory locks, `git reset`-proof multi-trial hurdles with executed-entrypoint recording and delta `brief_hashes` compaction, stdout numeric and citation provenance checks, and 15-check Git eval auditing | `20,871` LOC, `15` modules, `122` tests | `0.627 ms` warm p50 |
| [`execution-governor`](https://github.com/lusignan/execution-governor) (`v0.2.3`) | `UserPromptSubmit` / `PreToolUse` / `Stop` | Cross-repo `fcntl`/`msvcrt` CPU/RAM lease broker, live RSS watchdog, SHA-256 preflight gate, AST outcome-sweep and cross-worker unedited probe breakers, trial/discard stall breaker, and worktree port isolation | `12,360` LOC, `9` modules, `72` tests | `0.404 ms` warm p50 |
| [`git-ledger-rotate`](https://github.com/lusignan/git-ledger-rotate) (`v0.2.1`) | `PreToolUse` / `BeforeTool` / `pre-commit` | Lossless `merge=union` ledger rotation preserving unmerged branch anchors, path-safe manifest checks, and SHA-256 frozen-shard seals | `7,695` LOC, `10` modules, `33` tests | `2.766 ms` verify p50 |
| **Suite total (5 packages)** | End-to-end hook and CLI control plane | Zero-dependency Python standard-library enforcement across Claude Code, Google Antigravity, Gemini CLI | **`78,326` LOC, `61` modules, `511` tests** | Sub-3 ms warm hook and gate latency |

*Suite counts reflect canonical `src/` Python lines of code (`eutectic` also ships `+530` LOC in `11` `src/model_router/` compatibility shim files), module counts, unit test counts, and median latencies measured on Python 3.14.3 (`Darwin arm64`).*

---

## License

MIT License. Copyright © 2026 Zac de Lusignan. See [LICENSE](LICENSE).
