import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import uuid
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlparse

import google.auth
from dotenv import load_dotenv
from flask import Flask, jsonify, request
from flask_cors import CORS
from google.cloud import firestore, storage
from google.oauth2 import service_account

load_dotenv()

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

THIRTY_MINUTES_SEC = 30 * 60
CONCURRENT_FRAGMENTS = max(1, int(os.environ.get("CONCURRENT_FRAGMENTS", "16")))
# Max UTF-8 bytes for stored title / filename stem (leave headroom under common 255-byte limits).
MAX_YOUTUBE_NAME_UTF8_BYTES = max(32, int(os.environ.get("MAX_YOUTUBE_NAME_UTF8_BYTES", "200")))

GCP_BUCKET = os.environ.get("GCP_PUBLIC_BUCKET", "meditate-now-public")
GCP_SOUNDSCAPE_PREFIX = "custom_soundscapes"
FIRESTORE_COLLECTION = "custom_soundscapes"
FIRESTORE_BELLS = "bells"
FIRESTORE_SOUNDSCAPES = "soundscapes"

app = Flask(__name__)

# CORS: set CORS_ORIGINS to a comma-separated list (e.g. https://app.example.com,http://localhost:3000).
# Omit or use * to allow any origin (fine for open APIs; tighten if you expose sensitive actions).
_cors = (os.environ.get("CORS_ORIGINS") or "*").strip()
if _cors == "*" or not _cors:
    CORS(app)
else:
    CORS(app, origins=[o.strip() for o in _cors.split(",") if o.strip()])


@lru_cache(maxsize=1)
def _gcp_credentials_and_project():
    """Credentials for Firestore / GCS: optional JSON key env, else Application Default Credentials."""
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
            "Could not determine GCP project id. On Cloud Run this is usually automatic; "
            "locally set GOOGLE_CLOUD_PROJECT or GOOGLE_APPLICATION_CREDENTIALS, "
            "or set GOOGLE_SERVICE_ACCOUNT_KEY (JSON with project_id)."
        )
    return credentials, project_id


def _firestore_db():
    creds, project_id = _gcp_credentials_and_project()
    return firestore.Client(credentials=creds, project=project_id)


def _doc_to_item(snapshot: firestore.DocumentSnapshot) -> dict:
    data = snapshot.to_dict() or {}
    return {"id": snapshot.id, **data}


def _meditation_sound_sort_key(item: dict) -> str:
    name = item.get("name")
    if isinstance(name, str) and name.strip():
        return name.lower()
    link = item.get("link")
    if isinstance(link, str) and link.strip():
        return link.lower()
    return str(item.get("id", "")).lower()


def _fetch_sorted_collection(db, collection_name: str) -> list:
    items = [_doc_to_item(s) for s in db.collection(collection_name).stream()]
    items.sort(key=_meditation_sound_sort_key)
    return items


def _storage_client():
    creds, project_id = _gcp_credentials_and_project()
    return storage.Client(credentials=creds, project=project_id)


def _is_youtube_url(url: str) -> bool:
    try:
        parsed = urlparse(url.strip())
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return False
        host = parsed.hostname.lower() if parsed.hostname else ""
        if host == "youtu.be":
            return True
        if host.endswith(".youtube.com"):
            return True
        return False
    except Exception:
        return False


def _resolve_yt_dlp() -> str:
    env = os.environ.get("YT_DLP_PATH")
    if env:
        return env
    found = shutil.which("yt-dlp")
    if found:
        return found
    sibling = Path(sys.executable).resolve().parent / "yt-dlp"
    if sibling.is_file():
        return str(sibling)
    raise FileNotFoundError(
        "yt-dlp executable not found. Install yt-dlp (e.g. pip install yt-dlp) "
        "or set YT_DLP_PATH to the binary."
    )


_FILENAME_INVALID_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def _truncate_utf8_bytes(s: str, max_bytes: int) -> str:
    encoded = s.encode("utf-8")
    if len(encoded) <= max_bytes:
        return s
    out: list[str] = []
    size = 0
    for ch in s:
        chunk = ch.encode("utf-8")
        if size + len(chunk) > max_bytes:
            break
        out.append(ch)
        size += len(chunk)
    return "".join(out)


def _sanitize_filename_stem(raw: str) -> str:
    s = raw.strip()
    s = _FILENAME_INVALID_RE.sub("_", s)
    s = re.sub(r"\s+", " ", s).strip()
    s = s.rstrip(". ")
    return s or "YouTube_audio"


