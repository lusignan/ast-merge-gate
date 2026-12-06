"""Ephemeral detached git worktree trial merge and ignored-cache symlink manager."""
from __future__ import annotations

import contextlib
import hashlib
import os
import shutil
import signal
import subprocess
import tempfile
import threading
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import (
    MergeGateConfig,
    is_contained_relative_posix,
    matches_any_glob,
    normalize_posix_rel,
    resolve_contained_path,
)


class WorktreeError(RuntimeError):
    """Raised when git inspection or worktree lifecycle operations fail."""


class MergeConflictError(WorktreeError):
    """Raised when a trial merge encounters conflicts or cannot complete."""

    def __init__(self, message: str, conflicts: Sequence[str] = ()) -> None:
        super().__init__(message)
        self.conflicts: tuple[str, ...] = tuple(conflicts)


@dataclass(frozen=True)
class WorktreeContext:
    """Active ephemeral detached worktree with linked ignored paths."""

    path: Path
    repo_root: Path
    linked_paths: tuple[Path, ...]


def run_git(
    repo_root: Path,
    *args: str,
    check: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Execute a git command in ``repo_root`` and return decoded stdout/stderr."""
    proc = subprocess.run(
        ["git", "-C", str(repo_root), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if check and proc.returncode != 0:
        raise WorktreeError(
            f"git {' '.join(args)} failed (exit {proc.returncode}): {proc.stderr.strip() or proc.stdout.strip()}"
        )
    return proc


def resolve_repo_root(cwd: Path) -> Path:
    """Resolve the git repository top-level directory containing ``cwd``."""
    proc = run_git(cwd, "rev-parse", "--show-toplevel")
    if proc.returncode != 0 or not proc.stdout.strip():
        raise WorktreeError(f"Not a git repository: {cwd}")
    return Path(proc.stdout.strip()).resolve()


def resolve_commit_sha(repo_root: Path, ref: str) -> str:
    """Resolve ``ref`` to a full 40-char commit SHA or raise :class:`WorktreeError`."""
    proc = run_git(repo_root, "rev-parse", "--verify", f"{ref}^{{commit}}")
    if proc.returncode != 0 or not proc.stdout.strip():
        raise WorktreeError(f"Invalid git revision: {ref}")
    return proc.stdout.strip()


def read_git_blob(repo_root: Path, ref: str, rel_posix: str) -> str | None:
    """Read a UTF-8 file blob at ``ref:rel_posix``, returning ``None`` if absent or escaping."""
    if not is_contained_relative_posix(rel_posix):
        return None
    norm = normalize_posix_rel(rel_posix)
    proc = run_git(repo_root, "show", f"{ref}:{norm}")
    if proc.returncode != 0:
        return None
    return proc.stdout


def list_changed_files(
    work_dir: Path,
    base_ref: str,
    *,
    include_untracked: bool = False,
    cfg: MergeGateConfig | None = None,
) -> list[str]:
    """List changed files relative to ``base_ref`` using ``git diff --no-renames``."""
    proc = run_git(work_dir, "diff", "--no-renames", "--name-only", base_ref, check=True)
    changed: set[str] = set()
    for line in proc.stdout.splitlines():
        rel = normalize_posix_rel(line)
        if rel:
            changed.add(rel)
    if include_untracked:
        untracked_py = run_git(
            work_dir,
            "ls-files",
            "--others",
            "--exclude-standard",
            "--",
            "*.py",
        )
        if untracked_py.returncode == 0:
            for line in untracked_py.stdout.splitlines():
                rel = normalize_posix_rel(line)
                if rel:
                    changed.add(rel)
        if cfg is not None and cfg.full_suite_trigger_globs:
            untracked_all = run_git(work_dir, "ls-files", "--others", "--exclude-standard")
            if untracked_all.returncode == 0:
                for line in untracked_all.stdout.splitlines():
                    rel = normalize_posix_rel(line)
                    if rel and matches_any_glob(rel, cfg.full_suite_trigger_globs):
                        changed.add(rel)
    return sorted(changed)


def collect_file_diffs(
    work_dir: Path,
    base_ref: str,
    *,
    include_untracked: bool = False,
    cfg: MergeGateConfig | None = None,
) -> dict[str, tuple[str | None, str | None]]:
    """Collect ``(old_src, new_src)`` pairs for every changed file relative to ``base_ref``."""
    changed = list_changed_files(work_dir, base_ref, include_untracked=include_untracked, cfg=cfg)
    diffs: dict[str, tuple[str | None, str | None]] = {}
    resolved_work_dir = work_dir.resolve()
    for rel in changed:
        contained = resolve_contained_path(resolved_work_dir, rel)
        if contained is None:
            continue
        canon_rel, disk_path = contained
        old_src = read_git_blob(resolved_work_dir, base_ref, canon_rel)
        new_src = disk_path.read_text(encoding="utf-8", errors="replace") if disk_path.is_file() else None
        diffs[canon_rel] = (old_src, new_src)
    return diffs


def compute_diff_sha256(
    work_dir: Path,
    base_ref: str,
    *,
    untracked_files: Sequence[str] = (),
) -> str:
    """Compute a deterministic SHA-256 digest of the diff against ``base_ref``."""
    proc = subprocess.run(
        ["git", "-C", str(work_dir), "diff", "--no-renames", base_ref],
        capture_output=True,
        check=False,
    )
    hasher = hashlib.sha256()
    hasher.update(proc.stdout)
    resolved_work_dir = work_dir.resolve()
    for rel in sorted(untracked_files):
        contained = resolve_contained_path(resolved_work_dir, rel)
        if contained is None:
            continue
        canon_rel, p = contained
        if p.is_file():
            hasher.update(b"\0UNTRACKED:")
            hasher.update(canon_rel.encode("utf-8"))
            hasher.update(b"\0")
            hasher.update(p.read_bytes())
    return hasher.hexdigest()


def _is_excluded_ignored_path(rel_posix: str, excludes: Sequence[str]) -> bool:
    norm = normalize_posix_rel(rel_posix).rstrip("/")
    if not is_contained_relative_posix(norm):
        return True
    parts = norm.split("/")
    for raw_excl in excludes:
        excl = normalize_posix_rel(raw_excl).rstrip("/")
        if not excl:
            continue
        if norm == excl or norm.startswith(excl + "/"):
            return True
        if "/" not in excl and excl in parts:
            return True
    return False


def _create_link(src: Path, dst: Path) -> bool:
    """Create a symlink from ``dst`` to ``src`` with Windows junction/hardlink fallbacks."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    is_dir = src.is_dir()
    try:
        dst.symlink_to(src, target_is_directory=is_dir)
        return True
    except OSError:
        if os.name != "nt":
            return False
    if is_dir:
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(dst), str(src)],
            capture_output=True,
            check=False,
        )
        return proc.returncode == 0
    try:
        os.link(src, dst)
        return True
    except OSError:
        try:
            shutil.copy2(src, dst)
            return True
        except OSError:
            return False


