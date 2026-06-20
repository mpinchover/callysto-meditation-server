import json
import os
import random
import uuid
from datetime import datetime, timezone
from functools import lru_cache

import google.auth
from dotenv import load_dotenv
from flask import Flask, jsonify, request
from flask_cors import CORS
from google.cloud import firestore
from google.oauth2 import service_account

load_dotenv()

FIRESTORE_BELLS = "bells"
FIRESTORE_SOUNDSCAPES = "soundscapes"
FIRESTORE_SESSIONS = "sessions"
FIRESTORE_INSIGHTS = "insights"

_DAYS_IN_MONTH = (31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)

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


def _fetch_collection_ids(db, collection_name: str) -> list[str]:
    ids = [s.id for s in db.collection(collection_name).stream()]
    ids.sort()
    return ids


def _fetch_collection_summaries(db, collection_name: str) -> list[dict]:
    items = [_doc_to_item(s) for s in db.collection(collection_name).stream()]
    items.sort(key=_meditation_sound_sort_key)
    summaries: list[dict] = []
    for item in items:
        doc_id = item.get("id")
        if not isinstance(doc_id, str) or not doc_id:
            continue
        name = item.get("name")
        if not isinstance(name, str) or not name.strip():
            name = doc_id
        summaries.append({"id": doc_id, "name": name.strip()})
    return summaries


def _valid_meditation_sound_doc_id(doc_id: str) -> bool:
    if not doc_id or len(doc_id) > 128:
        return False
    if "/" in doc_id or doc_id in (".", ".."):
        return False
    return True


def _get_meditation_sound_doc(db, collection_name: str, doc_id: str):
    if not _valid_meditation_sound_doc_id(doc_id):
        return None, (jsonify({"error": "Invalid id"}), 400)
    snap = db.collection(collection_name).document(doc_id).get()
    if not snap.exists:
        return None, (jsonify({"error": "Not found"}), 404)
    return _doc_to_item(snap), None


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


_MEDITATION_SOUND_RESOURCES: dict[str, str] = {
    "bells": FIRESTORE_BELLS,
    "soundscapes": FIRESTORE_SOUNDSCAPES,
}


def _meditation_sound_collection(resource: str) -> str | None:
    return _MEDITATION_SOUND_RESOURCES.get(resource)


@app.route("/meditation-sounds", methods=["GET"])
def meditation_sounds():
    try:
        db = _firestore_db()
    except ValueError as e:
        return jsonify({"error": str(e)}), 500
    return jsonify(
        {
            "bells": _fetch_collection_summaries(db, FIRESTORE_BELLS),
            "soundscapes": _fetch_collection_summaries(db, FIRESTORE_SOUNDSCAPES),
        }
    )


@app.route("/meditation-sounds/<resource>/<doc_id>", methods=["GET"])
def get_meditation_sound(resource: str, doc_id: str):
    collection = _meditation_sound_collection(resource)
    if not collection:
        return jsonify({"error": "Unknown resource"}), 400
    try:
        db = _firestore_db()
    except ValueError as e:
        return jsonify({"error": str(e)}), 500
    item, err = _get_meditation_sound_doc(db, collection, doc_id)
    if err:
        return err
    return jsonify(item)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5005")), debug=os.environ.get("FLASK_DEBUG") == "1")
