"""Cross-harness PreToolUse receipt guard for Google Antigravity and Claude Code."""
from __future__ import annotations

import json
import os
import shlex
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import load_config
from .worktree import WorktreeError, resolve_commit_sha, resolve_repo_root

_ALWAYS_SAFE_MERGE_FLAGS: frozenset[str] = frozenset({
    "--abort",
    "--quit",
    "--continue",
    "-h",
    "--help",
    "--version",
})

_MERGE_VALUE_OPTIONS: frozenset[str] = frozenset({
    "-m",
    "--message",
    "-F",
    "--file",
    "-s",
    "--strategy",
    "-X",
    "--strategy-option",
    "--into-name",
    "--cleanup",
})

_GIT_GLOBAL_VALUE_OPTIONS: frozenset[str] = frozenset({
    "-C",
    "-c",
    "--git-dir",
    "--work-tree",
    "--namespace",
    "--super-prefix",
    "--config-env",
})


@dataclass(frozen=True)
class GuardDecision:
    """Internal guard verdict prior to harness-specific wire formatting."""

    allow: bool
    reason: str = ""
    branch: str = ""
    repo_root: str = ""


def detect_harness(payload: Mapping[str, Any]) -> str:
    """Detect whether a PreToolUse JSON payload came from Antigravity or Claude Code."""
    if "hookEventName" in payload or "toolCall" in payload:
        return "antigravity"
    if "hook_event_name" in payload or "tool_name" in payload or "tool_input" in payload:
        return "claude-code"
    return "antigravity"


def format_hook_response(harness: str, decision: GuardDecision) -> dict[str, Any]:
    """Format a :class:`GuardDecision` for the detected harness wire schema."""
    if harness == "claude-code":
        if decision.allow:
            return {}
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": decision.reason,
            }
        }
    if decision.allow:
        return {"decision": "allow"}
    return {"decision": "deny", "reason": decision.reason}


def _extract_command_and_cwd(payload: Mapping[str, Any], harness: str) -> tuple[str, Path]:
    """Extract shell command line and starting working directory from a hook payload."""
    command = ""
    raw_cwd: str | None = None

    if harness == "antigravity":
        tool_call = payload.get("toolCall")
        if isinstance(tool_call, Mapping):
            tool_name = str(tool_call.get("name") or "")
            if tool_name and tool_name != "run_command":
                return "", Path(os.getcwd())
            args = tool_call.get("args")
            if isinstance(args, Mapping):
                for key in ("CommandLine", "commandLine", "command"):
                    val = args.get(key)
                    if isinstance(val, str) and val.strip():
                        command = val
                        break
                for ckey in ("Cwd", "cwd"):
                    cval = args.get(ckey)
                    if isinstance(cval, str) and cval.strip():
                        raw_cwd = cval
                        break
        if not raw_cwd:
            cval = payload.get("cwd")
            if isinstance(cval, str) and cval.strip():
                raw_cwd = cval
        if not raw_cwd:
            ws = payload.get("workspacePaths")
            if isinstance(ws, list) and ws and isinstance(ws[0], str):
                raw_cwd = ws[0]
    else:
        tool_name = str(payload.get("tool_name") or "")
        if tool_name and tool_name != "Bash":
            return "", Path(os.getcwd())
        tool_input = payload.get("tool_input")
        if isinstance(tool_input, Mapping):
            val = tool_input.get("command")
            if isinstance(val, str):
                command = val
        cval = payload.get("cwd")
        if isinstance(cval, str) and cval.strip():
            raw_cwd = cval

    base_dir = Path(raw_cwd).expanduser() if raw_cwd else Path(os.getcwd())
    return command, base_dir


