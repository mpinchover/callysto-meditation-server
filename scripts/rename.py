#!/usr/bin/env python3
"""Set each soundscapes document's name from creative, category-flavored titles (Firestore only)."""

import hashlib
import json
import logging
import os
import re
import sys
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv
from google.cloud import firestore
from google.oauth2 import service_account

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
logger = logging.getLogger(__name__)

FIRESTORE_SOUNDSCAPES = "soundscapes"
FIRESTORE_BATCH_LIMIT = 500


def _credentials():
    raw = os.environ.get("GOOGLE_SERVICE_ACCOUNT_KEY")
    if not raw:
        logger.error("GOOGLE_SERVICE_ACCOUNT_KEY is not set")
        sys.exit(1)
    info = json.loads(raw.strip())
    creds = service_account.Credentials.from_service_account_info(info)
    return creds, info.get("project_id")


def _categorize_from_path(blob_name: str) -> str:
    """Assign one of: sleep, ohm, drone, binaural, temple bells, bowls, nature."""
    n = blob_name.lower()
    if "binaural" in n:
        return "binaural"
    if "temple" in n and "bell" in n:
        return "temple bells"
    if "bowl" in n:
        return "bowls"
    if "drone" in n:
        return "drone"
    if "sleep" in n:
        return "sleep"
    if "ohm" in n or re.search(r"(^|[^a-z])om([^a-z]|$)", n):
        return "ohm"
    return "nature"


def _blob_path_hint(data: dict) -> str:
    """Storage path for categorization / basis label. Prefer media_url so display names do not double-prefix."""
    url = data.get("media_url")
    if isinstance(url, str) and url.strip():
        path = urlparse(url.strip()).path.strip("/")
        if path:
            return path
    name = data.get("name")
    if isinstance(name, str) and name.strip():
        return name.strip()
    return ""


def _effective_category(data: dict) -> str:
    c = data.get("category")
    if isinstance(c, str) and c.strip():
        return c.strip().lower()
    hint = _blob_path_hint(data)
    if hint:
        return _categorize_from_path(hint)
    return "nature"


def _stable_seed(data: dict) -> str:
    """Deterministic seed so the same track always gets the same title across runs."""
    hint = _blob_path_hint(data)
    url = data.get("media_url")
    url_s = url.strip() if isinstance(url, str) else ""
    return f"{url_s}|{hint}"


def _roll(seed: str, salt: int, modulo: int) -> int:
    if modulo <= 0:
        return 0
    h = hashlib.sha256(f"{seed}:{salt}".encode("utf-8")).digest()
    return int.from_bytes(h[:4], "big") % modulo


def _pick(seed: str, salt: int, pool: tuple[str, ...]) -> str:
    return pool[_roll(seed, salt, len(pool))]


