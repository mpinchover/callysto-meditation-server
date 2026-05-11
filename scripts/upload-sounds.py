#!/usr/bin/env python3
"""Sync GCS objects under bells/ and soundscapes/ into matching Firestore collections."""

import json
import logging
import os
import sys
from pathlib import Path

from dotenv import load_dotenv
from google.cloud import firestore, storage
from google.oauth2 import service_account

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
logger = logging.getLogger(__name__)

BUCKET_NAME = os.environ.get("GCP_PUBLIC_BUCKET", "meditate-now-public")
COLLECTION_PREFIXES = ("bells", "soundscapes")
FIRESTORE_BATCH_LIMIT = 500


def _credentials():
    raw = os.environ.get("GOOGLE_SERVICE_ACCOUNT_KEY")
    if not raw:
        logger.error("GOOGLE_SERVICE_ACCOUNT_KEY is not set")
        sys.exit(1)
    info = json.loads(raw.strip())
    creds = service_account.Credentials.from_service_account_info(info)
    return creds, info.get("project_id")


def _public_gcs_url(bucket: str, blob_name: str) -> str:
    return f"https://storage.googleapis.com/{bucket}/{blob_name}"


def _doc_id_for_blob(blob_name: str) -> str:
    """Firestore doc IDs cannot contain forward slashes."""
    return blob_name.replace("/", "__")


def _iter_sound_blobs(client: storage.Client, prefix: str):
    bucket = client.bucket(BUCKET_NAME)
    for blob in bucket.list_blobs(prefix=f"{prefix}/"):
        if blob.name.endswith("/"):
            continue
        if not blob.name.startswith(f"{prefix}/"):
            continue
        yield blob


def sync():
    creds, project_id = _credentials()
    if not project_id:
        logger.error("Service account JSON is missing project_id")
        sys.exit(1)

    storage_client = storage.Client(credentials=creds, project=project_id)
    db = firestore.Client(credentials=creds, project=project_id)

    for coll in COLLECTION_PREFIXES:
        batch = db.batch()
        pending = 0
        count = 0
        for blob in _iter_sound_blobs(storage_client, coll):
            media_url = _public_gcs_url(BUCKET_NAME, blob.name)
            doc_ref = db.collection(coll).document(_doc_id_for_blob(blob.name))
            batch.set(
                doc_ref,
                {
                    "media_url": media_url,
                    "name": blob.name,
                },
            )
            pending += 1
            count += 1
            if pending >= FIRESTORE_BATCH_LIMIT:
                batch.commit()
                batch = db.batch()
                pending = 0
        if pending:
            batch.commit()
        logger.info("Wrote %s documents to collection %r", count, coll)


if __name__ == "__main__":
    sync()
