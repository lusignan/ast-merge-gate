"""Command-line interface and orchestration entrypoint for ast-merge-gate."""
from __future__ import annotations

import argparse
import dataclasses
import json
import time
from collections.abc import Sequence
from pathlib import Path

from .config import MergeGateConfig, load_config
from .runner import (
    GateRunReport,
    TestFileResult,
    available_ram_gb,
    check_active_drivers,
    execute_test_plan,
    write_merge_receipt,
)
from .selector import SelectionPlan, select_tests_for_changes
from .worktree import (
    MergeConflictError,
    WorktreeError,
    collect_file_diffs,
    compute_diff_sha256,
    ephemeral_worktree,
    list_changed_files,
    read_git_blob,
    reap_stale_worktrees,
    resolve_commit_sha,
    resolve_repo_root,
    run_git,
)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ast-merge-gate",
        description=(
            "Zero-dependency AST-scoped test selector and ephemeral git worktree merge gate "
            "for Python repositories."
        ),
    )
    parser.add_argument(
        "branch",
        nargs="?",
        default=None,
        help="Git branch or commit ref to trial-merge against HEAD.",
    )
    parser.add_argument(
        "--since",
        dest="since_rev",
        default=None,
        help="Run against current working tree changes since <rev> instead of trial-merging a branch.",
    )
    parser.add_argument(
        "--in-place",
        action="store_true",
        help="Inspect or test an already-staged in-place merge in the current checkout without creating a worktree.",
    )
    parser.add_argument(
        "--list",
        dest="list_only",
        action="store_true",
        help="List selected tests and triggering reasons without executing tests or writing a receipt.",
    )
    parser.add_argument(
        "--jobs",
        type=int,
        default=None,
        help="Maximum number of isolated test file subprocesses to run in parallel.",
    )
    parser.add_argument(
        "--discount-base-failures",
        action="store_true",
        default=False,
        help="Discount unexempted test failures that already fail identically on the baseline ref.",
    )
    parser.add_argument(
        "--max-loc-delta",
        type=int,
        default=None,
        metavar="N",
        help="Fail the gate if net non-blank, non-comment Python source LOC delta exceeds N.",
    )
    parser.add_argument(
        "--no-exploit-check",
        action="store_true",
        default=False,
        help="Disable AST-based test-integrity exploit checks for this run.",
    )
    parser.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )
    parser.add_argument(
        "--cwd",
        default=None,
        help="Working directory inside the target git repository (defaults to current directory).",
    )
    return parser


def _check_preflight_safety(repo_root: Path, cfg: MergeGateConfig) -> str | None:
    drivers = check_active_drivers(repo_root, cfg.active_driver_patterns)
    if drivers:
        joined = "; ".join(drivers[:5])
        return f"Refused: active driver process(es) detected in repository: {joined}"
    avail_gb = available_ram_gb()
    if avail_gb < cfg.min_free_ram_gb:
        return (
            f"Refused: available RAM {avail_gb:.2f} GiB is below configured "
            f"min_free_ram_gb ({cfg.min_free_ram_gb:.2f} GiB)."
        )
    return None


def _collect_two_rev_diffs(
    repo_root: Path,
    base_ref: str,
    target_ref: str,
) -> dict[str, tuple[str | None, str | None]]:
    proc = run_git(repo_root, "diff", "--no-renames", "--name-only", base_ref, target_ref, check=True)
    diffs: dict[str, tuple[str | None, str | None]] = {}
    for line in proc.stdout.splitlines():
        rel = line.strip()
        if not rel:
            continue
        diffs[rel] = (
            read_git_blob(repo_root, base_ref, rel),
            read_git_blob(repo_root, target_ref, rel),
        )
    return diffs


def _extract_integrity_violations(
    failures: Sequence[str],
) -> tuple[tuple[str, ...], str | None]:
    exploits = tuple(item for item in failures if item.startswith("TEST EXPLOIT"))
    loc_err = next(
        (item for item in failures if item.startswith("LOC DELTA BUDGET EXCEEDED:")),
        None,
    )
    return exploits, loc_err


