"""Queue of districts teachers asked about that the EAP directory may lack.

POST /api/eap-request {district, state} adds one to a count. Firestore keeps,
per district: the normalized name, the state, a count, and the first and last
dates asked (days, not times). Nothing about who asked is read or stored:
no uid, token, device id, IP or user agent. Google's own request logs are a
separate matter; see data/eap/REQUESTS.md.

The endpoint is public, so one request's cost and one day's total are bounded.
Clients cannot read or write these collections (firestore.rules denies every
path it does not name). Nothing here adds an entry to the directory.
"""
from __future__ import annotations

import json
import re
import unicodedata
from datetime import datetime, timezone

from eap_directory import STATES

COLLECTION = "eap_requests"
LIMITS_COLLECTION = "eap_request_limits"  # one doc, "daily": {date, count}

MAX_DISTRICT_CHARS = 100
MAX_BODY_BYTES = 1024
MAX_REQUESTS_PER_DAY = 200

# What district names are made of. No @ : < > etc., so no emails, URLs or markup.
_PUNCTUATION = set(" .,'&()/#-")
_LONG_NUMBER = re.compile(r"(?:\d[\s().-]*){7,}")  # a phone or id number, never a district


class BadRequest(ValueError):
    pass


def normalize_district(value: object) -> str:
    if not isinstance(value, str) or len(value) > MAX_DISTRICT_CHARS:
        raise BadRequest(f"district must be text, at most {MAX_DISTRICT_CHARS} characters")
    text = unicodedata.normalize("NFKC", value).replace("\u2019", "'").replace("\u2013", "-")
    if any(not (c.isalpha() or c.isdigit() or c in _PUNCTUATION) for c in text):
        raise BadRequest("district must be a plain district name")
    text = " ".join(text.lower().split())
    if len(text) > MAX_DISTRICT_CHARS or len(slug(text)) < 2 or not re.search(r"[a-z]", slug(text)) \
            or _LONG_NUMBER.search(text):
        raise BadRequest("district must be a plain district name")
    return text


def slug(text: str) -> str:
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", ascii_text.lower().replace("'", "")).strip("-")


def parse(body: bytes) -> tuple[str, str]:
    """(district, state) from a request body, or BadRequest."""
    if len(body) > MAX_BODY_BYTES:
        raise BadRequest("request too large")
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        raise BadRequest("body must be JSON") from None
    if not isinstance(data, dict) or set(data) != {"district", "state"}:
        raise BadRequest("send only district and state")
    state = data["state"]
    if not isinstance(state, str) or state.strip().upper() not in STATES:
        raise BadRequest("state must be a two-letter U.S. state code")
    return normalize_district(data["district"]), state.strip().upper()


def record(transaction, db, district: str, state: str, now: datetime | None = None) -> bool:
    """Count one request. False when today's total is used up. Run in a transaction."""
    today = (now or datetime.now(timezone.utc)).date().isoformat()
    limit_ref = db.collection(LIMITS_COLLECTION).document("daily")
    ref = db.collection(COLLECTION).document(f"{state.lower()}-{slug(district)}")
    # Firestore transactions need every read before the first write.
    limit = limit_ref.get(transaction=transaction).to_dict() or {}
    existing = ref.get(transaction=transaction).to_dict() or {}
    used = limit.get("count", 0) if limit.get("date") == today else 0
    if used >= MAX_REQUESTS_PER_DAY:
        return False
    transaction.set(limit_ref, {"date": today, "count": used + 1})
    transaction.set(ref, {
        "district": existing.get("district", district),
        "state": state,
        "count": existing.get("count", 0) + 1,
        "first_requested": existing.get("first_requested", today),
        "last_requested": today,
    })
    return True
