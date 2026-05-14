import json
import os
import shutil
import subprocess
import tempfile
import uuid
from functools import lru_cache
from pathlib import Path
from urllib.parse import unquote, urlparse

import google.auth
from dotenv import load_dotenv
from flask import Flask, jsonify, request
from flask_cors import CORS
from google.cloud import firestore, storage
from google.oauth2 import service_account

load_dotenv()

FIRESTORE_COLLECTION = "custom_soundscapes"
FIRESTORE_BELLS = "bells"
FIRESTORE_SOUNDSCAPES = "soundscapes"

GCP_BUCKET = os.environ.get("GCP_PUBLIC_BUCKET", "meditate-now-public")
GCP_CUSTOM_SOUNDSCAPE_PREFIX = "custom_soundscapes"

# Longest segment kept from each upload (seconds).
MAX_UPLOAD_AUDIO_SECONDS = 600

# Allowed uploads (extension -> Content-Type when browser sends octet-stream).
_AUDIO_EXT_TO_TYPE: dict[str, str] = {
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
}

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
    """Credentials for Firestore: optional JSON key env, else Application Default Credentials."""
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


def _storage_client():
    creds, project_id = _gcp_credentials_and_project()
    return storage.Client(credentials=creds, project=project_id)


def _public_gcs_url(bucket: str, blob_name: str) -> str:
    return f"https://storage.googleapis.com/{bucket}/{blob_name}"


def _blob_name_from_public_gcs_url(url: str, bucket: str) -> str | None:
    """Parse `https://storage.googleapis.com/<bucket>/<blob>` into blob object path."""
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


def _display_name_from_upload(filename: str) -> str:
    base = Path(filename).name
    base = base.replace("\x00", "").strip()
    return base if base else "audio"


def _normalize_extension(filename: str) -> str | None:
    ext = Path(filename).suffix.lower()
    return ext if ext in _AUDIO_EXT_TO_TYPE else None


def _content_type_for_upload(filename: str, mimetype: str | None) -> str:
    ext = Path(filename).suffix.lower()
    if ext in _AUDIO_EXT_TO_TYPE:
        if mimetype and mimetype != "application/octet-stream":
            return mimetype
        return _AUDIO_EXT_TO_TYPE[ext]
    if mimetype and mimetype.startswith("audio/"):
        return mimetype
    return "application/octet-stream"


def _ffmpeg_truncate_to_max_duration(src: Path, dst: Path, ext: str, max_seconds: int) -> None:
    """Trim audio to the first `max_seconds` using ffmpeg (stream copy, then re-encode on failure)."""
    base = [
        "ffmpeg",
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(src),
        "-t",
        str(max_seconds),
    ]
    try:
        subprocess.run(
            [*base, "-c", "copy", str(dst)],
            check=True,
            capture_output=True,
            timeout=600,
        )
        return
    except subprocess.CalledProcessError:
        pass
    if ext == ".mp3":
        enc = ["-c:a", "libmp3lame", "-q:a", "4"]
    else:
        enc = []
    subprocess.run(
        [*base, *enc, str(dst)],
        check=True,
        capture_output=True,
        timeout=600,
    )


def _write_upload_to_temp_and_truncate(fs, ext: str) -> Path:
    """Spool multipart stream to a temp file, replace with ffmpeg-trimmed output (same suffix)."""
    with tempfile.NamedTemporaryFile(suffix=ext, delete=False) as tmp_in:
        shutil.copyfileobj(fs.stream, tmp_in, length=1024 * 1024)
        in_path = Path(tmp_in.name)
    out_path: Path | None = None
    try:
        fd, out_name = tempfile.mkstemp(suffix=ext)
        os.close(fd)
        out_path = Path(out_name)
        _ffmpeg_truncate_to_max_duration(in_path, out_path, ext, MAX_UPLOAD_AUDIO_SECONDS)
        in_path.unlink(missing_ok=True)
        result = out_path
        out_path = None
        return result
    except Exception:
        if out_path is not None:
            out_path.unlink(missing_ok=True)
        in_path.unlink(missing_ok=True)
        raise