def split_compound_shell_commands(command: str) -> list[str]:
    """Split a shell command string on unquoted ``&&``, ``||``, ``;``, and newlines."""
    segments: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    escaped = False
    i = 0
    n = len(command)

    while i < n:
        ch = command[i]
        if in_single:
            buf.append(ch)
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            buf.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
            i += 1
            continue
        if escaped:
            buf.append(ch)
            escaped = False
            i += 1
            continue
        if ch == "\\":
            buf.append(ch)
            escaped = True
            i += 1
            continue
        if ch == "'":
            in_single = True
            buf.append(ch)
            i += 1
            continue
        if ch == '"':
            in_double = True
            buf.append(ch)
            i += 1
            continue
        if command[i : i + 2] in ("&&", "||"):
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf = []
            i += 2
            continue
        if ch in (";", "\n"):
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1

    tail = "".join(buf).strip()
    if tail:
        segments.append(tail)
    return segments


def _strip_leading_env_assignments(tokens: list[str]) -> list[str]:
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if "=" in tok and not tok.startswith("=") and not tok.startswith("-"):
            lhs = tok.split("=", 1)[0]
            if lhs.replace("_", "").isalnum() and not lhs[0].isdigit():
                idx += 1
                continue
        break
    return tokens[idx:]


def _parse_git_invocation(
    tokens: list[str],
    current_dir: Path,
) -> tuple[Path, str, list[str]] | None:
    """Extract ``(effective_dir, subcommand, subcommand_args)`` from a ``git`` token list."""
    if not tokens:
        return None
    exe = Path(tokens[0]).name.lower()
    if exe not in ("git", "git.exe"):
        return None

    effective_dir = current_dir
    i = 1
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if tok == "-C" and i + 1 < n:
            raw_dir = Path(tokens[i + 1]).expanduser()
            effective_dir = raw_dir if raw_dir.is_absolute() else (effective_dir / raw_dir)
            i += 2
            continue
        if tok.startswith("-C") and len(tok) > 2:
            raw_dir = Path(tok[2:]).expanduser()
            effective_dir = raw_dir if raw_dir.is_absolute() else (effective_dir / raw_dir)
            i += 1
            continue
        if tok in _GIT_GLOBAL_VALUE_OPTIONS and i + 1 < n:
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        return effective_dir, tok, tokens[i + 1 :]
    return None


def _extract_merge_branches(args: list[str]) -> tuple[bool, list[str]]:
    """Return ``(is_safe_flag_present, target_branch_refs)`` for ``git merge <args>``."""
    branches: list[str] = []
    always_safe = False
    no_commit = False
    i = 0
    n = len(args)
    positional_only = False
    while i < n:
        tok = args[i]
        if positional_only:
            branches.append(tok)
            i += 1
            continue
        if tok == "--":
            positional_only = True
            i += 1
            continue
        if tok in _MERGE_VALUE_OPTIONS:
            i += 2
            continue
        if tok in _ALWAYS_SAFE_MERGE_FLAGS:
            always_safe = True
            i += 1
            continue
        if tok == "--no-commit":
            no_commit = True
            i += 1
            continue
        if tok == "--commit":
            no_commit = False
            i += 1
            continue
        if tok.startswith("-"):
            i += 1
            continue
        branches.append(tok)
        i += 1
    if always_safe or no_commit:
        return True, []
    return False, branches


