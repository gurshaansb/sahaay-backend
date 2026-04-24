"""
Firestore writer — dry-run by default, live write when explicitly enabled.

Modes:
    DRY-RUN (default): prints the Firestore payload, saves to output/ as
        <need_id>.firestore.json. Does not call Firebase. No credentials
        required. Use this to verify adapter output.

    LIVE: actually writes to /needs/{needId} in the Firestore project.
        Requires GOOGLE_APPLICATION_CREDENTIALS env var pointing to a
        service account JSON file, and FIREBASE_LIVE=1 to opt in.

Intentionally NOT auto-detecting credentials. Explicit FIREBASE_LIVE=1
opt-in prevents "oops I wrote 50 test docs to the real DB while debugging".

Usage (dry-run, always safe):
    python -m pipeline.firestore_write output/need_XYZ.json

Usage (live write):
    export GOOGLE_APPLICATION_CREDENTIALS=/path/to/service-account.json
    export FIREBASE_LIVE=1
    python -m pipeline.firestore_write output/need_XYZ.json
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime
from pathlib import Path

from pydantic import ValidationError

from pipeline.firestore_adapter import (
    need_to_firestore_dict,
    validate_mandatory_fields,
)
from schema.need import Need


# Hardcoded project config. Move to env vars or config file once we have
# multi-environment (dev/prod) concerns. For hackathon: inline is fine.
NGO_ID = "ngo_dev_001"  # Agreed with Person 2. Real NGO doc exists in /ngos.
FIREBASE_PROJECT_ID = "ngo-helper-c784a"
OUTPUT_DIR = Path(__file__).parent.parent / "output"


# ---------- JSON serialization helper ----------

def _json_default(obj):
    """Make datetimes JSON-serializable for dry-run preview output."""
    if isinstance(obj, datetime):
        return obj.isoformat()
    raise TypeError(f"Not JSON-serializable: {type(obj).__name__}")


# ---------- Live writer ----------

def write_to_firestore(doc: dict, need_id: str) -> None:
    """Live write to Firestore /needs/{need_id}. Requires firebase-admin installed."""
    try:
        import firebase_admin
        from firebase_admin import credentials, firestore
    except ImportError:
        sys.exit(
            "firebase-admin not installed. Run: pip install firebase-admin\n"
            "Or unset FIREBASE_LIVE to stay in dry-run mode."
        )

    cred_path = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
    if not cred_path:
        sys.exit(
            "GOOGLE_APPLICATION_CREDENTIALS not set. Point it at your Firebase\n"
            "service account JSON file, or unset FIREBASE_LIVE for dry-run."
        )
    if not Path(cred_path).exists():
        sys.exit(f"Service account file not found: {cred_path}")

    # Idempotent init — safe to call multiple times across runs.
    if not firebase_admin._apps:
        cred = credentials.Certificate(cred_path)
        firebase_admin.initialize_app(cred, {"projectId": FIREBASE_PROJECT_ID})

    db = firestore.client()
    # Use our ULID as the document ID. Deterministic, sortable, collision-free.
    db.collection("needs").document(need_id).set(doc)


# ---------- CLI ----------

def push(need_json_path: Path, ngo_id: str = NGO_ID) -> None:
    """End-to-end: load Need JSON → adapt → validate → dry-run or write."""
    if not need_json_path.exists():
        sys.exit(f"Need JSON not found: {need_json_path}")

    raw = json.loads(need_json_path.read_text(encoding="utf-8"))
    try:
        need = Need.model_validate(raw)
    except ValidationError as e:
        sys.exit(f"JSON doesn't match Need schema (stale file?):\n{e}")

    doc = need_to_firestore_dict(need, ngo_id=ngo_id)

    missing = validate_mandatory_fields(doc)
    if missing:
        print(f"⚠️  Missing/invalid mandatory fields: {', '.join(missing)}")
        print("    This write would fail Person 2's matching engine.")
        print("    (In live mode, we'd abort here. In dry-run, continuing anyway.)")
        print()

    live = os.environ.get("FIREBASE_LIVE") == "1"
    mode = "LIVE" if live else "DRY-RUN"
    print(f"=== Firestore write [{mode}] ===")
    print(f"  project: {FIREBASE_PROJECT_ID}")
    print(f"  collection: /needs")
    print(f"  document id: {need.id}")
    print()

    if live:
        if missing:
            sys.exit("Aborting live write because mandatory fields are missing.")
        write_to_firestore(doc, need.id)
        print(f"✅ Wrote /needs/{need.id}")
    else:
        preview_path = OUTPUT_DIR / f"{need.id}.firestore.json"
        preview_path.write_text(
            json.dumps(doc, indent=2, ensure_ascii=False, default=_json_default),
            encoding="utf-8",
        )
        print(f"Preview saved: {preview_path}")
        print()
        print("--- Payload (first 40 lines) ---")
        pretty = json.dumps(doc, indent=2, ensure_ascii=False, default=_json_default)
        for line in pretty.splitlines()[:40]:
            print(line)
        remaining = len(pretty.splitlines()) - 40
        if remaining > 0:
            print(f"... ({remaining} more lines in {preview_path.name})")
        print()
        print("To actually write to Firestore:")
        print("  export GOOGLE_APPLICATION_CREDENTIALS=/path/to/service-account.json")
        print("  export FIREBASE_LIVE=1")
        print(f"  python -m pipeline.firestore_write {need_json_path}")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("Usage: python -m pipeline.firestore_write <path_to_need_json>")
    push(Path(sys.argv[1]))