def _multipart_audio_files():
    """Collect FileStorage parts from common field names."""
    for field in ("files", "audio", "file"):
        parts = request.files.getlist(field)
        if parts:
            return [p for p in parts if p.filename]
    return []


def _doc_to_item(snapshot: firestore.DocumentSnapshot) -> dict:
    data = snapshot.to_dict() or {}
    return {"id": snapshot.id, **data}


def _valid_custom_soundscape_doc_id(doc_id: str) -> bool:
    """Reject empty or path-like ids; Firestore allows many characters — keep URL-safe."""
    if not doc_id or len(doc_id) > 128:
        return False
    if "/" in doc_id or doc_id in (".", ".."):
        return False
    return True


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


def _valid_firebase_uid(raw: str | None) -> str | None:
    """Firebase Auth uid: non-empty string, max 128 chars (Firebase limit)."""
    if not raw or not isinstance(raw, str):
        return None
    uid = raw.strip()
    if not uid or len(uid) > 128:
        return None
    return uid


def _custom_soundscape_public(item: dict) -> dict:
    """Omit server-only owner field from API payloads."""
    return {k: v for k, v in item.items() if k != "firebase_uid"}


def _fetch_custom_soundscapes_for_user(db, firebase_uid: str | None) -> list:
    if not firebase_uid:
        return []
    col = db.collection(FIRESTORE_COLLECTION)
    items = [_doc_to_item(s) for s in col.where("firebase_uid", "==", firebase_uid).stream()]
    items.sort(key=_meditation_sound_sort_key)
    return [_custom_soundscape_public(i) for i in items]


@app.route("/meditation-sounds", methods=["GET"])
def meditation_sounds():
    try:
        db = _firestore_db()
    except ValueError as e:
        return jsonify({"error": str(e)}), 500
    uid = _valid_firebase_uid(request.args.get("firebase_uid"))
    custom = _fetch_custom_soundscapes_for_user(db, uid)
    return jsonify(
        {
            "bells": _fetch_sorted_collection(db, FIRESTORE_BELLS),
            "custom_soundscapes": custom,
            "soundscapes": _fetch_sorted_collection(db, FIRESTORE_SOUNDSCAPES),
        }
    )