def _verify_merge_receipt(repo_root: Path, branch_ref: str) -> GuardDecision:
    cfg = load_config(repo_root)
    if not cfg.enforce_hook_before_merge:
        return GuardDecision(allow=True, repo_root=str(repo_root))

    try:
        current_head = resolve_commit_sha(repo_root, "HEAD")
    except WorktreeError as exc:
        return GuardDecision(
            allow=False,
            reason=f"ast-merge-gate blocked git merge: could not resolve HEAD ({exc}).",
            branch=branch_ref,
            repo_root=str(repo_root),
        )

    try:
        target_sha = resolve_commit_sha(repo_root, branch_ref)
    except WorktreeError as exc:
        return GuardDecision(
            allow=False,
            reason=(
                f"ast-merge-gate blocked git merge '{branch_ref}': unable to resolve target commit ({exc}). "
                f"Run `ast-merge-gate {branch_ref}` first."
            ),
            branch=branch_ref,
            repo_root=str(repo_root),
        )

    receipt_file = repo_root / cfg.receipt_path
    if not receipt_file.is_file():
        return GuardDecision(
            allow=False,
            reason=(
                f"ast-merge-gate blocked `git merge {branch_ref}`: no merge-gate receipt found at "
                f"{cfg.receipt_path}. Run `ast-merge-gate {branch_ref}` before merging."
            ),
            branch=branch_ref,
            repo_root=str(repo_root),
        )

    try:
        receipt = json.loads(receipt_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return GuardDecision(
            allow=False,
            reason=(
                f"ast-merge-gate blocked `git merge {branch_ref}`: unreadable receipt at "
                f"{cfg.receipt_path} ({exc}). Re-run `ast-merge-gate {branch_ref}`."
            ),
            branch=branch_ref,
            repo_root=str(repo_root),
        )

    if not isinstance(receipt, dict):
        return GuardDecision(
            allow=False,
            reason=(
                f"ast-merge-gate blocked `git merge {branch_ref}`: invalid receipt format. "
                f"Re-run `ast-merge-gate {branch_ref}`."
            ),
            branch=branch_ref,
            repo_root=str(repo_root),
        )

    if (
        receipt.get("status") != "PASS"
        or receipt.get("head_sha") != current_head
        or receipt.get("branch_sha") != target_sha
    ):
        return GuardDecision(
            allow=False,
            reason=(
                f"ast-merge-gate blocked `git merge {branch_ref}`: receipt at {cfg.receipt_path} is "
                f"stale or non-PASS (expected head_sha={current_head[:12]}, branch_sha={target_sha[:12]}; "
                f"found status={receipt.get('status')!r}, "
                f"head_sha={str(receipt.get('head_sha', ''))[:12]!r}, "
                f"branch_sha={str(receipt.get('branch_sha', ''))[:12]!r}). "
                f"Re-run `ast-merge-gate {branch_ref}` before merging."
            ),
            branch=branch_ref,
            repo_root=str(repo_root),
        )

    return GuardDecision(allow=True, branch=branch_ref, repo_root=str(repo_root))


def evaluate_shell_command(command: str, start_dir: Path) -> GuardDecision:
    """Inspect a compound shell command and verify receipts for any guarded ``git merge``."""
    current_dir = start_dir
    for segment in split_compound_shell_commands(command):
        try:
            tokens = shlex.split(segment)
        except ValueError:
            continue
        tokens = _strip_leading_env_assignments(tokens)
        if not tokens:
            continue

        if tokens[0] == "cd" and len(tokens) >= 2:
            raw_target = Path(tokens[1]).expanduser()
            current_dir = raw_target if raw_target.is_absolute() else (current_dir / raw_target)
            continue

        parsed_git = _parse_git_invocation(tokens, current_dir)
        if parsed_git is None:
            continue
        effective_dir, subcmd, sub_args = parsed_git
        if subcmd != "merge":
            continue

        is_safe, branches = _extract_merge_branches(sub_args)
        if is_safe:
            continue

        try:
            repo_root = resolve_repo_root(effective_dir)
        except WorktreeError:
            continue

        cfg = load_config(repo_root)
        if not cfg.enforce_hook_before_merge:
            continue

        if not branches:
            return GuardDecision(
                allow=False,
                reason=(
                    "ast-merge-gate blocked `git merge` without an explicit target branch ref. "
                    "Run `ast-merge-gate <branch>` and merge `<branch>` explicitly."
                ),
                repo_root=str(repo_root),
            )

        for branch_ref in branches:
            decision = _verify_merge_receipt(repo_root, branch_ref)
            if not decision.allow:
                return decision

    return GuardDecision(allow=True)


def evaluate_hook_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Evaluate a raw Antigravity or Claude Code ``PreToolUse`` hook payload."""
    harness = detect_harness(payload)
    command, start_dir = _extract_command_and_cwd(payload, harness)
    if not command.strip():
        return format_hook_response(harness, GuardDecision(allow=True))
    decision = evaluate_shell_command(command, start_dir)
    return format_hook_response(harness, decision)
