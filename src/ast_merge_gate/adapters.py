"""Cross-harness PreToolUse/BeforeTool receipt guard for Antigravity, Claude Code, and Gemini CLI."""
from __future__ import annotations

import json
import os
import posixpath
import shlex
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_GEMINI_CLI_EVENTS: frozenset[str] = frozenset({
    "BeforeTool",
    "AfterTool",
    "BeforeToolSelection",
})

_GEMINI_SHELL_TOOLS: frozenset[str] = frozenset({
    "run_shell_command",
    "shell",
    "run_command",
    "Bash",
    "bash",
})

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


def _canonicalize_path(raw: str | Path, base_dir: Path | None = None) -> Path:
    """Canonicalize a path lexically via ``posixpath.normpath``."""
    raw_str = os.path.expanduser(str(raw)).replace("\\", "/")
    if not raw_str:
        raw_str = os.getcwd().replace("\\", "/")
    candidate = Path(raw_str)
    if not candidate.is_absolute() and base_dir is not None:
        base_str = str(base_dir).replace("\\", "/")
        combined = f"{base_str}/{raw_str}"
    else:
        combined = raw_str
    return Path(posixpath.normpath(combined))


def detect_harness(payload: Mapping[str, Any]) -> str:
    """Detect whether a hook JSON payload came from Gemini CLI, Antigravity, or Claude Code."""
    event_name = payload.get("hook_event_name") or payload.get("hookEventName")
    if isinstance(event_name, str) and event_name in _GEMINI_CLI_EVENTS:
        return "gemini-cli"
    if "hookEventName" in payload or "toolCall" in payload:
        return "antigravity"
    if "hook_event_name" in payload or "tool_name" in payload or "tool_input" in payload:
        return "claude-code"
    return "antigravity"


def format_hook_response(harness: str, decision: GuardDecision) -> dict[str, Any]:
    """Format a :class:`GuardDecision` for the detected harness wire schema."""
    if harness == "gemini-cli":
        if decision.allow:
            return {}
        return {"decision": "deny", "reason": decision.reason}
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
    default_dir = _canonicalize_path(os.getcwd())

    if harness == "gemini-cli":
        event_name = payload.get("hook_event_name") or payload.get("hookEventName")
        if event_name in ("AfterTool", "BeforeToolSelection"):
            return "", default_dir
        tool_name = str(payload.get("tool_name") or "")
        if tool_name and tool_name not in _GEMINI_SHELL_TOOLS:
            return "", default_dir
        cval = payload.get("cwd")
        payload_dir = _canonicalize_path(cval) if isinstance(cval, str) and cval.strip() else default_dir
        tool_input = payload.get("tool_input")
        base_dir = payload_dir
        if isinstance(tool_input, Mapping):
            for key in ("command", "CommandLine", "commandLine"):
                val = tool_input.get(key)
                if isinstance(val, str) and val.strip():
                    command = val
                    break
            for dkey in ("directory", "cwd", "Cwd", "dir_path"):
                dval = tool_input.get(dkey)
                if isinstance(dval, str) and dval.strip():
                    base_dir = _canonicalize_path(dval, payload_dir)
                    break
        return command, base_dir

    if harness == "antigravity":
        tool_call = payload.get("toolCall")
        if isinstance(tool_call, Mapping):
            tool_name = str(tool_call.get("name") or "")
            if tool_name and tool_name != "run_command":
                return "", default_dir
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
            return "", default_dir
        tool_input = payload.get("tool_input")
        if isinstance(tool_input, Mapping):
            val = tool_input.get("command")
            if isinstance(val, str):
                command = val
        cval = payload.get("cwd")
        if isinstance(cval, str) and cval.strip():
            raw_cwd = cval

    base_dir = _canonicalize_path(raw_cwd) if raw_cwd else default_dir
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

    effective_dir = _canonicalize_path(current_dir)
    i = 1
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if tok == "-C" and i + 1 < n:
            effective_dir = _canonicalize_path(tokens[i + 1], effective_dir)
            i += 2
            continue
        if tok.startswith("-C") and len(tok) > 2:
            effective_dir = _canonicalize_path(tok[2:], effective_dir)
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
    from .config import load_config, resolve_contained_path
    from .worktree import WorktreeError, resolve_commit_sha

    cfg = load_config(repo_root)
    if not cfg.enforce_hook_before_merge:
        return GuardDecision(allow=True, repo_root=str(repo_root))

    contained = resolve_contained_path(repo_root, cfg.receipt_path)
    if contained is None:
        return GuardDecision(
            allow=False,
            reason=(
                f"ast-merge-gate blocked `git merge {branch_ref}`: configured receipt_path "
                f"{cfg.receipt_path!r} escapes repository root."
            ),
            branch=branch_ref,
            repo_root=str(repo_root),
        )
    _, receipt_file = contained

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
    if "merge" not in command:
        return GuardDecision(allow=True)
    current_dir = _canonicalize_path(start_dir)
    for segment in split_compound_shell_commands(command):
        try:
            tokens = shlex.split(segment)
        except ValueError:
            continue
        tokens = _strip_leading_env_assignments(tokens)
        if not tokens:
            continue

        if tokens[0] == "cd" and len(tokens) >= 2:
            current_dir = _canonicalize_path(tokens[1], current_dir)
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

        from .config import load_config
        from .worktree import WorktreeError, resolve_repo_root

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
    """Evaluate a raw Antigravity, Claude Code, or Gemini CLI hook payload."""
    harness = detect_harness(payload)
    command, start_dir = _extract_command_and_cwd(payload, harness)
    if not command.strip() or "merge" not in command:
        return format_hook_response(harness, GuardDecision(allow=True))
    decision = evaluate_shell_command(command, start_dir)
    return format_hook_response(harness, decision)
