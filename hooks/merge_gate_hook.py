#!/usr/bin/env python3
"""Optional cross-harness PreToolUse/BeforeTool receipt guard for git merge commands."""
from __future__ import annotations

import json
import sys
from pathlib import Path

_SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

import ast_merge_gate.adapters as adapters  # noqa: E402


def main() -> int:
    """Read a hook JSON payload from stdin and print the harness verdict."""
    raw = sys.stdin.read()
    if not raw.strip():
        print(json.dumps({"decision": "allow"}))
        return 0
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        print(json.dumps({"decision": "allow"}))
        return 0
    if not isinstance(payload, dict):
        print(json.dumps({"decision": "allow"}))
        return 0

    try:
        response = adapters.evaluate_hook_payload(payload)
    except Exception:
        harness = adapters.detect_harness(payload)
        response = adapters.format_hook_response(harness, adapters.GuardDecision(allow=True))

    print(json.dumps(response))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
