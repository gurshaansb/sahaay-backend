"""
Diff two Need JSON outputs side-by-side.

Use this after a prompt change to see exactly what flipped.
Ignores fields that always change between runs (id, timestamps, durations).

Usage:
    python -m pipeline.diff_needs output/need_OLD.json output/need_NEW.json
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any


# Fields that change every run regardless of prompt — exclude from diff to
# reduce noise. If you want to see them, comment them out here.
NOISE_FIELDS = {
    "id",
    "created_at",
    "updated_at",
    "source.captured_at",
    "source.original_file_ref",  # changes if you rename the sample file
    "provenance.processing_duration_ms",
    "provenance.gemini_model",  # only relevant if explicitly comparing models
    "provenance.pipeline_version",
}


def flatten(obj: Any, prefix: str = "") -> dict[str, Any]:
    """Flatten nested dict to dot-paths. Lists are kept as-is at their path."""
    out: dict[str, Any] = {}
    if isinstance(obj, dict):
        for k, v in obj.items():
            path = f"{prefix}.{k}" if prefix else k
            if isinstance(v, dict):
                out.update(flatten(v, path))
            else:
                out[path] = v
    return out


def render(value: Any, max_len: int = 80) -> str:
    """Render a value for terminal display, truncating long strings."""
    if value is None:
        return "null"
    if isinstance(value, str):
        s = value.replace("\n", "\\n")
        if len(s) > max_len:
            return s[: max_len - 1] + "…"
        return s
    if isinstance(value, list):
        return json.dumps(value, ensure_ascii=False)
    return json.dumps(value, ensure_ascii=False)


def diff(old_path: Path, new_path: Path) -> int:
    """Print a side-by-side diff. Return number of changed fields."""
    old = flatten(json.loads(old_path.read_text(encoding="utf-8")))
    new = flatten(json.loads(new_path.read_text(encoding="utf-8")))

    all_keys = sorted(set(old) | set(new))
    changes: list[tuple[str, Any, Any]] = []
    for k in all_keys:
        if k in NOISE_FIELDS:
            continue
        if old.get(k) != new.get(k):
            changes.append((k, old.get(k), new.get(k)))

    print(f"OLD: {old_path.name}    (prompt: {old.get('provenance.prompt_version', '?')})")
    print(f"NEW: {new_path.name}    (prompt: {new.get('provenance.prompt_version', '?')})")
    print(f"Changed fields: {len(changes)}\n")

    if not changes:
        print("(no differences)")
        return 0

    for path, old_v, new_v in changes:
        print(f"  {path}")
        print(f"    - {render(old_v)}")
        print(f"    + {render(new_v)}")
        print()

    return len(changes)


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit("Usage: python -m pipeline.diff_needs <old.json> <new.json>")
    old_path, new_path = Path(sys.argv[1]), Path(sys.argv[2])
    if not old_path.exists():
        sys.exit(f"Not found: {old_path}")
    if not new_path.exists():
        sys.exit(f"Not found: {new_path}")
    diff(old_path, new_path)
