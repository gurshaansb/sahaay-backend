"""
One-off: create the dev NGO document in Firestore.

Person 2 said: "manually create a fake NGO with id ngo_dev_001". Rather than
clicking through Firebase console, we do it in code so the process is
reproducible and the doc has known, versioned content.

Idempotent — re-running this won't duplicate, it just overwrites. Safe.

Usage:
    export GOOGLE_APPLICATION_CREDENTIALS=secrets/firebase-admin.json
    python -m pipeline.seed_dev_ngo
"""

from __future__ import annotations

import os
import sys
from datetime import datetime, timezone
from pathlib import Path


def main() -> None:
    cred_path = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
    if not cred_path:
        sys.exit("GOOGLE_APPLICATION_CREDENTIALS not set.")
    if not Path(cred_path).exists():
        sys.exit(f"Service account file not found: {cred_path}")

    try:
        import firebase_admin
        from firebase_admin import credentials, firestore
    except ImportError:
        sys.exit("firebase-admin not installed. Run: pip install firebase-admin")

    if not firebase_admin._apps:
        cred = credentials.Certificate(cred_path)
        firebase_admin.initialize_app(cred, {"projectId": "ngo-helper-c784a"})

    db = firestore.client()

    ngo_doc = {
        "ngoId": "ngo_dev_001",
        "name": "Helping Hands Ludhiana",  # Placeholder — Person 4 confirms real name
        "city": "Ludhiana",
        "state": "Punjab",
        "contact": "contact@helpinghands-dev.example",
        "operationalDistricts": ["Ludhiana", "Jalandhar", "Patiala"],
        "createdAt": datetime.now(timezone.utc),
        "isDev": True,  # Flag so Person 2 can filter this out in prod.
    }

    db.collection("ngos").document("ngo_dev_001").set(ngo_doc)
    print("✅ Seeded /ngos/ngo_dev_001")
    print(f"   Name: {ngo_doc['name']}")
    print(f"   City: {ngo_doc['city']}")
    print("   Flagged isDev=true so it can be filtered out of production queries.")


if __name__ == "__main__":
    main()
