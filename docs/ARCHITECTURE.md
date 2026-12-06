# AST Merge Gate Architecture

This document details the internal design, data flow, failure modes, and invariants of `ast-merge-gate` (`v0.2.0`). All runtime modules use the Python 3.9+ standard library exclusively (`dependencies = []`).

## End-to-End Execution Pipeline

```mermaid
flowchart LR
    A["CLI / run_gate"] --> B["Preflight Safety<br/>(drivers + RAM)"]
    B --> C["Ephemeral Detached<br/>Worktree + Trial Merge"]
    C --> D["git diff --no-renames<br/>+ Link Ignored Caches"]
    D --> E["AST Canonicalizer<br/>(ast_diff.py)"]
    E --> F["Single-Pass Reverse Index<br/>& 1-Hop Helper Graph"]
    F --> G["Isolated Per-File Subprocess<br/>Runner (pytest / unittest)"]
    G --> H["Ruled-Failing, New-Skip,<br/>Test-Integrity & LOC Gate"]
    H --> I["Unlink Symlinks &<br/>Remove/Prune Worktree"]
    I --> J["Atomic PASS Receipt<br/>(merge_gate_receipt.json)"]
    J -.-> K["Optional PreToolUse/BeforeTool Guard<br/>(Antigravity / Claude Code / Gemini CLI)"]
```

## Module Responsibilities

### 1. Configuration & Globstar Engine (`src/ast_merge_gate/config.py`)

- **Strict POSIX Globstar Compilation:** `compile_glob()` translates POSIX globs into anchored regular expressions rather than calling `fnmatch.fnmatch` or `PurePosixPath.match` (which fail to match zero-depth paths like `tests/test_foo.py` against `tests/**/test_*.py`). Specifically:
  - Leading `**/` compiles to `(?:.+/)?`
  - Interior `/**/` compiles to `(?:/|/.+/)`
  - Trailing `/**` compiles to `(?:/.*)?`
  - `*` compiles to `[^/]*` and `?` compiles to `[^/]`
- **Flat-Layout Auto-Detection:** When `source_globs` is not explicitly configured and `src/` does not exist in `repo_root`, `is_source_file()` treats non-test `**/*.py` files outside `tests/` as source modules so flat-layout repositories never suffer silent false negatives.
- **Layered Loading Without Upward Directory Traversal:** `load_config(repo_root)` never walks parent directories above `repo_root`. When `repo_root/.git` is a linked git worktree pointer file, it calls `git rev-parse --git-common-dir` to inherit the main checkout's `pyproject.toml` (`[tool.ast-merge-gate]`) and `.agents/merge-gate.json` as base layers before overlaying worktree-local files.
- **Python 3.9/3.10 Stdlib TOML Fallback:** On Python 3.11+, `pyproject.toml` is parsed with `tomllib`. On Python 3.9 and 3.10, `parse_pyproject_toml_fallback()` parses nested and quoted table headers (such as `[tool.ast-merge-gate.ruled_failing."tests/test_legacy.py::test_known_issue"]`), multi-line arrays, inline tables, comments, strings, numbers, and booleans using pure Python.
- **Test-Integrity & Simplicity Controls:** `MergeGateConfig` supports `fail_on_test_exploits: bool = True` (overridable via `--no-exploit-check`) and `max_loc_delta: int | None = None` (overridable via `--max-loc-delta N`), loaded cleanly across both `[tool.ast-merge-gate]` and `.agents/merge-gate.json`.

### 2. Comment- & Docstring-Invariant AST Differ & Integrity Checks (`src/ast_merge_gate/ast_diff.py`)