@app.route("/upload-audio", methods=["POST"])
def upload_audio():
    """Multipart body: one or more MP3/WAV files under field name `files` (or `audio` / `file`).
    Each file is trimmed to the first 10 minutes before upload to storage."""
    parts = _multipart_audio_files()
    if not parts:
        return jsonify({"error": "No audio files found. Use multipart field `files` (multiple allowed)."}), 400

    firebase_uid = _valid_firebase_uid(request.form.get("firebase_uid"))
    if not firebase_uid:
        return jsonify({"error": "Field `firebase_uid` (Firebase Auth user id) is required."}), 400

    try:
        db = _firestore_db()
        st = _storage_client()
    except ValueError as e:
        return jsonify({"error": str(e)}), 500

    bucket = st.bucket(GCP_BUCKET)
    col = db.collection(FIRESTORE_COLLECTION)
    created: list[dict] = []
    errors: list[dict] = []

    for fs in parts:
        filename = fs.filename or ""
        ext = _normalize_extension(filename)
        if not ext:
            errors.append(
                {
                    "filename": filename,
                    "error": f"Unsupported type (allowed: {', '.join(sorted(_AUDIO_EXT_TO_TYPE))})",
                }
            )
            continue

        doc_id = str(uuid.uuid4())
        blob_name = f"{GCP_CUSTOM_SOUNDSCAPE_PREFIX}/{doc_id}{ext}"
        display_name = _display_name_from_upload(filename)
        content_type = _content_type_for_upload(filename, fs.mimetype)

        blob = bucket.blob(blob_name)
        trimmed_path: Path | None = None
        try:
            try:
                trimmed_path = _write_upload_to_temp_and_truncate(fs, ext)
            except FileNotFoundError:
                errors.append(
                    {
                        "filename": filename,
                        "error": "ffmpeg is required to cap uploads at 10 minutes but was not found on PATH",
                    }
                )
                continue
            except subprocess.CalledProcessError as e:
                err = (e.stderr or b"").decode(errors="replace").strip() or str(e)
                errors.append({"filename": filename, "error": f"Audio trim failed: {err}"})
                continue
            blob.upload_from_filename(str(trimmed_path), content_type=content_type)
        except Exception as e:
            errors.append({"filename": filename, "error": f"Upload failed: {e}"})
            continue
        finally:
            if trimmed_path is not None:
                trimmed_path.unlink(missing_ok=True)

        media_url = _public_gcs_url(GCP_BUCKET, blob_name)
        # Client treats custom_soundscapes as playable when status is success (matches YouTube pipeline).
        payload = {
            "media_url": media_url,
            "name": display_name,
            "status": "success",
            "firebase_uid": firebase_uid,
        }
        try:
            col.document(doc_id).set(payload)
        except Exception as e:
            errors.append({"filename": filename, "error": f"Firestore failed: {e}"})
            try:
                blob.delete()
            except Exception:
                pass
            continue

        created.append(_custom_soundscape_public({"id": doc_id, **payload}))

    if not created and errors:
        return jsonify({"error": "No files could be uploaded", "details": errors}), 400
    status = 201 if created and not errors else 207
    return jsonify({"created": created, "errors": errors}), status


@app.route("/custom-soundscape/<doc_id>", methods=["PATCH", "PUT"])
def patch_custom_soundscape(doc_id: str):
    """Rename: JSON body `{ "name": "New title" }`. `PUT` is an alias of `PATCH`."""
    if not _valid_custom_soundscape_doc_id(doc_id):
        return jsonify({"error": "Invalid id"}), 400
    if not request.is_json:
        return jsonify({"error": "JSON body required"}), 400
    body = request.get_json(silent=True) or {}
    name = body.get("name")
    if not isinstance(name, str) or not name.strip():
        return jsonify({"error": "Field `name` (non-empty string) is required"}), 400
    name = name.strip()
    if len(name) > 200:
        return jsonify({"error": "name too long (max 200)"}), 400

    try:
        db = _firestore_db()
    except ValueError as e:
        return jsonify({"error": str(e)}), 500

    ref = db.collection(FIRESTORE_COLLECTION).document(doc_id)
    snap = ref.get()
    if not snap.exists:
        return jsonify({"error": "Not found"}), 404
    ref.update({"name": name})
    return jsonify({"id": doc_id, "name": name}), 200


@app.route("/custom-soundscape/<doc_id>", methods=["DELETE"])
def delete_custom_soundscape(doc_id: str):
    """Remove: deletes the Firestore doc and, when `media_url` matches this bucket, the GCS object."""
    if not _valid_custom_soundscape_doc_id(doc_id):
        return jsonify({"error": "Invalid id"}), 400
    try:
        db = _firestore_db()
        st = _storage_client()
    except ValueError as e:
        return jsonify({"error": str(e)}), 500

    ref = db.collection(FIRESTORE_COLLECTION).document(doc_id)
    snap = ref.get()
    if not snap.exists:
        return jsonify({"error": "Not found"}), 404

    data = snap.to_dict() or {}
    media_url = data.get("media_url")
    if isinstance(media_url, str) and media_url.strip():
        blob_name = _blob_name_from_public_gcs_url(media_url.strip(), GCP_BUCKET)
        if blob_name:
            try:
                st.bucket(GCP_BUCKET).blob(blob_name).delete()
            except Exception:
                pass

    ref.delete()
    return jsonify({"deleted": doc_id}), 200


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5005")), debug=os.environ.get("FLASK_DEBUG") == "1")
