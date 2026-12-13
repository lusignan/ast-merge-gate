"""Zero-dependency AST-scoped test selector and ephemeral git worktree merge gate."""
from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .adapters import (
        GuardDecision as GuardDecision,
    )
    from .adapters import (
        detect_harness as detect_harness,
    )
    from .adapters import (
        evaluate_hook_payload as evaluate_hook_payload,
    )
    from .adapters import (
        evaluate_shell_command as evaluate_shell_command,
    )
    from .adapters import (
        format_hook_response as format_hook_response,
    )
    from .adapters import (
        split_compound_shell_commands as split_compound_shell_commands,
    )
    from .ast_diff import (
        ScopedSymbolDiff as ScopedSymbolDiff,
    )
    from .ast_diff import (
        changed_symbols as changed_symbols,
    )
    from .ast_diff import (
        changed_symbols_detailed as changed_symbols_detailed,
    )
    from .ast_diff import (
        check_loc_delta_budget as check_loc_delta_budget,
    )
    from .ast_diff import (
        detect_test_integrity_exploits as detect_test_integrity_exploits,
    )
    from .ast_diff import (
        extract_units as extract_units,
    )
    from .ast_diff import (
        has_semantic_ast_change as has_semantic_ast_change,
    )
    from .ast_diff import (
        module_stem_for_path as module_stem_for_path,
    )
    from .cli import (
        main as main,
    )
    from .cli import (
        run_gate as run_gate,
    )
    from .config import (
        DEFAULT_FULL_SUITE_TRIGGER_GLOBS as DEFAULT_FULL_SUITE_TRIGGER_GLOBS,
    )
    from .config import (
        DEFAULT_IGNORE_SYMLINK_EXCLUDES as DEFAULT_IGNORE_SYMLINK_EXCLUDES,
    )
    from .config import (
        DEFAULT_SOURCE_GLOBS as DEFAULT_SOURCE_GLOBS,
    )
    from .config import (
        DEFAULT_TEST_ENV as DEFAULT_TEST_ENV,
    )
    from .config import (
        DEFAULT_TEST_GLOBS as DEFAULT_TEST_GLOBS,
    )
    from .config import (
        MergeGateConfig as MergeGateConfig,
    )
    from .config import (
        RuledFailingEntry as RuledFailingEntry,
    )
    from .config import (
        compile_glob as compile_glob,
    )
    from .config import (
        is_contained_relative_posix as is_contained_relative_posix,
    )
    from .config import (
        is_source_file as is_source_file,
    )
    from .config import (
        load_config as load_config,
    )
    from .config import (
        matches_any_glob as matches_any_glob,
    )
    from .config import (
        normalize_posix_rel as normalize_posix_rel,
    )
    from .config import (
        parse_pyproject_toml_fallback as parse_pyproject_toml_fallback,
    )
    from .config import (
        resolve_contained_path as resolve_contained_path,
    )
    from .runner import (
        GateRunReport as GateRunReport,
    )
    from .runner import (
        TestFileResult as TestFileResult,
    )
    from .runner import (
        available_ram_gb as available_ram_gb,
    )
    from .runner import (
        baseline_compare as baseline_compare,
    )
    from .runner import (
        build_test_env as build_test_env,
    )
    from .runner import (
        check_active_drivers as check_active_drivers,
    )
    from .runner import (
        detect_new_skips as detect_new_skips,
    )
    from .runner import (
        discover_python_executable as discover_python_executable,
    )
    from .runner import (
        evaluate_ruled_failing as evaluate_ruled_failing,
    )
    from .runner import (
        execute_test_plan as execute_test_plan,
    )
    from .runner import (
        has_pytest as has_pytest,
    )
    from .runner import (
        run_single_test_file as run_single_test_file,
    )
    from .runner import (
        write_merge_receipt as write_merge_receipt,
    )
    from .selector import (
        CodeReferences as CodeReferences,
    )
    from .selector import (
        SelectionPlan as SelectionPlan,
    )
    from .selector import (
        SelectorIndex as SelectorIndex,
    )
    from .selector import (
        extract_code_references as extract_code_references,
    )
    from .selector import (
        select_tests_for_changes as select_tests_for_changes,
    )
    from .selector import (
        select_tests_from_symbols as select_tests_from_symbols,
    )
    from .worktree import (
        MergeConflictError as MergeConflictError,
    )
    from .worktree import (
        WorktreeContext as WorktreeContext,
    )
    from .worktree import (
        WorktreeError as WorktreeError,
    )
    from .worktree import (
        collect_file_diffs as collect_file_diffs,
    )
    from .worktree import (
        compute_diff_sha256 as compute_diff_sha256,
    )
    from .worktree import (
        ephemeral_worktree as ephemeral_worktree,
    )
    from .worktree import (
        link_ignored_paths as link_ignored_paths,
    )
    from .worktree import (
        list_changed_files as list_changed_files,
    )
    from .worktree import (
        read_git_blob as read_git_blob,
    )
    from .worktree import (
        reap_stale_worktrees as reap_stale_worktrees,
    )
    from .worktree import (
        resolve_commit_sha as resolve_commit_sha,
    )
    from .worktree import (
        resolve_repo_root as resolve_repo_root,
    )
    from .worktree import (
        run_git as run_git,
    )
    from .worktree import (
        unlink_linked_paths as unlink_linked_paths,
    )

