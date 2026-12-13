"""Ephemeral detached git worktree trial merge and ignored-cache symlink manager."""
from __future__ import annotations

import contextlib
import ctypes
import hashlib
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Sequence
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
    start_new_session: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Execute a git command in ``repo_root`` and return decoded stdout/stderr."""
    proc = subprocess.run(
        ["git", "-C", str(repo_root), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        start_new_session=(start_new_session and os.name != "nt"),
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
    *,
    out_links: list[Path] | None = None,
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
    linked_paths: list[Path] = out_links if out_links is not None else []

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


def _is_windows_junction(path: Path) -> bool:
    """Return True when ``path`` is a Windows NTFS reparse point / directory junction."""
    if os.name != "nt":
        return False
    try:
        st = os.lstat(path)
    except OSError:
        return False
    file_attrs = getattr(st, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
    return bool(file_attrs & reparse_flag)


def _unlink_symlink(path: Path) -> None:
    """Remove a symlink without traversing targets, falling back to ``os.rmdir`` on Windows."""
    try:
        path.unlink()
    except OSError:
        if os.name == "nt":
            with contextlib.suppress(OSError):
                os.rmdir(path)


def _unlink_all_links_in_tree(root: Path) -> None:
    """Iteratively remove every symlink or Windows junction under ``root`` without traversing targets."""
    if not root.exists() and not root.is_symlink():
        return
    if root.is_symlink():
        _unlink_symlink(root)
        return
    if _is_windows_junction(root):
        with contextlib.suppress(OSError):
            os.rmdir(root)
        return

    stack: list[Path] = [root]
    while stack:
        curr = stack.pop()
        try:
            with os.scandir(curr) as it:
                entries = list(it)
        except OSError:
            continue
        for entry in entries:
            entry_path = Path(entry.path)
            try:
                if entry.is_symlink():
                    _unlink_symlink(entry_path)
                    continue
                if os.name == "nt" and _is_windows_junction(entry_path):
                    with contextlib.suppress(OSError):
                        os.rmdir(entry_path)
                    continue
                if entry.is_dir(follow_symlinks=False):
                    stack.append(entry_path)
            except OSError:
                continue


def unlink_linked_paths(linked_paths: Sequence[Path]) -> None:
    """Safely remove every linked path without ever traversing into the main checkout."""
    for p in reversed(linked_paths):
        try:
            if p.is_symlink():
                _unlink_symlink(p)
            elif _is_windows_junction(p) or (os.name == "nt" and p.is_dir()):
                os.rmdir(p)
            elif p.is_file():
                p.unlink()
        except OSError:
            pass


def _rmtree_container(path: Path) -> None:
    """Remove a worktree container after links are stripped, clearing read-only bits on PermissionError."""
    if not path.exists() and not path.is_symlink():
        return
    if path.is_symlink():
        _unlink_symlink(path)
        return
    if _is_windows_junction(path):
        with contextlib.suppress(OSError):
            os.rmdir(path)
        return

    def _clear_readonly_and_retry(
        func: Callable[..., Any], target: str, exc: BaseException
    ) -> None:
        if not isinstance(exc, PermissionError):
            return
        target_path = Path(target)
        if target_path.is_symlink() or _is_windows_junction(target_path):
            return
        with contextlib.suppress(OSError):
            os.chmod(target_path, os.lstat(target_path).st_mode | stat.S_IWRITE)
        if func in (os.unlink, os.remove, os.rmdir):
            with contextlib.suppress(OSError):
                func(target)

    try:
        if sys.version_info >= (3, 12):
            shutil.rmtree(path, onexc=_clear_readonly_and_retry)
        else:

            def _onerror(
                func: Callable[..., Any],
                target: str,
                exc_info: tuple[Any, BaseException, Any],
            ) -> None:
                _clear_readonly_and_retry(func, target, exc_info[1])

            shutil.rmtree(path, onerror=_onerror)
    except OSError:
        pass
    if path.exists():
        shutil.rmtree(path, ignore_errors=True)


_WIN32_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_WIN32_ERROR_ACCESS_DENIED = 5
_WIN32_STILL_ACTIVE = 259


def _is_pid_alive_win32(pid: int) -> bool:
    """Return True when Windows reports ``pid`` as active via OpenProcess + GetExitCodeProcess."""
    if pid <= 0:
        return False
    win_dll = getattr(ctypes, "WinDLL", None)
    if win_dll is None:
        return True
    try:
        kernel32: Any = win_dll("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
        kernel32.GetExitCodeProcess.restype = ctypes.c_int
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int
        handle = kernel32.OpenProcess(_WIN32_PROCESS_QUERY_LIMITED_INFORMATION, 0, pid)
    except OSError:
        return True

    if not handle:
        get_last_error = getattr(ctypes, "get_last_error", None)
        if not callable(get_last_error):
            return True
        return bool(get_last_error() == _WIN32_ERROR_ACCESS_DENIED)

    try:
        exit_code = ctypes.c_uint32(0)
        ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
        return bool(ok and exit_code.value == _WIN32_STILL_ACTIVE)
    finally:
        kernel32.CloseHandle(handle)


def _is_pid_alive(pid: int) -> bool:
    """Return True when ``pid`` appears to belong to a live process."""
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if os.name == "nt":
        return _is_pid_alive_win32(pid)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True


def _resolve_git_common_dir(repo_root: Path) -> Path | None:
    proc = run_git(repo_root, "rev-parse", "--git-common-dir")
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    raw = Path(proc.stdout.strip())
    if not raw.is_absolute():
        raw = repo_root / raw
    try:
        return raw.resolve()
    except OSError:
        return None


def _worktree_matches_repo(container: Path, expected_common_dir: Path) -> bool:
    """Validate that ``container/wt/.git`` points to a worktree owned by ``expected_common_dir``."""
    git_file = container / "wt" / ".git"
    if not git_file.is_file() or git_file.is_symlink():
        return False
    try:
        content = git_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    gitdir_raw: str | None = None
    for line in content.splitlines():
        stripped = line.strip()
        if stripped.lower().startswith("gitdir:"):
            gitdir_raw = stripped.split(":", 1)[1].strip()
            break
    if not gitdir_raw:
        return False
    gitdir_path = Path(gitdir_raw)
    if not gitdir_path.is_absolute():
        gitdir_path = git_file.parent / gitdir_path
    try:
        gitdir_resolved = gitdir_path.resolve()
    except OSError:
        return False
    commondir_file = gitdir_resolved / "commondir"
    if commondir_file.is_file():
        try:
            rel_common = commondir_file.read_text(encoding="utf-8", errors="replace").strip()
            if rel_common:
                cpath = Path(rel_common)
                if not cpath.is_absolute():
                    cpath = gitdir_resolved / cpath
                return os.path.normcase(str(cpath.resolve())) == os.path.normcase(
                    str(expected_common_dir)
                )
        except OSError:
            pass
    if os.path.normcase(gitdir_resolved.parent.name) == "worktrees":
        try:
            return os.path.normcase(
                str(gitdir_resolved.parent.parent.resolve())
            ) == os.path.normcase(str(expected_common_dir))
        except OSError:
            return False
    return False


def reap_stale_worktrees(
    repo_root: Path,
    *,
    missing_pid_grace_seconds: float = 3600.0,
) -> tuple[Path, ...]:
    """Reap orphaned ephemeral worktree containers owned by dead PIDs without touching link targets."""
    try:
        resolved_root = repo_root.resolve()
    except OSError:
        return ()

    prefix = f".{resolved_root.name}-merge-gate-"
    sibling_dir = resolved_root.parent
    search_dirs: list[tuple[Path, bool]] = [(sibling_dir, False)]
    try:
        fallback_dir = Path(tempfile.gettempdir()).resolve()
        if os.path.normcase(str(fallback_dir)) != os.path.normcase(str(sibling_dir)):
            search_dirs.append((fallback_dir, True))
    except OSError:
        pass

    candidates: list[tuple[Path, bool]] = []
    for base_dir, is_fallback in search_dirs:
        try:
            with os.scandir(base_dir) as it:
                for entry in it:
                    if not os.path.normcase(entry.name).startswith(os.path.normcase(prefix)):
                        continue
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            candidates.append((Path(entry.path), is_fallback))
                    except OSError:
                        continue
        except OSError:
            continue

    if not candidates:
        return ()

    expected_common_dir = _resolve_git_common_dir(resolved_root)
    now = time.time()
    reaped: list[Path] = []

    for cand, is_fallback in sorted(candidates, key=lambda item: str(item[0])):
        wt_dir = cand / "wt"
        git_file = wt_dir / ".git"
        if is_fallback:
            if expected_common_dir is None or not _worktree_matches_repo(cand, expected_common_dir):
                continue
        elif (
            git_file.is_file()
            and not git_file.is_symlink()
            and expected_common_dir is not None
            and not _worktree_matches_repo(cand, expected_common_dir)
        ):
            continue

        pid_file = cand / ".owner_pid"
        should_reap = False
        parsed_pid: int | None = None
        if pid_file.is_file() and not pid_file.is_symlink():
            try:
                raw_pid = pid_file.read_text(encoding="utf-8", errors="replace").strip()
                parsed_pid = int(raw_pid)
            except (OSError, ValueError):
                parsed_pid = None

        if parsed_pid is not None:
            should_reap = not _is_pid_alive(parsed_pid)
        else:
            try:
                mtime = cand.stat().st_mtime
                if wt_dir.exists() and not wt_dir.is_symlink():
                    mtime = max(mtime, wt_dir.stat().st_mtime)
                should_reap = (now - mtime) >= missing_pid_grace_seconds
            except OSError:
                should_reap = False

        if not should_reap:
            continue

        _unlink_all_links_in_tree(cand)
        if wt_dir.exists() and not wt_dir.is_symlink():
            run_git(
                resolved_root,
                "worktree",
                "remove",
                "--force",
                str(wt_dir),
                start_new_session=True,
            )
        _unlink_all_links_in_tree(cand)
        _rmtree_container(cand)
        if not cand.exists():
            reaped.append(cand)

    if reaped:
        run_git(resolved_root, "worktree", "prune", start_new_session=True)
    return tuple(reaped)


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
    reap_stale_worktrees(resolved_root)
    tmp_container = _make_sibling_temp_dir(resolved_root)
    with contextlib.suppress(OSError):
        (tmp_container / ".owner_pid").write_text(f"{os.getpid()}\n", encoding="utf-8")
    wt = tmp_container / "wt"
    linked_paths: list[Path] = []
    worktree_created = False
    cleaned = False

    is_main_thread = threading.current_thread() is threading.main_thread()
    previous_handlers: dict[signal.Signals, Any] = {}

    def _cleanup() -> None:
        nonlocal cleaned
        if cleaned:
            return
        cleaned = True
        if is_main_thread:
            for sig in (signal.SIGINT, signal.SIGTERM):
                with contextlib.suppress(ValueError, OSError):
                    signal.signal(sig, signal.SIG_IGN)
        unlink_linked_paths(linked_paths)
        _unlink_all_links_in_tree(wt)
        if worktree_created or wt.exists():
            run_git(
                resolved_root,
                "worktree",
                "remove",
                "--force",
                str(wt),
                start_new_session=True,
            )
        if tmp_container.exists():
            _unlink_all_links_in_tree(tmp_container)
            _rmtree_container(tmp_container)
        run_git(resolved_root, "worktree", "prune", start_new_session=True)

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

        link_ignored_paths(wt, resolved_root, ignore_symlink_excludes, out_links=linked_paths)
        yield WorktreeContext(path=wt, repo_root=resolved_root, linked_paths=tuple(linked_paths))
    finally:
        _cleanup()
        if is_main_thread:
            for sig, handler in previous_handlers.items():
                with contextlib.suppress(ValueError, OSError):
                    signal.signal(sig, handler)
