#!/usr/bin/env python3
"""Upload the founder research view's conference notes to Firestore.

The notes name real people, so they are kept out of this public repo and read by
the server from app_metrics/conference_research (clients have no access; see
firestore.rules). Keep the JSON somewhere private, then:

    python scripts/upload_conference_research.py path/to/conference-research.json [--dry-run]

Uses Application Default Credentials (gcloud auth application-default login).
"""
import argparse
import json
import sys
from pathlib import Path

DOC = ("app_metrics", "conference_research")
PROJECT = "memnon-app"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("json_path", type=Path)
    parser.add_argument("--dry-run", action="store_true", help="validate and summarize without writing")
    args = parser.parse_args()

    data = json.loads(args.json_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        print("error: top level must be an object", file=sys.stderr)
        return 1
    summary = {key: len(value) if isinstance(value, (list, dict)) else 1 for key, value in data.items()}
    print(f"{DOC[0]}/{DOC[1]}: {summary}")
    if args.dry_run:
        return 0

    import firebase_admin
    from firebase_admin import firestore

    firebase_admin.initialize_app(options={"projectId": PROJECT})
    firestore.client().collection(DOC[0]).document(DOC[1]).set(data)
    print("written")
    return 0


if __name__ == "__main__":
    sys.exit(main())