def link_ignored_paths(
    wt: Path,
    repo_root: Path,
    excludes: Sequence[str],
) -> list[Path]:
    """Symlink git-ignored files/directories (plus ``.venv``) from ``repo_root`` into ``wt``."""
    proc = run_git(
        repo_root,
        "ls-files",
        "--others",
        "--ignored",
        "--exclude-standard",
        "--directory",
    )
    candidates: list[str] = []
    if proc.returncode == 0:
        for line in proc.stdout.splitlines():
            rel = normalize_posix_rel(line.strip()).rstrip("/")
            if rel and not _is_excluded_ignored_path(rel, excludes):
                candidates.append(rel)

    candidates.sort(key=lambda item: (item.count("/"), item))
    linked_rels: list[str] = []
    linked_paths: list[Path] = []

    for rel in candidates:
        if any(rel == parent or rel.startswith(parent + "/") for parent in linked_rels):
            continue
        src = repo_root / rel
        dst = wt / rel
        if not src.exists() or dst.exists() or dst.is_symlink():
            continue
        if _create_link(src, dst):
            linked_rels.append(rel)
            linked_paths.append(dst)

    venv_src = repo_root / ".venv"
    venv_dst = wt / ".venv"
    if venv_src.is_dir() and not venv_dst.exists() and not venv_dst.is_symlink() and _create_link(
        venv_src, venv_dst
    ):
        linked_paths.append(venv_dst)

    return linked_paths