__version__ = "0.2.1"

_EXPORTS: dict[str, str] = {
    "GuardDecision": "adapters",
    "detect_harness": "adapters",
    "evaluate_hook_payload": "adapters",
    "evaluate_shell_command": "adapters",
    "format_hook_response": "adapters",
    "split_compound_shell_commands": "adapters",
    "ScopedSymbolDiff": "ast_diff",
    "changed_symbols": "ast_diff",
    "changed_symbols_detailed": "ast_diff",
    "check_loc_delta_budget": "ast_diff",
    "detect_test_integrity_exploits": "ast_diff",
    "extract_units": "ast_diff",
    "has_semantic_ast_change": "ast_diff",
    "module_stem_for_path": "ast_diff",
    "main": "cli",
    "run_gate": "cli",
    "DEFAULT_FULL_SUITE_TRIGGER_GLOBS": "config",
    "DEFAULT_IGNORE_SYMLINK_EXCLUDES": "config",
    "DEFAULT_SOURCE_GLOBS": "config",
    "DEFAULT_TEST_ENV": "config",
    "DEFAULT_TEST_GLOBS": "config",
    "MergeGateConfig": "config",
    "RuledFailingEntry": "config",
    "compile_glob": "config",
    "is_contained_relative_posix": "config",
    "is_source_file": "config",
    "load_config": "config",
    "matches_any_glob": "config",
    "normalize_posix_rel": "config",
    "parse_pyproject_toml_fallback": "config",
    "resolve_contained_path": "config",
    "GateRunReport": "runner",
    "TestFileResult": "runner",
    "available_ram_gb": "runner",
    "baseline_compare": "runner",
    "build_test_env": "runner",
    "check_active_drivers": "runner",
    "detect_new_skips": "runner",
    "discover_python_executable": "runner",
    "evaluate_ruled_failing": "runner",
    "execute_test_plan": "runner",
    "has_pytest": "runner",
    "run_single_test_file": "runner",
    "write_merge_receipt": "runner",
    "CodeReferences": "selector",
    "SelectionPlan": "selector",
    "SelectorIndex": "selector",
    "extract_code_references": "selector",
    "select_tests_for_changes": "selector",
    "select_tests_from_symbols": "selector",
    "MergeConflictError": "worktree",
    "WorktreeContext": "worktree",
    "WorktreeError": "worktree",
    "collect_file_diffs": "worktree",
    "compute_diff_sha256": "worktree",
    "ephemeral_worktree": "worktree",
    "link_ignored_paths": "worktree",
    "list_changed_files": "worktree",
    "read_git_blob": "worktree",
    "reap_stale_worktrees": "worktree",
    "resolve_commit_sha": "worktree",
    "resolve_repo_root": "worktree",
    "run_git": "worktree",
    "unlink_linked_paths": "worktree",
}

__all__ = [
    "DEFAULT_FULL_SUITE_TRIGGER_GLOBS",
    "DEFAULT_IGNORE_SYMLINK_EXCLUDES",
    "DEFAULT_SOURCE_GLOBS",
    "DEFAULT_TEST_ENV",
    "DEFAULT_TEST_GLOBS",
    "CodeReferences",
    "GateRunReport",
    "GuardDecision",
    "MergeConflictError",
    "MergeGateConfig",
    "RuledFailingEntry",
    "ScopedSymbolDiff",
    "SelectionPlan",
    "SelectorIndex",
    "TestFileResult",
    "WorktreeContext",
    "WorktreeError",
    "__version__",
    "available_ram_gb",
    "baseline_compare",
    "build_test_env",
    "changed_symbols",
    "changed_symbols_detailed",
    "check_active_drivers",
    "check_loc_delta_budget",
    "collect_file_diffs",
    "compile_glob",
    "compute_diff_sha256",
    "detect_harness",
    "detect_new_skips",
    "detect_test_integrity_exploits",
    "discover_python_executable",
    "ephemeral_worktree",
    "evaluate_hook_payload",
    "evaluate_ruled_failing",
    "evaluate_shell_command",
    "execute_test_plan",
    "extract_code_references",
    "extract_units",
    "format_hook_response",
    "has_pytest",
    "has_semantic_ast_change",
    "is_contained_relative_posix",
    "is_source_file",
    "link_ignored_paths",
    "list_changed_files",
    "load_config",
    "main",
    "matches_any_glob",
    "module_stem_for_path",
    "normalize_posix_rel",
    "parse_pyproject_toml_fallback",
    "read_git_blob",
    "reap_stale_worktrees",
    "resolve_commit_sha",
    "resolve_contained_path",
    "resolve_repo_root",
    "run_gate",
    "run_git",
    "run_single_test_file",
    "select_tests_for_changes",
    "select_tests_from_symbols",
    "split_compound_shell_commands",
    "unlink_linked_paths",
    "write_merge_receipt",
]


def __getattr__(name: str) -> Any:
    mod_name = _EXPORTS.get(name)
    if mod_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module = importlib.import_module(f".{mod_name}", __name__)
    value = getattr(module, name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