- **Canonicalization:** `_strip_docstrings()` walks every `Module`, `ClassDef`, `FunctionDef`, and `AsyncFunctionDef` before calling `ast.dump(..., include_attributes=False)`. Leading string-constant expression statements are removed; if a docstring was the sole statement in a class or function body, it is replaced with `ast.Pass()` so stub changes (`pass` <-> `"""doc"""`) produce identical digests.
- **Granular Symbol Emission:**
  - **Functions & Methods:** Top-level and nested functions emit bare names. Methods inside a class chain (`ClassA` or `Outer.Inner`) emit qualified `ClassChain.method`, plus bare `method` for non-dunder methods. Multiple definitions sharing a key within a file concatenate digests deterministically.
  - **Classes & Constructor Dunders:** Each `ClassDef` hashes its name, bases, keywords, decorators, type parameters, non-method class body statements, nested class names, and dunder methods (`__init__`, `__new__`, `__post_init__`, `__call__`, etc.). Editing a regular method `MyClass.compute` emits only `compute` and `MyClass.compute`, whereas modifying `MyClass.__init__`, class attributes, decorators, or base classes emits `MyClass` (and `MyClass.__init__`) without broadcasting bare `__init__` across unrelated classes.
  - **Module-Level Constants:** Top-level `Assign` and `AnnAssign` targets with `len(name) >= 4` emit both `name` and `<module_stem>.name`. Short uppercase constants (`len(name) < 4`, at least one alphabetic character, `name == name.upper()`) emit only `<module_stem>.name` to prevent noise on short variable names.
- **Fail-Closed Parsing & Deletions:** Any `SyntaxError` or `ValueError` in either the old or new source returns `{"*"}` to trigger full-suite selection. Deleted symbols appear in `old_units` and are absent in `new_units`, guaranteeing old symbol callers are selected. Deleting an entire file whose `module_stem` has length `>= 4` also emits `module_stem`.
- **Anti-Goodhart Test-Integrity Gate (`detect_test_integrity_exploits()`):** Compares AST structures in `worktree_dir` against `HEAD` blobs for changed files and fails closed on three exploit classes:
  1. Newly introduced `sys.exit(0)`, `sys.exit()`, or `os._exit(0)` calls (including aliased imports) in changed or added test files (`tests/**`, `test_*.py`, `*_test.py`, `conftest.py`).
  2. Newly introduced `def __eq__` methods in any changed or added `.py` file whose body (ignoring docstrings) is a single unconditional `ast.Return(Constant(True))`.
  3. Increased numeric literal `atol` or `rtol` keyword arguments inside any modified `test_*` function compared against the same function on `HEAD` (using multiset cancellation so tightened or reordered tolerances never false-positive).
- **Simplicity Criterion LOC Budget (`check_loc_delta_budget()`):** Computes net non-blank, non-comment Python source LOC (`worktree` minus `HEAD`, crediting deleted source files negatively while excluding test files so adding test coverage is never penalized) and fails when `net_delta > max_loc_delta`.

### 3. Comment- & Docstring-Free AST Reverse Index & 1-Hop Helper Resolver (`src/ast_merge_gate/selector.py`)

To guarantee sub-25 ms p50 warm selection latency across 200-module / 300-test repositories without false-positive selections from prose comments, docstrings, or assertion messages:

1. **AST Code-Only Test File Indexing (`extract_code_references` -> `CodeReferences`):** Each test file matching `test_globs` is read once and parsed with `ast.parse` into an iterative walker that discards comments and ordinary string literals (`ast.Constant(value=str)`) while recording only executable code references:
   - `idents` (`>= 4` chars): `ast.Name` identifiers, `ast.arg` parameter/fixture names (with annotations walked), `ast.Attribute` attribute segments, non-`test_*` function/class definition names (catching subclass overrides without `test_*` noise), and import module/symbol/alias segments.
   - `short_calls` (`1..3` chars): `ast.Call` invocations targeting `ast.Attribute` (`.sym(`), preventing false fan-out on short local variables (`id`, `min`, `max`, `key`) or prose `.fit(` text inside docstrings.
   - `dotted`: every contiguous sub-slice of length `>= 2` from pure `Name(.Attribute)+` chains (for example, `Outer.Inner.method` emits `Outer.Inner`, `Inner.method`, and `Outer.Inner.method`) and `Import`/`ImportFrom` module-symbol chains, enabling direct O(1) dictionary lookups in `dotted_to_tests` without retaining raw test file text in memory.
   - Dynamic patch/attribute targets: string-constant arguments are inspected exclusively on reflection and patching call shapes (`*.setattr`, `*.delattr`, bare `setattr`/`getattr`/`hasattr`/`delattr`, `patch` / `*.patch`, `*.patch.object`, and `usefixtures` / `*.usefixtures`) so `monkeypatch.setattr(hooks, "stop", ...)`, `monkeypatch.setattr("pkg.hooks.cover", ...)`, `mock.patch("pkg.hooks.stop")`, and `patch.object(Runner, "fit", ...)` remain accurately indexed while replacement string values and assertion messages are ignored.
   - `SyntaxError` Fallback: if a test file cannot be parsed with `ast.parse`, a deterministic character-level Python lexical scrubber (`_strip_comments_and_strings_preserving_targets`) strips `#` comments and single/double/triple-quoted string literals (handling escape sequences and `r`/`f`/`b`/`u`/`rf`/`fr` prefixes) while preserving dynamic patch/attribute target strings, then runs token, dotted-chain, short-call, and import extraction on the stripped code.
