"""Idempotent capture creation and client-reported recording times.

A native client that buffers recordings offline retries uploads, so
POST /workflows/captures accepts an optional `Idempotency-Key` header. The
first request with a key reserves it (per user) before any transcription or
processing; a repeat with the same key returns the original capture id instead
of creating a second capture. Keys are stored only as SHA-256 digests.
"""
from __future__ import annotations

import hashlib
import re
from datetime import datetime, timedelta, timezone

IDEMPOTENCY_KEY_PATTERN = re.compile(r"^[A-Za-z0-9._:-]{8,128}$")
# A reservation still "processing" after this long belongs to a request that
# died (the function times out at 60 s); a retry may take it over.
STALE_RESERVATION_AFTER = timedelta(minutes=5)
# Kept a week, long past any client retry window; expires_at is there for a
# Firestore TTL policy.
RESERVATION_RETENTION = timedelta(days=7)

RECORDED_AT_MAX_FUTURE_SKEW = timedelta(minutes=5)
RECORDED_AT_MAX_AGE = timedelta(days=30)


def normalize_idempotency_key(raw: str | None) -> str | None:
    """The key as sent if it is well formed (8-128 chars of A-Z a-z 0-9 . _ : -),
    else None. A client UUID qualifies."""
    key = (raw or "").strip()
    return key if IDEMPOTENCY_KEY_PATTERN.match(key) else None


def idempotency_key_digest(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def parse_recorded_at(raw: object, now: datetime) -> str | None:
    """The client's recording time as ISO 8601 (offset kept) if it is valid:
    an explicit UTC offset, not more than 5 minutes ahead of `now`, and not
    older than 30 days. None means fall back to server time."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    if parsed - now > RECORDED_AT_MAX_FUTURE_SKEW or now - parsed > RECORDED_AT_MAX_AGE:
        return None
    return parsed.isoformat()


def _parse_time(value) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def _is_stale(reservation: dict, now: datetime) -> bool:
    if reservation.get("status") != "processing":
        return False
    reserved_at = _parse_time(reservation.get("reserved_at"))
    return reserved_at is None or now - reserved_at > STALE_RESERVATION_AFTER


def _reservation(capture_id: str, now: datetime) -> dict:
    return {
        "capture_id": capture_id,
        "status": "processing",
        "reserved_at": now.isoformat(),
        "expires_at": now + RESERVATION_RETENTION,
    }


class InMemoryIdempotencyStore:
    """Same contract as FirestoreIdempotencyStore, for tests and the local app."""

    def __init__(self):
        self.reservations: dict[tuple[str, str], dict] = {}

    def reserve(self, uid: str, key: str, capture_id: str, now: datetime) -> dict | None:
        """None when this request now owns the key; otherwise the existing
        reservation ({capture_id, status})."""
        slot = (uid, idempotency_key_digest(key))
        existing = self.reservations.get(slot)
        if existing is not None and not _is_stale(existing, now):
            return dict(existing)
        self.reservations[slot] = _reservation(capture_id, now)
        return None

    def complete(self, uid: str, key: str, capture_id: str, created_capture_id: str | None = None) -> None:
        """Mark the reservation processed, recording the id the capture was
        actually saved under (the reserved one unless the service chose another)."""
        slot = (uid, idempotency_key_digest(key))
        if self.reservations.get(slot, {}).get("capture_id") == capture_id:
            self.reservations[slot].update(status="processed", capture_id=created_capture_id or capture_id)

    def release(self, uid: str, key: str, capture_id: str) -> None:
        slot = (uid, idempotency_key_digest(key))
        if self.reservations.get(slot, {}).get("capture_id") == capture_id:
            del self.reservations[slot]


class FirestoreIdempotencyStore:
    """users/{uid}/capture_idempotency/{sha256(key)}. The first reservation is a
    create() (fails if the document exists); taking over a stale one is an
    update() conditioned on the update time that was read, so two concurrent
    retries cannot both win."""

    def __init__(self, db):
        self.db = db

    def _doc(self, uid: str, key: str):
        return (
            self.db.collection("users")
            .document(uid)
            .collection("capture_idempotency")
            .document(idempotency_key_digest(key))
        )

    def reserve(self, uid: str, key: str, capture_id: str, now: datetime) -> dict | None:
        from google.api_core.exceptions import AlreadyExists, FailedPrecondition

        ref = self._doc(uid, key)
        try:
            ref.create(_reservation(capture_id, now))
            return None
        except AlreadyExists:
            pass
        snap = ref.get()
        existing = snap.to_dict() or {}
        if not snap.exists:
            # Released between our create() and get(): try once more.
            try:
                ref.create(_reservation(capture_id, now))
                return None
            except AlreadyExists:
                return {"capture_id": "", "status": "processing"}
        if not _is_stale(existing, now):
            return existing
        try:
            ref.update(
                _reservation(capture_id, now),
                option=self.db.write_option(last_update_time=snap.update_time),
            )
            return None
        except FailedPrecondition:
            return dict((ref.get().to_dict() or {}), status="processing")

    def complete(self, uid: str, key: str, capture_id: str, created_capture_id: str | None = None) -> None:
        ref = self._doc(uid, key)
        snap = ref.get()
        if snap.exists and (snap.to_dict() or {}).get("capture_id") == capture_id:
            ref.update({"status": "processed", "capture_id": created_capture_id or capture_id})

    def release(self, uid: str, key: str, capture_id: str) -> None:
        ref = self._doc(uid, key)
        snap = ref.get()
        if snap.exists and (snap.to_dict() or {}).get("capture_id") == capture_id:
            ref.delete()