# Curated, meditative-flavored fragments; composed deterministically from category + asset seed.
_CREATIVE = {
    "sleep": {
        "patterns": (
            "{a} {b} at the Edge of Sleep",
            "The {c} Nobody Counts",
            "{a} Room for the {d}",
            "When {b} Forgets Its Name",
            "{c} Like a {d} Remembered",
            "Almost Morning, Still {a}",
            "The House Where {b} Lives",
        ),
        "a": ("Velvet", "Slow", "Quiet", "Soft", "Gentle", "Deep", "Heavy", "Pale"),
        "b": ("Hours", "Tides", "Numbers", "Footsteps", "Echoes", "Shadows", "Windows", "Clocks"),
        "c": ("Hours", "Half-Light", "Silence", "Dark Water", "Still Air", "Small Hours", "Ink"),
        "d": ("Moon", "River", "Child", "Dream", "Cat", "Rain", "Star", "Door"),
    },
    "nature": {
        "patterns": (
            "{a} {b} Borrowing Names",
            "Where {c} Meets the {d}",
            "The {a} Hour Before {e}",
            "{b} Argues With {c}",
            "{d} Thinking Far Away",
            "{a} on the {c} Ledger",
            "What {b} Calls Home",
        ),
        "a": ("Green", "Moss", "Wild", "Ancient", "Patient", "Lost", "Bright", "Quiet"),
        "b": ("Wind", "River", "Rain", "Thunder", "Frost", "Mist", "Roots", "Stone"),
        "c": ("Stone", "Sky", "Light", "Dark", "Morning", "Distance", "Silence", "Time"),
        "d": ("Thunder", "Horizon", "Valley", "Forest", "Ocean", "Hill", "Cloud", "Dawn"),
        "e": ("Thunder", "Rain", "Dark", "Dawn", "Winter", "Summer", "Stars", "Noon"),
    },
    "drone": {
        "patterns": (
            "Holding the {a} Between Breaths",
            "A Floor Made of {b}",
            "{c} Pressed Into Stillness",
            "The Weight of {a} Suspended",
            "{b} That Refuses to Leave",
            "Standing Inside {c}",
            "{a} Like a Second Sky",
        ),
        "a": ("Tone", "Hum", "Light", "Shadow", "Warmth", "Distance", "Gold", "Gray"),
        "b": ("Sound", "Light", "Time", "Air", "Metal", "Glass", "Smoke", "Ash"),
        "c": ("Amber", "Bronze", "Violet", "Steel", "Honey", "Smoke", "Velvet", "Copper"),
    },
    "binaural": {
        "patterns": (
            "Two {a} in One Skull",
            "The {b} Between Your Ears",
            "{c} Walking Side by Side",
            "Silver {a} on a Quiet Map",
            "When Left and Right {d}",
            "A {b} Worn Like a Secret",
            "Listening Through {c}",
        ),
        "a": ("Tides", "Pulses", "Threads", "Rivers", "Doors", "Keys", "Lamps", "Waves"),
        "b": ("Detour", "Corridor", "Bridge", "Veil", "Fold", "Gap", "Echo", "Hush"),
        "c": ("Patience", "Stillness", "Curiosity", "Twilight", "Paper", "Glass", "Wool", "Ink"),
        "d": ("Agree", "Dissolve", "Trade Places", "Whisper", "Fall Asleep", "Align", "Bloom", "Melt"),
    },
    "temple bells": {
        "patterns": (
            "Bronze {a} in Answered Air",
            "The {b} After the Strike",
            "{c} Still Counting Itself",
            "Stairwell of {a} and {d}",
            "When the {b} Remembers Stone",
            "{c} Hung in Incense",
            "Struck {d}, Long Goodbye",
        ),
        "a": ("Rain", "Tears", "Steps", "Questions", "Ripples", "Stars", "Moths", "Prayers"),
        "b": ("Silence", "Ringing", "Hush", "Afterglow", "Shadow", "Breath", "Pause", "Echo"),
        "c": ("Bells", "Answers", "Footprints", "Offerings", "Names", "Wishes", "Hours", "Sighs"),
        "d": ("Light", "Smoke", "Time", "Memory", "Water", "Wind", "Gold", "Dusk"),
    },
    "bowls": {
        "patterns": (
            "A Bowl of {a} Learning to Sing",
            "Hand on the Rim of {b}",
            "{c} Spun Into Metal",
            "The {a} That Hums Back",
            "{b} Held in Harmonic Patience",
            "Singing {c} for Strangers",
            "Caught {a} in a Curved Sky",
        ),
        "a": ("Water", "Light", "Thunder", "Silence", "Honey", "Snow", "Dust", "Stars"),
        "b": ("Nowhere", "Almost", "Elsewhere", "Tomorrow", "Yesterday", "Winter", "Summer", "Dawn"),
        "c": ("Sound", "Stillness", "Patience", "Heat", "Cold", "Color", "Breath", "Dream"),
    },
    "ohm": {
        "patterns": (
            "The {a} That Outlives Language",
            "Breathing the {b} Between Thoughts",
            "{c} Written in the Chest",
            "One {a}, Many Doors",
            "Hollow {b} Full of Sun",
            "The {c} You Can Sit Inside",
            "Listening for the {a}",
        ),
        "a": ("Vowel", "Circle", "Hum", "Drone", "Bell", "Seed", "Flame", "Well"),
        "b": ("Bronze", "Gold", "Clay", "Stone", "Wood", "Water", "Sky", "Ash"),
        "c": ("Resonance", "Stillness", "Warmth", "Quiet", "Light", "Depth", "Patience", "Peace"),
    },
}


def _creative_title(category: str, seed: str) -> str:
    cat = category.strip().lower() if category else "nature"
    pack = _CREATIVE.get(cat) or _CREATIVE["nature"]
    patterns = pack["patterns"]
    pi = _roll(seed, 0, len(patterns))
    pattern = patterns[pi]
    out = pattern
    for key in sorted(pack.keys()):
        if key == "patterns":
            continue
        pool = pack[key]
        if not isinstance(pool, tuple):
            continue
        salt = sum(ord(c) for c in key) + pi * 17
        val = _pick(seed, salt, pool)
        out = out.replace("{" + key + "}", val)
    return out


def _proposed_display_name(data: dict) -> str:
    cat = _effective_category(data)
    seed = _stable_seed(data) or "soundscape"
    return _creative_title(cat, seed)


def _apply_category_based_names(db: firestore.Client, col) -> int:
    """Set name to a deterministic creative title from category. Returns number of docs updated."""
    batch = db.batch()
    pending = 0
    done = 0

    def flush():
        nonlocal batch, pending
        if pending:
            batch.commit()
            batch = db.batch()
            pending = 0

    for snap in col.stream():
        data = dict(snap.to_dict() or {})
        proposed = _proposed_display_name(data)
        cur = data.get("name")
        cur_s = cur if isinstance(cur, str) else ""
        if cur_s.strip() == proposed.strip():
            continue
        if pending + 1 > FIRESTORE_BATCH_LIMIT:
            flush()
        batch.update(snap.reference, {"name": proposed})
        pending += 1
        done += 1

    flush()
    return done


def main():
    creds, project_id = _credentials()
    if not project_id:
        logger.error("Service account JSON is missing project_id")
        sys.exit(1)

    db = firestore.Client(credentials=creds, project=project_id)
    col = db.collection(FIRESTORE_SOUNDSCAPES)

    n = _apply_category_based_names(db, col)
    logger.info("Done: updated name on %s soundscape document(s).", n)


if __name__ == "__main__":
    main()
