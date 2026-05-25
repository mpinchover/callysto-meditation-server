import json
import os
import random
import shutil
import tempfile
import uuid
from datetime import datetime, timedelta, timezone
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
FIRESTORE_SESSIONS = "sessions"
FIRESTORE_INSIGHTS = "insights"

_DAYS_IN_MONTH = (31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)

GCP_BUCKET = os.environ.get("GCP_PUBLIC_BUCKET", "meditate-now-public")
GCP_CUSTOM_SOUNDSCAPE_PREFIX = "custom_soundscapes"

# Signed PUT URL lifetime.
_SIGNED_PUT_EXPIRATION = timedelta(minutes=30)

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


def _generate_v4_put_signed_url(blob, *, expiration, content_type: str) -> str:
    """V4 signed PUT. Metadata / Cloud Run creds have no private key: use IAM signBlob.

    google.cloud.storage._signing.generate_signed_url_v4 only skips local signing when
    **both** ``access_token`` and ``service_account_email`` are set; otherwise it calls
    ``ensure_signed_credentials`` and fails with "you need a private key".
    """
    creds, _ = _gcp_credentials_and_project()
    from google.auth.transport.requests import Request as GoogleAuthRequest

    request = GoogleAuthRequest()
    base_kw = dict(version="v4", expiration=expiration, method="PUT", content_type=content_type)

    if getattr(creds, "signer", None) is not None:
        return blob.generate_signed_url(**base_kw, credentials=creds)

    try:
        creds.refresh(request)
    except Exception as e:
        raise ValueError(
            "Could not refresh ADC for GCS URL signing. "
            "Set GCS_SIGNING_SERVICE_ACCOUNT if the runtime cannot resolve the service account email."
        ) from e

    email = (os.environ.get("GCS_SIGNING_SERVICE_ACCOUNT") or "").strip()
    if not email:
        sa = getattr(creds, "service_account_email", None)
        if isinstance(sa, str) and sa.strip():
            email = sa.strip()
    if not email:
        raise ValueError(
            "Could not determine service account email for signed URLs. "
            "Set GCS_SIGNING_SERVICE_ACCOUNT to your Cloud Run service account email."
        )

    token = getattr(creds, "token", None)
    if not isinstance(token, str) or not token:
        raise ValueError("No access token after credential refresh; cannot sign URL via IAM.")

    return blob.generate_signed_url(
        **base_kw,
        credentials=creds,
        service_account_email=email,
        access_token=token,
    )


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


def _custom_soundscape_blob_name(doc_id: str, ext: str) -> str:
    return f"{GCP_CUSTOM_SOUNDSCAPE_PREFIX}/{doc_id}{ext}"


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


def _int_query_param(name: str) -> int | None:
    raw = request.args.get(name)
    if raw is None:
        return None
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return None


def _valid_month_date(month: int, date: int) -> bool:
    if month < 1 or month > 12:
        return False
    if date < 1 or date > _DAYS_IN_MONTH[month - 1]:
        return False
    return True


def _insight_doc_id(month: int, date: int) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"insight:{month:02d}:{date:02d}"))


def _ensure_firebase_admin() -> None:
    """Initialize Firebase Admin once (ADC or GOOGLE_SERVICE_ACCOUNT_KEY JSON)."""
    import firebase_admin
    from firebase_admin import credentials

    if firebase_admin._apps:
        return
    raw = os.environ.get("GOOGLE_SERVICE_ACCOUNT_KEY")
    if raw and raw.strip():
        info = json.loads(raw.strip())
        firebase_admin.initialize_app(credential=credentials.Certificate(info))
    else:
        firebase_admin.initialize_app()


def _uid_from_authorization_bearer() -> str | None:
    """Return Firebase Auth uid from `Authorization: Bearer <id_token>`, or None."""
    auth_header = request.headers.get("Authorization") or ""
    if not auth_header.startswith("Bearer "):
        return None
    token = auth_header[7:].strip()
    if not token:
        return None
    try:
        _ensure_firebase_admin()
        from firebase_admin import auth as firebase_auth

        decoded = firebase_auth.verify_id_token(token)
        uid = decoded.get("uid")
        return uid if isinstance(uid, str) and uid else None
    except Exception:
        return None