def _enforce_zero_test_fail_closed(
    plan: SelectionPlan,
    results: Sequence[TestFileResult],
    failures: list[str],
) -> None:
    """Fail closed if semantic AST source changes executed zero non-skipped tests, blocking any PASS receipt."""
    if not plan.has_semantic_source_changes:
        return
    total_executed = sum(len(r.passed) + len(r.failed) for r in results)
    total_skipped = sum(len(r.skipped) for r in results)
    if (not results or total_executed == 0) and not any(
        item.startswith("ZERO TESTS EXECUTED:") for item in failures
    ):
        if total_skipped > 0:
            failures.append(
                f"ZERO TESTS EXECUTED: semantic AST source changes detected but 0 non-skipped tests "
                f"were executed ({total_skipped} skipped)"
            )
        else:
            failures.append(
                "ZERO TESTS EXECUTED: semantic AST source changes detected but 0 tests were executed"
            )


def run_gate(
    *,
    cwd: Path,
    branch: str | None = None,
    since_rev: str | None = None,
    in_place: bool = False,
    list_only: bool = False,
    jobs: int | None = None,
    force_unittest: bool = False,
    discount_base_failures: bool | None = None,
    max_loc_delta: int | None = None,
    fail_on_test_exploits: bool | None = None,
) -> GateRunReport:
    """Execute the full ast-merge-gate workflow and return a structured :class:`GateRunReport`."""
    t0 = time.monotonic()

    if (branch is None and since_rev is None) or (branch is not None and since_rev is not None):
        return GateRunReport(
            status="REFUSED",
            exit_code=2,
            plan=None,
            refusal_reason="Specify either <branch> or --since <rev> (not both and not neither).",
            elapsed_s=time.monotonic() - t0,
        )

    if jobs is not None and jobs < 1:
        return GateRunReport(
            status="REFUSED",
            exit_code=2,
            plan=None,
            refusal_reason="--jobs must be >= 1.",
            elapsed_s=time.monotonic() - t0,
        )

    try:
        repo_root = resolve_repo_root(cwd)
    except WorktreeError as exc:
        return GateRunReport(
            status="REFUSED",
            exit_code=2,
            plan=None,
            refusal_reason=str(exc),
            elapsed_s=time.monotonic() - t0,
        )

    reap_stale_worktrees(repo_root)

    cfg = load_config(repo_root)
    if discount_base_failures is not None:
        cfg = dataclasses.replace(cfg, discount_base_failures=discount_base_failures)
    if max_loc_delta is not None:
        cfg = dataclasses.replace(cfg, max_loc_delta=max_loc_delta)
    if fail_on_test_exploits is not None:
        cfg = dataclasses.replace(cfg, fail_on_test_exploits=fail_on_test_exploits)

    if not list_only:
        safety_err = _check_preflight_safety(repo_root, cfg)
        if safety_err is not None:
            return GateRunReport(
                status="REFUSED",
                exit_code=2,
                plan=None,
                refusal_reason=safety_err,
                elapsed_s=time.monotonic() - t0,
            )

    try:
        head_sha = resolve_commit_sha(repo_root, "HEAD")
    except WorktreeError as exc:
        return GateRunReport(
            status="REFUSED",
            exit_code=2,
            plan=None,
            refusal_reason=str(exc),
            elapsed_s=time.monotonic() - t0,
        )

    # Mode 1: --since <rev> (working tree vs <rev>)
    if since_rev is not None:
        try:
            since_sha = resolve_commit_sha(repo_root, since_rev)
        except WorktreeError as exc:
            return GateRunReport(
                status="REFUSED",
                exit_code=2,
                plan=None,
                refusal_reason=str(exc),
                elapsed_s=time.monotonic() - t0,
            )

        file_diffs = collect_file_diffs(repo_root, since_sha, include_untracked=True, cfg=cfg)
        plan = select_tests_for_changes(repo_root, file_diffs, cfg)
        untracked = [
            rel
            for rel, (old_s, new_s) in file_diffs.items()
            if old_s is None and new_s is not None
        ]
        diff_sha = compute_diff_sha256(repo_root, since_sha, untracked_files=untracked)

        if list_only:
            return GateRunReport(
                status="LIST",
                exit_code=0,
                plan=plan,
                missing_always_run=plan.missing_always_run,
                elapsed_s=time.monotonic() - t0,
                head_sha=head_sha,
                branch_sha=since_sha,
                diff_sha256=diff_sha,
            )

        results, failures, exempted, discounted, notices, new_skips = execute_test_plan(
            repo_root,
            repo_root,
            plan,
            cfg,
            jobs=jobs,
            baseline_ref=since_sha,
            force_unittest=force_unittest,
        )
        _enforce_zero_test_fail_closed(plan, results, failures)
        elapsed = time.monotonic() - t0
        if failures:
            test_exploits, loc_delta_violation = _extract_integrity_violations(failures)
            return GateRunReport(
                status="FAIL",
                exit_code=1,
                plan=plan,
                results=tuple(results),
                failures=tuple(failures),
                exempted_failures=tuple(exempted),
                discounted_failures=tuple(discounted),
                notices=tuple(notices),
                new_skips=tuple(new_skips),
                test_exploits=test_exploits,
                loc_delta_violation=loc_delta_violation,
                missing_always_run=plan.missing_always_run,
                elapsed_s=elapsed,
                head_sha=head_sha,
                branch_sha=since_sha,
                diff_sha256=diff_sha,
            )

        receipt_file = write_merge_receipt(
            repo_root,
            cfg,
            head_sha=head_sha,
            branch_sha=since_sha,
            diff_sha256=diff_sha,
            selected_tests=plan.selected,
            elapsed_s=elapsed,
        )
        return GateRunReport(
            status="PASS",
            exit_code=0,
            plan=plan,
            results=tuple(results),
            exempted_failures=tuple(exempted),
            discounted_failures=tuple(discounted),
            notices=tuple(notices),
            elapsed_s=elapsed,
            receipt_written=str(receipt_file),
            head_sha=head_sha,
            branch_sha=since_sha,
            diff_sha256=diff_sha,
        )

    # Mode 2: <branch>
    assert branch is not None
    try:
        branch_sha = resolve_commit_sha(repo_root, branch)
    except WorktreeError as exc:
        return GateRunReport(
            status="REFUSED",
            exit_code=2,
            plan=None,
            refusal_reason=str(exc),
            elapsed_s=time.monotonic() - t0,
        )

    if in_place:
        merge_head_exists = run_git(repo_root, "rev-parse", "--verify", "-q", "MERGE_HEAD").returncode == 0
        wt_changed = list_changed_files(repo_root, "HEAD", include_untracked=False, cfg=cfg)
        if not list_only and not merge_head_exists and not wt_changed and head_sha != branch_sha:
            return GateRunReport(
                status="REFUSED",
                exit_code=2,
                plan=None,
                refusal_reason=(
                    f"Refused --in-place: working tree has no staged/merged changes for '{branch}'. "
                    f"Omit --in-place for a clean ephemeral worktree trial merge, or run "
                    f"`git merge --no-ff --no-commit {branch}` first."
                ),
                elapsed_s=time.monotonic() - t0,
                head_sha=head_sha,
                branch_sha=branch_sha,
            )

        if merge_head_exists or wt_changed or head_sha == branch_sha:
            file_diffs = collect_file_diffs(repo_root, "HEAD", include_untracked=False, cfg=cfg)
            diff_sha = compute_diff_sha256(repo_root, "HEAD")
        else:
            file_diffs = _collect_two_rev_diffs(repo_root, head_sha, branch_sha)
            diff_sha = compute_diff_sha256(repo_root, branch_sha)

        plan = select_tests_for_changes(repo_root, file_diffs, cfg)
        if list_only:
            return GateRunReport(
                status="LIST",
                exit_code=0,
                plan=plan,
                missing_always_run=plan.missing_always_run,
                elapsed_s=time.monotonic() - t0,
                head_sha=head_sha,
                branch_sha=branch_sha,
                diff_sha256=diff_sha,
            )

        results, failures, exempted, discounted, notices, new_skips = execute_test_plan(
            repo_root,
            repo_root,
            plan,
            cfg,
            jobs=jobs,
            baseline_ref="HEAD",
            force_unittest=force_unittest,
        )
        _enforce_zero_test_fail_closed(plan, results, failures)
        elapsed = time.monotonic() - t0
        if failures:
            test_exploits, loc_delta_violation = _extract_integrity_violations(failures)
            return GateRunReport(
                status="FAIL",
                exit_code=1,
                plan=plan,
                results=tuple(results),
                failures=tuple(failures),
                exempted_failures=tuple(exempted),
                discounted_failures=tuple(discounted),
                notices=tuple(notices),
                new_skips=tuple(new_skips),
                test_exploits=test_exploits,
                loc_delta_violation=loc_delta_violation,
                missing_always_run=plan.missing_always_run,
                elapsed_s=elapsed,
                head_sha=head_sha,
                branch_sha=branch_sha,
                diff_sha256=diff_sha,
            )
        receipt_file = write_merge_receipt(
            repo_root,
            cfg,
            head_sha=head_sha,
            branch_sha=branch_sha,
            diff_sha256=diff_sha,
            selected_tests=plan.selected,
            elapsed_s=elapsed,
        )
        return GateRunReport(
            status="PASS",
            exit_code=0,
            plan=plan,
            results=tuple(results),
            exempted_failures=tuple(exempted),
            discounted_failures=tuple(discounted),
            notices=tuple(notices),
            elapsed_s=elapsed,
            receipt_written=str(receipt_file),
            head_sha=head_sha,
            branch_sha=branch_sha,
            diff_sha256=diff_sha,
        )

    # Default mode: Ephemeral detached worktree trial merge
    try:
        with ephemeral_worktree(
            repo_root,
            ref="HEAD",
            merge_branch=branch,
            ignore_symlink_excludes=cfg.ignore_symlink_excludes,
        ) as wt:
            file_diffs = collect_file_diffs(wt.path, "HEAD", include_untracked=False, cfg=cfg)
            plan = select_tests_for_changes(wt.path, file_diffs, cfg)
            diff_sha = compute_diff_sha256(wt.path, "HEAD")

            if list_only:
                return GateRunReport(
                    status="LIST",
                    exit_code=0,
                    plan=plan,
                    missing_always_run=plan.missing_always_run,
                    elapsed_s=time.monotonic() - t0,
                    head_sha=head_sha,
                    branch_sha=branch_sha,
                    diff_sha256=diff_sha,
                )

            results, failures, exempted, discounted, notices, new_skips = execute_test_plan(
                wt.path,
                repo_root,
                plan,
                cfg,
                jobs=jobs,
                baseline_ref="HEAD",
                force_unittest=force_unittest,
            )
            _enforce_zero_test_fail_closed(plan, results, failures)
    except MergeConflictError as exc:
        return GateRunReport(
            status="REFUSED",
            exit_code=2,
            plan=None,
            refusal_reason=str(exc),
            conflicts=exc.conflicts,
            elapsed_s=time.monotonic() - t0,
            head_sha=head_sha,
            branch_sha=branch_sha,
        )
    except WorktreeError as exc:
        return GateRunReport(
            status="REFUSED",
            exit_code=2,
            plan=None,
            refusal_reason=str(exc),
            elapsed_s=time.monotonic() - t0,
            head_sha=head_sha,
            branch_sha=branch_sha,
        )

    elapsed = time.monotonic() - t0
    if failures:
        test_exploits, loc_delta_violation = _extract_integrity_violations(failures)
        return GateRunReport(
            status="FAIL",
            exit_code=1,
            plan=plan,
            results=tuple(results),
            failures=tuple(failures),
            exempted_failures=tuple(exempted),
            discounted_failures=tuple(discounted),
            notices=tuple(notices),
            new_skips=tuple(new_skips),
            test_exploits=test_exploits,
            loc_delta_violation=loc_delta_violation,
            missing_always_run=plan.missing_always_run,
            elapsed_s=elapsed,
            head_sha=head_sha,
            branch_sha=branch_sha,
            diff_sha256=diff_sha,
        )

    receipt_file = write_merge_receipt(
        repo_root,
        cfg,
        head_sha=head_sha,
        branch_sha=branch_sha,
        diff_sha256=diff_sha,
        selected_tests=plan.selected,
        elapsed_s=elapsed,
    )
    return GateRunReport(
        status="PASS",
        exit_code=0,
        plan=plan,
        results=tuple(results),
        exempted_failures=tuple(exempted),
        discounted_failures=tuple(discounted),
        notices=tuple(notices),
        elapsed_s=elapsed,
        receipt_written=str(receipt_file),
        head_sha=head_sha,
        branch_sha=branch_sha,
        diff_sha256=diff_sha,
    )


