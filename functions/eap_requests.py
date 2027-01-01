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

from google.api_core.exceptions import Aborted, ResourceExhausted, ServiceUnavailable
from google.api_core.retry import Retry, if_exception_type
from google.cloud.firestore_v1 import Increment

from eap_directory import STATES

COLLECTION = "eap_requests"
LIMITS_COLLECTION = "eap_request_limits"  # one doc per day, named by date: {count}

MAX_DISTRICT_CHARS = 100
MAX_BODY_BYTES = 1024
MAX_REQUESTS_PER_DAY = 200

# Busy or briefly unavailable: wait a random, growing time and try again, up to 10 seconds.
RETRY = Retry(predicate=if_exception_type(Aborted, ResourceExhausted, ServiceUnavailable),
              initial=0.1, maximum=2.0, multiplier=2.0, timeout=10.0)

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


def record(db, district: str, state: str, now: datetime | None = None) -> bool:
    """Count one request. False when today's total is used up.

    Atomic increments, not a transaction: every request touches the day's total,
    and transactions on one document block each other and fail. The price is that
    requests already in flight can take the day a few past the cap.
    """
    today = (now or datetime.now(timezone.utc)).date().isoformat()
    day_ref = db.collection(LIMITS_COLLECTION).document(today)
    if (day_ref.get().to_dict() or {}).get("count", 0) >= MAX_REQUESTS_PER_DAY:
        return False
    ref = db.collection(COLLECTION).document(f"{state.lower()}-{slug(district)}")
    row = {"count": Increment(1), "last_requested": today}
    if not ref.get().exists:  # two first requests at once write the same values
        row |= {"district": district, "state": state, "first_requested": today}
    batch = db.batch()
    batch.set(day_ref, {"count": Increment(1)}, merge=True)
    batch.set(ref, row, merge=True)
    batch.commit(retry=RETRY)
    return True