2. **1-Hop Helper Graph:** Non-test Python modules under `tests/` (such as `tests/helpers.py`, `tests/conftest.py`, or `tests/fixtures/*.py`) are parsed once with `ast.parse`. Each top-level function, class, assignment, or module-level statement runs `_extract_from_ast(stmt)` directly so comments and docstrings inside helpers or `conftest.py` never cause false-positive 1-hop fan-out. When a changed source symbol hits a helper target `(helper_sym, helper_mods)`, every test referencing `helper_sym` (obeying the same `<4` / `>=4` boundary rule) or importing `helper_mods` is selected with the original source symbol attributed as its reason.
3. **Fail-Closed Triggers:** Broken helper syntax, modifications matching `full_suite_trigger_globs`, or missing `always_run` paths trigger full-suite selection (`*`). Missing `always_run` paths are additionally preserved in `SelectionPlan.missing_always_run` so the runner fails closed with exit code `1`.

### 4. Ephemeral Detached Worktree & Safe Symlink Teardown (`src/ast_merge_gate/worktree.py`)

- **Zero Main-Checkout Mutation:** `ephemeral_worktree()` creates a sibling temporary directory (`.<repo>-merge-gate-<rand>/wt`), detaches a worktree at `HEAD`, and executes `git merge --no-ff --no-commit <branch>`. Any conflict or merge error captures unmerged paths (`git diff --name-only --diff-filter=U`), cleans up immediately, and exits with code `2`.
- **Rename-Safe Diffs:** All diffs pass `--no-renames` so moved or renamed modules emit both deleted old paths and added new paths, ensuring stale callers of the previous module or symbol names are caught.
- **Ignored Cache Linking:** `link_ignored_paths()` inspects `git ls-files --others --ignored --exclude-standard --directory`, filters out `ignore_symlink_excludes` (exact path, prefix, or single-segment match), and symlinks large ignored data/cache directories plus `.venv` into the trial worktree (with NTFS junction / hardlink fallbacks on unprivileged Windows).
- **Ordered Teardown:** On exit or `SIGINT`/`SIGTERM` (when on the main thread), teardown **first** unlinks every recorded symlink/junction before invoking `git worktree remove --force`, `shutil.rmtree`, and `git worktree prune`, making it impossible for cleanup to delete files inside the main checkout's ignored data directories or `.venv`.

### 5. Isolated Subprocess Runner, Skip Guard, & Atomic Receipt (`src/ast_merge_gate/runner.py`)

- **Preflight Safety (`exit 2`, skipped on `--list`):**
  - `check_active_drivers()` scans `ps -axww` for processes matching `active_driver_patterns` whose command line or working directory (`/proc/<pid>/cwd` on Linux, `lsof` on macOS) belongs to `repo_root`, while ignoring `ast-merge-gate` itself.
  - `available_ram_gb()` measures available RAM via `vm_stat` (macOS), `/proc/meminfo` (Linux), or `GlobalMemoryStatusEx` (Windows) and refuses execution below `min_free_ram_gb`.
