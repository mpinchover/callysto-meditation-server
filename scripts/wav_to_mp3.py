#!/usr/bin/env python3
"""Convert bells sound objects in GCS from WAV (etc.) to MP3 and point Firestore at the new object.

Requires: ffmpeg on PATH, GCP credentials (GOOGLE_SERVICE_ACCOUNT_KEY or ADC), and
network access to Firestore / Cloud Storage.

Usage:
  python scripts/wav_to_mp3.py           # convert all non-mp3 bells
  python scripts/wav_to_mp3.py --dry-run
  python scripts/wav_to_mp3.py --limit 3
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import unquote, urlparse

from dotenv import load_dotenv
import google.auth
from google.cloud import firestore, storage
from google.oauth2 import service_account

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
logger = logging.getLogger(__name__)

BUCKET_NAME = os.environ.get("GCP_PUBLIC_BUCKET", "meditate-now-public")
FIRESTORE_BELLS = "bells"


def _credentials_and_project():
    raw = os.environ.get("GOOGLE_SERVICE_ACCOUNT_KEY")
    if raw and raw.strip():
        info = json.loads(raw.strip())
        creds = service_account.Credentials.from_service_account_info(info)
        project_id = info.get("project_id")
        return creds, project_id

    credentials, project_id = google.auth.default()
    if not project_id:
        project_id = (
            os.environ.get("GOOGLE_CLOUD_PROJECT")
            or os.environ.get("GCP_PROJECT")
            or os.environ.get("GCLOUD_PROJECT")
        )
    if not project_id:
        raise ValueError(
            "Could not determine GCP project id. Set GOOGLE_CLOUD_PROJECT or "
            "GOOGLE_SERVICE_ACCOUNT_KEY (JSON with project_id)."
        )
    return credentials, project_id


def _public_gcs_url(bucket: str, blob_name: str) -> str:
    return f"https://storage.googleapis.com/{bucket}/{blob_name}"


def _blob_name_from_public_gcs_url(url: str, bucket: str) -> str | None:
    try:
        u = urlparse(url)
        if u.scheme not in ("http", "https") or u.netloc != "storage.googleapis.com":
            return None
        path = u.path.lstrip("/")
        prefix = f"{bucket}/"
        if not path.startswith(prefix):
            return None
        return unquote(path[len(prefix) :])
    except Exception:
        return None


def _ensure_ffmpeg() -> None:
    if not shutil.which("ffmpeg"):
        logger.error("ffmpeg not found on PATH; install ffmpeg to convert audio.")
        sys.exit(1)


def _convert_to_mp3(src: Path, dst: Path) -> None:
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(src),
        "-codec:a",
        "libmp3lame",
        "-b:a",
        "192k",
        str(dst),
    ]
    subprocess.run(cmd, check=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="Convert bells in GCS to MP3 and update Firestore.")
    parser.add_argument("--dry-run", action="store_true", help="Log actions only; no GCS/Firestore writes.")
    parser.add_argument("--limit", type=int, default=0, help="Max documents to process (0 = no limit).")
    args = parser.parse_args()

    _ensure_ffmpeg()

    try:
        creds, project_id = _credentials_and_project()
    except (ValueError, json.JSONDecodeError) as e:
        logger.error("%s", e)
        sys.exit(1)

    if not project_id:
        logger.error("Missing project_id")
        sys.exit(1)

    db = firestore.Client(credentials=creds, project=project_id)
    st = storage.Client(credentials=creds, project=project_id)
    bucket = st.bucket(BUCKET_NAME)

    processed = 0
    skipped = 0
    errors = 0

    for snap in db.collection(FIRESTORE_BELLS).stream():
        if args.limit and processed >= args.limit:
            break

        doc_id = snap.id
        data = snap.to_dict() or {}
        media_url = data.get("media_url")
        if not isinstance(media_url, str) or not media_url.strip():
            logger.warning("[%s] skip: missing media_url", doc_id)
            skipped += 1
            continue

        blob_name = _blob_name_from_public_gcs_url(media_url.strip(), BUCKET_NAME)
        if not blob_name:
            logger.warning("[%s] skip: media_url not in this bucket (%s)", doc_id, media_url[:80])
            skipped += 1
            continue

        if not blob_name.startswith("bells/"):
            logger.warning("[%s] skip: not under bells/ (%s)", doc_id, blob_name)
            skipped += 1
            continue

        if blob_name.lower().endswith(".mp3"):
            logger.info("[%s] already mp3: %s", doc_id, blob_name)
            skipped += 1
            continue

        new_blob_name = str(Path(blob_name).with_suffix(".mp3"))
        if new_blob_name == blob_name:
            skipped += 1
            continue

        logger.info("[%s] %s -> %s", doc_id, blob_name, new_blob_name)

        if args.dry_run:
            processed += 1
            continue

        src_blob = bucket.blob(blob_name)
        if not src_blob.exists():
            logger.error("[%s] source missing in GCS: %s", doc_id, blob_name)
            errors += 1
            continue

        try:
            with tempfile.TemporaryDirectory() as tmp:
                tmp = Path(tmp)
                ext = Path(blob_name).suffix or ".wav"
                local_src = tmp / f"src{ext}"
                local_mp3 = tmp / "out.mp3"
                src_blob.download_to_filename(str(local_src))
                _convert_to_mp3(local_src, local_mp3)

                dst_blob = bucket.blob(new_blob_name)
                dst_blob.upload_from_filename(str(local_mp3), content_type="audio/mpeg")

                new_url = _public_gcs_url(BUCKET_NAME, new_blob_name)
                update: dict = {"media_url": new_url, "name": new_blob_name}
                snap.reference.update(update)

                if new_blob_name != blob_name:
                    src_blob.delete()

                logger.info("[%s] done", doc_id)
                processed += 1
        except subprocess.CalledProcessError as e:
            logger.error("[%s] ffmpeg failed for %s: %s", doc_id, blob_name, e)
            errors += 1
        except Exception as e:
            logger.exception("[%s] failed: %s", doc_id, e)
            errors += 1

    logger.info(
        "Finished: processed=%s skipped=%s errors=%s dry_run=%s",
        processed,
        skipped,
        errors,
        args.dry_run,
    )
    if errors:
        sys.exit(1)


if __name__ == "__main__":
    main()