def unlink_linked_paths(linked_paths: Sequence[Path]) -> None:
    """Safely remove every linked path without ever traversing into the main checkout."""
    for p in reversed(linked_paths):
        try:
            if p.is_symlink():
                p.unlink()
            elif os.name == "nt" and p.is_dir():
                os.rmdir(p)
            elif p.is_file():
                p.unlink()
        except OSError:
            pass


def _make_sibling_temp_dir(repo_root: Path) -> Path:
    prefix = f".{repo_root.name}-merge-gate-"
    try:
        return Path(tempfile.mkdtemp(prefix=prefix, dir=str(repo_root.parent)))
    except OSError:
        return Path(tempfile.mkdtemp(prefix=prefix))


@contextlib.contextmanager
def ephemeral_worktree(
    repo_root: Path,
    *,
    ref: str = "HEAD",
    merge_branch: str | None = None,
    ignore_symlink_excludes: Sequence[str] = (),
) -> Iterator[WorktreeContext]:
    """Create an ephemeral detached worktree, optionally trial-merge ``merge_branch``, and tear down safely."""
    resolved_root = repo_root.resolve()
    tmp_container = _make_sibling_temp_dir(resolved_root)
    wt = tmp_container / "wt"
    linked_paths: list[Path] = []
    worktree_created = False
    cleaned = False

    def _cleanup() -> None:
        nonlocal cleaned
        if cleaned:
            return
        cleaned = True
        unlink_linked_paths(linked_paths)
        if worktree_created:
            run_git(resolved_root, "worktree", "remove", "--force", str(wt))
        if tmp_container.exists():
            shutil.rmtree(tmp_container, ignore_errors=True)
        run_git(resolved_root, "worktree", "prune")

    is_main_thread = threading.current_thread() is threading.main_thread()
    previous_handlers: dict[signal.Signals, Any] = {}

    if is_main_thread:
        def _handle_signal(signum: int, _frame: Any) -> None:
            _cleanup()
            raise KeyboardInterrupt(f"Interrupted by signal {signum}")

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                previous_handlers[sig] = signal.getsignal(sig)
                signal.signal(sig, _handle_signal)
            except (ValueError, OSError):
                pass

    try:
        run_git(resolved_root, "worktree", "add", "--detach", str(wt), ref, check=True)
        worktree_created = True

        if merge_branch is not None:
            merge_proc = run_git(
                wt,
                "-c",
                "user.name=ast-merge-gate",
                "-c",
                "user.email=ast-merge-gate@localhost",
                "merge",
                "--no-ff",
                "--no-commit",
                merge_branch,
            )
            unmerged_proc = run_git(wt, "diff", "--name-only", "--diff-filter=U")
            conflicts = [
                normalize_posix_rel(line.strip())
                for line in unmerged_proc.stdout.splitlines()
                if line.strip()
            ]
            already_up_to_date = "Already up to date" in merge_proc.stdout
            if conflicts or (merge_proc.returncode != 0 and not already_up_to_date):
                detail = merge_proc.stderr.strip() or merge_proc.stdout.strip()
                raise MergeConflictError(
                    f"Trial merge of '{merge_branch}' failed: {detail}",
                    conflicts=conflicts,
                )

        linked_paths = link_ignored_paths(wt, resolved_root, ignore_symlink_excludes)
        yield WorktreeContext(path=wt, repo_root=resolved_root, linked_paths=tuple(linked_paths))
    finally:
        _cleanup()
        if is_main_thread:
            for sig, handler in previous_handlers.items():
                with contextlib.suppress(ValueError, OSError):
                    signal.signal(sig, handler)