def _youtube_filename_stem(url: str) -> str:
    """Video title as shown on YouTube, safe for use as a filename stem (truncated)."""
    binary = _resolve_yt_dlp()
    cmd = [
        binary,
        "--no-progress",
        "--skip-download",
        "--print",
        "%(title)s",
        url,
    ]
    try:
        completed = subprocess.run(cmd, check=True, capture_output=True, text=True)
    except (subprocess.CalledProcessError, FileNotFoundError):
        logger.warning("Could not fetch YouTube title for %s", url, exc_info=True)
        return _sanitize_filename_stem("YouTube_audio")
    raw = (completed.stdout or "").strip()
    if not raw:
        return _sanitize_filename_stem("YouTube_audio")
    title_line = raw.splitlines()[0].strip()
    stem = _sanitize_filename_stem(title_line)
    return _truncate_utf8_bytes(stem, MAX_YOUTUBE_NAME_UTF8_BYTES)


def _download_first_30_min_mp3(url: str, job_id: str, output_dir: Path) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    logger.info(
        "Downloading with concurrent_fragments=%s (--concurrent-fragments)",
        CONCURRENT_FRAGMENTS,
    )
    binary = _resolve_yt_dlp()
    outtmpl = str(output_dir / f"{job_id}.%(ext)s")
    cmd = [
        binary,
        "--no-progress",
        "--concurrent-fragments",
        str(CONCURRENT_FRAGMENTS),
        "-x",
        "--audio-format",
        "mp3",
        "--audio-quality",
        "192K",
        "--download-sections",
        f"*0-{THIRTY_MINUTES_SEC}",
        "--force-keyframes-at-cuts",
        "--restrict-filenames",
        "-o",
        outtmpl,
        url,
    ]
    subprocess.run(cmd, check=True, capture_output=True, text=True)
    out_path = output_dir / f"{job_id}.mp3"
    if not out_path.is_file():
        raise FileNotFoundError(f"Expected output file missing after download: {out_path}")
    return out_path


def _public_gcs_url(bucket: str, blob_name: str) -> str:
    return f"https://storage.googleapis.com/{bucket}/{blob_name}"


def _upload_soundscape_mp3(local_path: Path, job_id: str) -> str:
    blob_name = f"{GCP_SOUNDSCAPE_PREFIX}/{job_id}.mp3"
    client = _storage_client()
    bucket = client.bucket(GCP_BUCKET)
    blob = bucket.blob(blob_name)
    blob.upload_from_filename(str(local_path), content_type="audio/mpeg")
    return _public_gcs_url(GCP_BUCKET, blob_name)


def _background_download(url: str, job_id: str) -> None:
    db = None
    doc_ref = None
    try:
        db = _firestore_db()
        doc_ref = db.collection(FIRESTORE_COLLECTION).document(job_id)
        name_stem = _youtube_filename_stem(url)
        doc_ref.set(
            {
                "link": url,
                "status": "pending",
                "media_url": None,
                "name": name_stem,
            }
        )

        with tempfile.TemporaryDirectory(prefix=f"soundscape_{job_id}_") as tmp:
            output_dir = Path(tmp)
            mp3_path = _download_first_30_min_mp3(url, job_id, output_dir)
            media_url = _upload_soundscape_mp3(mp3_path, job_id)

            doc_ref.set(
                {
                    "link": url,
                    "status": "success",
                    "media_url": media_url,
                    "name": name_stem,
                }
            )

        logger.info("Finished download and upload for %s (%s)", url, job_id)
    except subprocess.CalledProcessError as e:
        logger.error(
            "yt-dlp failed (exit %s) for %s: %s",
            e.returncode,
            url,
            (e.stderr or e.stdout or "").strip(),
        )
        if doc_ref is not None:
            doc_ref.update({"status": "failed"})
    except Exception:
        logger.exception("Download or upload failed for %s", url)
        if doc_ref is not None:
            try:
                doc_ref.update({"status": "failed"})
            except Exception:
                logger.exception("Could not write failed status to Firestore")


@app.route("/meditation-sounds", methods=["GET"])
def meditation_sounds():
    try:
        db = _firestore_db()
    except ValueError as e:
        return jsonify({"error": str(e)}), 500
    return jsonify(
        {
            "bells": _fetch_sorted_collection(db, FIRESTORE_BELLS),
            "custom_soundscapes": _fetch_sorted_collection(db, FIRESTORE_COLLECTION),
            "soundscapes": _fetch_sorted_collection(db, FIRESTORE_SOUNDSCAPES),
        }
    )


@app.route("/download-sound", methods=["POST"])
def download_sound():
    payload = request.get_json(silent=True) or {}
    url = payload.get("url") or request.form.get("url")
    if not url or not isinstance(url, str):
        return jsonify({"error": "Missing or invalid `url`"}), 400
    if not _is_youtube_url(url):
        return jsonify({"error": "URL must be a YouTube link"}), 400

    job_id = str(uuid.uuid4())
    thread = threading.Thread(target=_background_download, args=(url, job_id), daemon=True)
    thread.start()

    return (
        jsonify(
            {
                "status": "accepted",
                "message": "Download started in the background.",
                "id": job_id,
            }
        ),
        201,
    )


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5005")), debug=os.environ.get("FLASK_DEBUG") == "1")