- **Per-File Subprocess Isolation:** Each selected test file runs in its own Python subprocess (optionally parallelized via `--jobs N` / `max_parallel_files`) with `work_dir/src` and `work_dir` prepended to `PYTHONPATH` so trial-merge code strictly shadows any editable `.pth` install in `.venv`. On macOS and Linux, `/usr/bin/time` (`-l` / `-v`) records peak RSS in MiB and strips timing noise from stderr.
- **`pytest` & Zero-Dependency `unittest` Parity:** When `pytest` is importable in the target interpreter, tests run with `--junitxml` and `-p no:cacheprovider` for exact node-ID classification (`passed`, `failed`, `errors`, `skipped`). When `pytest` is absent, tests run via `python -m unittest -v`, parsing Python 3.9-3.14 verbose output formats and automatically invoking a stdlib plain-function runner if a file contains top-level `def test_*()` functions without `unittest.TestCase` subclasses.
- **Fail-Closed Skip Regression Guard & Optional `discount_base_failures`:** If `fail_on_new_skips` is enabled and any test file reports skipped tests, or if `discount_base_failures` (`--discount-base-failures`, default `false`) is explicitly enabled and unexempted `FAILED: <node_id>` items exist, `execute_test_plan()` opens at most one shared detached `HEAD` (or `--since <rev>`) baseline worktree with a shared per-file `TestFileResult` cache across `baseline_compare()` and `detect_new_skips()` so no baseline file runs twice. Any skipped node not identically skipped on baseline fails the gate (`NEW SKIP: <node_id>`). Under `discount_base_failures`, only `FAILED: <node_id>` entries whose exact node ID (or collection/import error) also fails or errors on baseline are moved to `discounted_failures` (`DISCOUNTED BASE FAILURE: <node_id> (pre-existing on <ref>)`); timeouts, new skips, expired `ruled_failing` entries, missing `always_run` paths, and newly added test files always fail closed.
- **Expiring `ruled_failing` Policy:** Known failures require a non-empty `reason` and future or current UTC `expires_on` (`YYYY-MM-DD`). Expired entries fail with `EXPIRED RULED_FAILING`; newly passing entries emit `STALE RULED_FAILING` notices.
- **Test-Integrity & LOC Budget Integration:** `execute_test_plan()` invokes `detect_test_integrity_exploits()` (when `fail_on_test_exploits` is enabled) and `check_loc_delta_budget()` (when `max_loc_delta` is set) against the active trial worktree and baseline ref. Violations always fail closed (`exit 1`, `MERGE GATE FAILED`), populate `failures`, `test_exploits`, and `loc_delta_violation` in `GateRunReport`, cannot be discounted by `discount_base_failures`, and prevent writing a `PASS` receipt.
- **Atomic PASS Receipt:** Only when real test execution exits `0` (never on `--list`) is `.agents/state/merge_gate_receipt.json` written via `NamedTemporaryFile` + `fsync` + `os.replace`.

### 6. Cross-Harness `PreToolUse` / `BeforeTool` Guard (`src/ast_merge_gate/adapters.py`)

- Detects Gemini CLI (`BeforeTool`, `AfterTool`, `BeforeToolSelection` checked ahead of generic `tool_name`), Google Antigravity (`hookEventName` / `toolCall.args.CommandLine`), and Claude Code (`hook_event_name` / `tool_input.command`) payloads.
- Formats native wire responses per harness: Gemini CLI returns `{}` on allow and `{"decision": "deny", "reason": ...}` on deny; Claude Code returns `{}` on allow and `hookSpecificOutput.permissionDecision = "deny"` on deny; Antigravity returns `{"decision": "allow"}` or `{"decision": "deny", "reason": ...}`.
- Canonicalizes working directories, `cd` / `git -C` directory transitions, and receipt paths lexically via `posixpath.normpath`.
- Uses PEP 562 lazy package exports in `ast_merge_gate/__init__.py` and lazy `.config` / `.worktree` imports inside `adapters.py` so `hooks/merge_gate_hook.py` imports only `adapters`, and `evaluate_hook_payload()` short-circuits immediately when `"merge"` is absent from the command string.
- Splits compound shell chains (`&&`, `||`, `;`, newlines) outside quotes, tracks `cd <dir>` and `git -C <dir>` directory transitions, and inspects `git merge` invocations lacking safe non-committing flags (`--no-commit`, `--abort`, `--quit`, `--continue`, `-h`, `--help`).
- When `enforce_hook_before_merge` is `true` in the target repository, verifies that the receipt exists with `status == "PASS"` and exact `head_sha` and `branch_sha` matches before returning allow; otherwise denies with the native wire format for the active harness.