def _format_human_report(report: GateRunReport) -> str:
    lines: list[str] = []
    if report.status == "REFUSED":
        lines.append(f"MERGE GATE REFUSED: {report.refusal_reason}")
        if report.conflicts:
            lines.append("Conflicts: " + ", ".join(report.conflicts))
        return "\n".join(lines)

    plan: SelectionPlan | None = report.plan
    if report.status == "LIST":
        assert plan is not None
        lines.append(
            f"Selected {len(plan.selected)} test file(s) "
            f"(changed_files={len(plan.changed_files)}, changed_symbols={len(plan.changed_symbols)}, "
            f"full_suite={plan.full_suite_triggered})"
        )
        for tf in plan.selected:
            reasons = ", ".join(plan.reasons.get(tf, ()))
            lines.append(f"  - {tf}  [{reasons}]")
        for missing in report.missing_always_run:
            lines.append(f"  ! MISSING ALWAYS_RUN: {missing}")
        return "\n".join(lines)

    for res in report.results:
        rss_note = f", peak_rss={res.peak_rss_mib:.1f} MiB" if res.peak_rss_mib is not None else ""
        lines.append(
            f"[{res.test_file}] passed={len(res.passed)} failed={len(res.failed)} "
            f"errors={len(res.errors)} skipped={len(res.skipped)} "
            f"({res.elapsed_s:.2f}s{rss_note})"
        )
    for ex in report.exempted_failures:
        lines.append(f"  ~ {ex}")
    for disc in report.discounted_failures:
        lines.append(f"  ~ {disc}")
    for notice in report.notices:
        lines.append(f"  * {notice}")
    for fail in report.failures:
        lines.append(f"  ! {fail}")

    if report.status == "PASS":
        lines.append(
            f"MERGE GATE PASSED ({len(report.results)} file(s), {report.elapsed_s:.2f}s)"
        )
    else:
        lines.append(
            f"MERGE GATE FAILED ({len(report.failures)} issue(s), {report.elapsed_s:.2f}s)"
        )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for ``ast-merge-gate``."""
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    cwd = Path(args.cwd).resolve() if args.cwd else Path.cwd()

    report = run_gate(
        cwd=cwd,
        branch=args.branch,
        since_rev=args.since_rev,
        in_place=bool(args.in_place),
        list_only=bool(args.list_only),
        jobs=args.jobs,
        discount_base_failures=True if args.discount_base_failures else None,
        max_loc_delta=args.max_loc_delta,
        fail_on_test_exploits=False if args.no_exploit_check else None,
    )

    if args.json_output:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        print(_format_human_report(report))
    return report.exit_code
