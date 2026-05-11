#!/usr/bin/env python3
"""Normalize bells/soundscapes docs: name = file stem; replace legacy path-based doc IDs."""

import json
import logging
import os
import sys
from pathlib import Path

from dotenv import load_dotenv
from google.cloud import firestore
from google.oauth2 import service_account

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
logger = logging.getLogger(__name__)

COLLECTIONS = ("bells", "soundscapes")
FIRESTORE_BATCH_LIMIT = 500


def _credentials():
    raw = os.environ.get("GOOGLE_SERVICE_ACCOUNT_KEY")
    if not raw:
        logger.error("GOOGLE_SERVICE_ACCOUNT_KEY is not set")
        sys.exit(1)
    info = json.loads(raw.strip())
    creds = service_account.Credentials.from_service_account_info(info)
    return creds, info.get("project_id")


def _migrate_collection(db: firestore.Client, coll_name: str) -> None:
    col = db.collection(coll_name)
    batch = db.batch()
    ops = 0
    re_id_count = 0
    rename_only_count = 0
    skipped = 0

    def flush():
        nonlocal batch, ops
        if ops:
            batch.commit()
            batch = db.batch()
            ops = 0

    for snap in col.stream():
        doc_id = snap.id
        data = dict(snap.to_dict() or {})
        name_val = data.get("name", "")
        if not isinstance(name_val, str):
            name_val = str(name_val) if name_val is not None else ""

        legacy_id = "__" in doc_id
        if name_val:
            new_name = Path(name_val).stem
            name_changed = new_name != name_val
        else:
            new_name = data.get("name") or ""
            name_changed = False

        add_ops = 2 if legacy_id else (1 if name_changed else 0)
        if add_ops and ops + add_ops > FIRESTORE_BATCH_LIMIT:
            flush()

        if legacy_id:
            out = dict(data)
            if name_val:
                out["name"] = new_name
            new_ref = col.document()
            batch.set(new_ref, out)
            batch.delete(snap.reference)
            ops += 2
            re_id_count += 1
        elif name_changed:
            batch.update(snap.reference, {"name": new_name})
            ops += 1
            rename_only_count += 1
        else:
            skipped += 1

    flush()
    logger.info(
        "%r: re-identified %s docs, renamed-only %s, skipped %s",
        coll_name,
        re_id_count,
        rename_only_count,
        skipped,
    )


def main():
    creds, project_id = _credentials()
    if not project_id:
        logger.error("Service account JSON is missing project_id")
        sys.exit(1)

    db = firestore.Client(credentials=creds, project=project_id)
    for coll in COLLECTIONS:
        _migrate_collection(db, coll)


if __name__ == "__main__":
    main()