def _epoch_ms_from_json(value) -> int | None:
    """Parse JSON number as UTC instant in milliseconds (Firestore client uses same epoch)."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, float):
        if not value == value:  # NaN
            return None
        value = int(value)
    if isinstance(value, int):
        if value < 0:
            return None
        return value
    return None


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


@app.route("/sessions", methods=["POST"])
def create_session():
    """Record a meditation session end: JSON `started_at_ms`, `finished_at_ms` (epoch ms, UTC instant).

    Requires `Authorization: Bearer <Firebase ID token>`. Writes `sessions` with
    `user_id`, `started_at`, `finished_at` (Firestore timestamps).
    """
    if not request.is_json:
        return jsonify({"error": "JSON body required"}), 400
    user_id = _uid_from_authorization_bearer()
    if not user_id:
        return jsonify({"error": "Authorization: Bearer <Firebase ID token> required or invalid."}), 401

    body = request.get_json(silent=True) or {}
    started_ms = _epoch_ms_from_json(body.get("started_at_ms"))
    finished_ms = _epoch_ms_from_json(body.get("finished_at_ms"))
    if started_ms is None or finished_ms is None:
        return (
            jsonify(
                {
                    "error": "Fields `started_at_ms` and `finished_at_ms` (epoch milliseconds) are required.",
                }
            ),
            400,
        )
    if started_ms > finished_ms:
        return jsonify({"error": "`started_at_ms` must be <= `finished_at_ms`"}), 400

    try:
        db = _firestore_db()
    except ValueError as e:
        return jsonify({"error": str(e)}), 500

    started_dt = datetime.fromtimestamp(started_ms / 1000.0, tz=timezone.utc)
    finished_dt = datetime.fromtimestamp(finished_ms / 1000.0, tz=timezone.utc)
    payload = {
        "user_id": user_id,
        "started_at": started_dt,
        "finished_at": finished_dt,
    }
    try:
        _, doc_ref = db.collection(FIRESTORE_SESSIONS).add(payload)
    except Exception as e:
        return jsonify({"error": f"Firestore failed: {e}"}), 500

    return jsonify({"id": doc_ref.id}), 201


@app.route("/insight", methods=["GET"])
def insight_for_day():
    """Return a random insight for the given calendar day (`month`, `date` query params)."""
    month = _int_query_param("month")
    date = _int_query_param("date")
    if month is None or date is None:
        return jsonify({"error": "Query params `month` and `date` (integers) are required."}), 400
    if not _valid_month_date(month, date):
        return jsonify({"error": "Invalid `month` or `date`."}), 400

    try:
        db = _firestore_db()
    except ValueError as e:
        return jsonify({"error": str(e)}), 500

    snap = db.collection(FIRESTORE_INSIGHTS).document(_insight_doc_id(month, date)).get()
    if not snap.exists:
        return jsonify({"error": "No insight for this day."}), 404

    data = snap.to_dict() or {}
    insights = data.get("insights")
    if not isinstance(insights, list) or not insights:
        return jsonify({"error": "No insight for this day."}), 404

    entries = []
    for item in insights:
        if not isinstance(item, dict):
            continue
        text = item.get("insight")
        title = item.get("title")
        date = item.get("date")
        month = item.get("month")
        if isinstance(text, str) and text.strip() and isinstance(title, str) and title.strip():
            entries.append({"insight": text.strip(), "title": title.strip(), "date": date, "month": month})

    if not entries:
        return jsonify({"error": "No insight for this day."}), 404

    picked = random.choice(entries)
    return jsonify({"insight": picked["insight"], "title": picked["title"], "date": picked["date"], "month": picked["month"]})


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


@app.route("/upload-audio/prepare", methods=["POST"])
def upload_audio_prepare():
    """JSON: `firebase_uid`, `filename`; optional `content_type`. Returns signed PUT URL for the final GCS object."""
    if not request.is_json:
        return jsonify({"error": "JSON body required"}), 400
    body = request.get_json(silent=True) or {}
    firebase_uid = _valid_firebase_uid(body.get("firebase_uid"))
    filename = body.get("filename")
    if not firebase_uid:
        return jsonify({"error": "Field `firebase_uid` (Firebase Auth user id) is required."}), 400
    if not isinstance(filename, str) or not filename.strip():
        return jsonify({"error": "Field `filename` is required."}), 400
    filename = filename.strip()
    ext = _normalize_extension(filename)
    if not ext:
        return jsonify(
            {
                "error": f"Unsupported type (allowed: {', '.join(sorted(_AUDIO_EXT_TO_TYPE))})",
            }
        ), 400

    ct_hint = body.get("content_type")
    ct_hint_s = ct_hint.strip() if isinstance(ct_hint, str) and ct_hint.strip() else None
    content_type = _content_type_for_upload(filename, ct_hint_s)

    try:
        st = _storage_client()
    except ValueError as e:
        return jsonify({"error": str(e)}), 500

    doc_id = str(uuid.uuid4())
    bucket = st.bucket(GCP_BUCKET)
    dest = bucket.blob(_custom_soundscape_blob_name(doc_id, ext))
    try:
        upload_url = _generate_v4_put_signed_url(
            dest,
            expiration=_SIGNED_PUT_EXPIRATION,
            content_type=content_type,
        )
    except Exception as e:
        return jsonify({"error": f"Could not create upload URL: {e}"}), 500

    return jsonify(
        {
            "doc_id": doc_id,
            "upload_url": upload_url,
            "content_type": content_type,
            "ext": ext,
        }
    ), 200


def _upload_audio_register_json(body: dict):
    """After browser PUT to signed URL: create Firestore row when object exists."""
    firebase_uid = _valid_firebase_uid(body.get("firebase_uid"))
    doc_id_raw = body.get("doc_id")
    ext_raw = body.get("ext")

    if not firebase_uid:
        return (
            jsonify(
                {
                    "created": [],
                    "errors": [{"filename": "upload", "error": "Field `firebase_uid` is required."}],
                }
            ),
            400,
        )
    if not isinstance(doc_id_raw, str) or not _valid_custom_soundscape_doc_id(doc_id_raw):
        return (
            jsonify(
                {"created": [], "errors": [{"filename": "upload", "error": "Invalid `doc_id`."}]},
            ),
            400,
        )
    doc_id = doc_id_raw
    if not isinstance(ext_raw, str) or ext_raw not in _AUDIO_EXT_TO_TYPE:
        return (
            jsonify(
                {
                    "created": [],
                    "errors": [{"filename": "upload", "error": "Invalid `ext` (expected `.mp3` or `.wav`)."}],
                }
            ),
            400,
        )
    ext = ext_raw

    fn = body.get("filename")
    display_name = _display_name_from_upload(fn if isinstance(fn, str) else "")

    try:
        db = _firestore_db()
        st = _storage_client()
    except ValueError as e:
        return jsonify({"created": [], "errors": [{"filename": display_name, "error": str(e)}]}), 500

    bucket = st.bucket(GCP_BUCKET)
    col = db.collection(FIRESTORE_COLLECTION)
    blob_name = _custom_soundscape_blob_name(doc_id, ext)
    blob = bucket.blob(blob_name)

    if not blob.exists():
        return (
            jsonify(
                {
                    "created": [],
                    "errors": [
                        {
                            "filename": display_name,
                            "error": "File not in storage yet. PUT to `upload_url` from /upload-audio/prepare, then POST again.",
                        }
                    ],
                }
            ),
            400,
        )

    ref = col.document(doc_id)
    if ref.get().exists:
        return (
            jsonify(
                {
                    "created": [],
                    "errors": [{"filename": display_name, "error": "This id is already registered."}],
                }
            ),
            409,
        )

    media_url = _public_gcs_url(GCP_BUCKET, blob_name)
    payload = {
        "media_url": media_url,
        "name": display_name,
        "status": "success",
        "firebase_uid": firebase_uid,
    }
    try:
        ref.set(payload)
    except Exception as e:
        return (
            jsonify(
                {
                    "created": [],
                    "errors": [{"filename": display_name, "error": f"Firestore failed: {e}"}],
                }
            ),
            500,
        )

    item = _custom_soundscape_public({"id": doc_id, **payload})
    return jsonify({"created": [item], "errors": []}), 201


@app.route("/upload-audio", methods=["POST"])
def upload_audio():
    """Register after signed PUT: JSON body `firebase_uid`, `doc_id`, `ext`, optional `filename`.

    Or multipart: field `files` (and `firebase_uid`) uploads bytes directly (same path as prepare)."""
    if request.is_json:
        body = request.get_json(silent=True) or {}
        if isinstance(body.get("doc_id"), str):
            return _upload_audio_register_json(body)

    parts = _multipart_audio_files()
    if not parts:
        return jsonify({"error": "No audio files found. Use multipart field `files`, or JSON with doc_id after a signed PUT."}), 400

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
        display_name = _display_name_from_upload(filename)
        content_type = _content_type_for_upload(filename, fs.mimetype)
        blob_name = _custom_soundscape_blob_name(doc_id, ext)
        blob = bucket.blob(blob_name)

        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(suffix=ext, delete=False) as tmp:
                shutil.copyfileobj(fs.stream, tmp, length=1024 * 1024)
                tmp_path = tmp.name
            blob.upload_from_filename(tmp_path, content_type=content_type)
        except Exception as e:
            errors.append({"filename": filename, "error": f"Upload failed: {e}"})
            continue
        finally:
            if tmp_path is not None:
                Path(tmp_path).unlink(missing_ok=True)

        media_url = _public_gcs_url(GCP_BUCKET, blob_name)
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
