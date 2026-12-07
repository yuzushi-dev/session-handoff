#!/usr/bin/env python3
"""Build the minimal Codex plugin payload from an explicit allowlist.

Codex installs the whole ref its marketplace points at and does not honor
``.codexignore``, so the full repository (benchmarks, tests, docs, UI sources,
promo media, npm scripts) would land in the plugin cache.  This builds the
payload the Codex plugin reads at runtime from files tracked in git at ``HEAD``
and, with ``--commit-branch``, records it as one commit per version on a local
orphan ``codex-plugin`` branch plus a local ``codex-v<version>`` tag.  It never
pushes.  The engine is shared with ``build_claude_payload.py``.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_ENGINE = Path(__file__).resolve().with_name("build_claude_payload.py")
_spec = importlib.util.spec_from_file_location("build_claude_payload", _ENGINE)
engine = importlib.util.module_from_spec(_spec)
sys.modules.setdefault("build_claude_payload", engine)
_spec.loader.exec_module(engine)

TARGET = engine.CODEX
ALLOWLIST = TARGET.allowlist
PayloadError = engine.PayloadError


def resolve_allowlist(root: Path) -> list[str]:
    return engine.resolve_allowlist(root, TARGET)


def build_payload(root: Path, out: Path) -> list[str]:
    return engine.build_payload(root, out, TARGET)


def commit_branch(root: Path, payload: Path, files: list[str], branch: str, tag: str | None) -> dict[str, str]:
    return engine.commit_branch(root, payload, files, branch, tag, TARGET)


def main(argv: list[str] | None = None) -> int:
    return engine.main(argv, TARGET)


if __name__ == "__main__":
    raise SystemExit(main())
