#!/usr/bin/env python3
"""Optional cross-harness PreToolUse receipt guard for git merge and git push commands."""
from __future__ import annotations

import json
import sys
from pathlib import Path

_SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from ast_merge_gate.adapters import (  # noqa: E402
    GuardDecision,
    detect_harness,
    evaluate_hook_payload,
    format_hook_response,
)


def main() -> int:
    """Read a PreToolUse JSON payload from stdin and print the harness verdict."""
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
        response = evaluate_hook_payload(payload)
    except Exception:
        harness = detect_harness(payload)
        response = format_hook_response(harness, GuardDecision(allow=True))

    print(json.dumps(response))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
