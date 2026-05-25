#!/usr/bin/env python3
"""Upload daily meditation insights from insights.json into Firestore."""

import json
import logging
import random
import sys
import uuid
from collections import defaultdict
from pathlib import Path

from dotenv import load_dotenv
from google.cloud import firestore
from google.oauth2 import service_account

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
logger = logging.getLogger(__name__)

INSIGHTS_PATH = Path(__file__).resolve().parent / "insights.json"
FIRESTORE_COLLECTION = "insights"
FIRESTORE_BATCH_LIMIT = 500
DAYS_IN_YEAR = 365
EXCLUDED_TITLES = frozenset({"Macbeth", "Don't Sweat the Small Stuff"})
SHUFFLE_SEED = 0


def _credentials():
    import os

    raw = os.environ.get("GOOGLE_SERVICE_ACCOUNT_KEY")
    if not raw:
        logger.error("GOOGLE_SERVICE_ACCOUNT_KEY is not set")
        sys.exit(1)
    info = json.loads(raw.strip())
    creds = service_account.Credentials.from_service_account_info(info)
    return creds, info.get("project_id")


def _pdf_title(pdf_path: str) -> str:
    return pdf_path.split("/", 1)[0]


def _calendar_days():
    days_in_month = (31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)
    days = []
    for month, count in enumerate(days_in_month, start=1):
        for date in range(1, count + 1):
            days.append((month, date))
    return days


def _load_insights():
    if not INSIGHTS_PATH.is_file():
        logger.error("Missing %s", INSIGHTS_PATH)
        sys.exit(1)
    raw = INSIGHTS_PATH.read_text(encoding="utf-8").strip()
    if not raw:
        logger.error("%s is empty", INSIGHTS_PATH)
        sys.exit(1)

    items = []
    for entry in json.loads(raw):
        title = _pdf_title(entry["pdf"])
        if title in EXCLUDED_TITLES:
            continue
        for text in entry["insights"]:
            if text and text.strip():
                items.append({"title": title, "insight": text.strip()})

    if not items:
        logger.error("No insights left after excluding %s", sorted(EXCLUDED_TITLES))
        sys.exit(1)
    return items


def _shuffled_buckets(items):
    by_title = defaultdict(list)
    for item in items:
        by_title[item["title"]].append(item)

    rng = random.Random(SHUFFLE_SEED)
    for bucket in by_title.values():
        rng.shuffle(bucket)

    titles = list(by_title.keys())
    rng.shuffle(titles)
    return by_title, titles


def _take_next(by_title, titles, cursor, used_titles):
    n = len(titles)
    for _ in range(n):
        title = titles[cursor[0] % n]
        cursor[0] += 1
        if title in used_titles:
            continue
        bucket = by_title[title]
        if bucket:
            return bucket.pop()
    for title in titles:
        if by_title[title]:
            return by_title[title].pop()
    return None


def _records_by_day(items):
    """One Firestore doc per calendar day: insights = [{title, insight}, ...]."""
    calendar = _calendar_days()
    by_title, titles = _shuffled_buckets(items)
    cursor = [0]

    if len(items) <= DAYS_IN_YEAR:
        interleaved = []
        while any(by_title[t] for t in titles):
            for title in titles:
                bucket = by_title[title]
                if bucket:
                    interleaved.append(bucket.pop())
        records = []
        for i, (month, date) in enumerate(calendar):
            picked = interleaved[i % len(interleaved)]
            records.append(
                {
                    "month": month,
                    "date": date,
                    "insights": [
                        {"title": picked["title"], "insight": picked["insight"]}
                    ],
                }
            )
        return records

    max_slots = (len(items) + DAYS_IN_YEAR - 1) // DAYS_IN_YEAR
    days = {
        (month, date): {"month": month, "date": date, "insights": [], "_used": set()}
        for month, date in calendar
    }

    for _ in range(max_slots):
        for month, date in calendar:
            if not any(by_title[t] for t in titles):
                break
            day = days[(month, date)]
            picked = _take_next(by_title, titles, cursor, day["_used"])
            if not picked:
                continue
            day["insights"].append(
                {"title": picked["title"], "insight": picked["insight"]}
            )
            day["_used"].add(picked["title"])

    records = []
    for key in calendar:
        day = days[key]
        del day["_used"]
        records.append(day)
    return records


def _doc_id(month: int, date: int) -> str:
    return str(
        uuid.uuid5(uuid.NAMESPACE_URL, f"insight:{month:02d}:{date:02d}")
    )


def _delete_excluded_documents(db):
    deleted = 0
    batch = db.batch()
    pending = 0

    for title in EXCLUDED_TITLES:
        for snap in db.collection(FIRESTORE_COLLECTION).where("title", "==", title).stream():
            batch.delete(snap.reference)
            pending += 1
            deleted += 1
            if pending >= FIRESTORE_BATCH_LIMIT:
                batch.commit()
                batch = db.batch()
                pending = 0

    if pending:
        batch.commit()

    if deleted:
        logger.info("Deleted %s documents with excluded title", deleted)


def _write_records(db, records):
    batch = db.batch()
    pending = 0
    count = 0

    for record in records:
        doc_ref = db.collection(FIRESTORE_COLLECTION).document(
            _doc_id(record["month"], record["date"])
        )
        batch.set(doc_ref, record)
        pending += 1
        count += 1
        if pending >= FIRESTORE_BATCH_LIMIT:
            batch.commit()
            batch = db.batch()
            pending = 0

    if pending:
        batch.commit()

    multi = sum(1 for r in records if len(r["insights"]) > 1)
    logger.info(
        "Wrote %s documents to %r (%s insights, %s days with multiple)",
        count,
        FIRESTORE_COLLECTION,
        sum(len(r["insights"]) for r in records),
        multi,
    )


def sync():
    creds, project_id = _credentials()
    if not project_id:
        logger.error("Service account JSON is missing project_id")
        sys.exit(1)

    items = _load_insights()
    records = _records_by_day(items)
    db = firestore.Client(credentials=creds, project=project_id)

    _delete_excluded_documents(db)
    _write_records(db, records)


if __name__ == "__main__":
    sync()
