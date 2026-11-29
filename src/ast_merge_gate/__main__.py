"""Allow invoking ast-merge-gate via ``python -m ast_merge_gate``."""
from __future__ import annotations

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
