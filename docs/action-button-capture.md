# One-press capture from the iPhone Action Button

A per-user **capture token** lets an iOS Shortcut (or a native app) post
recordings to Memnon without a Firebase sign-in, which expires after an hour.

## The token

- Create, regenerate or revoke it on **Setup → One-press capture**
  (`GET/POST/DELETE /api/capture-token`, Firebase sign-in required).
- It looks like `mcap_` followed by 43 characters (32 random bytes). It is
  shown once. Memnon stores only its SHA-256 digest
  (`capture_tokens/{digest}` plus the same digest on the user document).
- It works on exactly one route: `POST /api/workflows/captures`. Every other
  route treats it as no credentials (enforced in `_verify_firebase_token` and
  covered by `tests/test_capture_tokens.py`).
- One token per user. Regenerating or revoking stops the old token at once.
- Each use records `last_used_at`, shown on Setup, so a leaked token is
  noticeable.
- The capture route's existing checks apply: audio must be `audio/x-m4a`,
  `audio/m4a`, `audio/mp4`, `audio/aac` / `audio/x-aac` (in an M4A container),
  `audio/webm`, `audio/ogg` or `video/mp4`, and at most 5 MB (roughly five
  minutes of iPhone voice audio). Transcripts under three words are refused.

## The Shortcut

1. Shortcuts → **+** → name it "Memnon capture".
2. Add **Record Audio**. Audio Quality: Normal. Start Recording:
   Immediately. Finish Recording: On Tap.
3. Add **Get Contents of URL**:
   - URL: `https://memnon.app/api/workflows/captures`
   - Method: `POST`
   - Headers: `Authorization` = `Bearer mcap_...` (the word Bearer, a space,
     then your token)
   - Request Body: **Form**. Add a **File** field named `file` and set it to
     **Recorded Audio**.
4. Optional: add **Get Dictionary Value** for `capture_id` and
   **Show Notification** with it, so you know the capture landed.
5. Settings → **Action Button** → **Shortcut** → choose "Memnon capture".

The capture appears on Today like any other voice capture.

Not tested on an iPhone: the server side was tested with `curl` sending the
same multipart request. If the Shortcut gets `400 unsupported audio format`,
the recording's content type is not one of the types listed above; report it
so it can be added.

## curl equivalent

```bash
curl -sS -X POST https://memnon.app/api/workflows/captures \
  -H "Authorization: Bearer $MEMNON_CAPTURE_TOKEN" \
  -F "file=@note.m4a;type=audio/x-m4a"
```

## Native client

A native app posts to the same route as the Shortcut, with the same token, and
can add two optional fields for offline buffering and retries. Requests
without them behave exactly as the Shortcut's do.

### Request

`POST https://memnon.app/api/workflows/captures`, `multipart/form-data`.

| Part | Where | Required | Notes |
| --- | --- | --- | --- |
| `Authorization: Bearer mcap_...` | header | yes | the capture token |
| `Idempotency-Key` | header | no | a UUID generated once per recording and reused on every retry of it. 8-128 characters of `A-Z a-z 0-9 . _ : -`; anything else is a 400. |
| `file` | form file | yes | the recording, with its content type set |
| `recorded_at` | form field | no | when recording started, ISO 8601 **with offset**, e.g. `2026-11-28T21:40:00-07:00` |
| `context_hint` | form field | no | short free-text hint, as on Today |

Audio: `audio/m4a`, `audio/x-m4a`, `audio/mp4` (all M4A), `audio/aac` or
`audio/x-aac` only if the bytes are an M4A/MP4 container (AVAudioRecorder with
`kAudioFormatMPEG4AAC` writing a `.m4a` file; raw ADTS `.aac` is refused
because the transcription API cannot read it), plus `audio/webm`, `audio/ogg`,
`video/mp4`. Maximum 5 MB (`5242880` bytes); the request is refused before
the body is read if `Content-Length` says it is larger.

`recorded_at` is used if it has an offset, is no more than 5 minutes in the
future and no more than 30 days old; otherwise the server's upload time is
used and the response's `recorded_at` is `null`. The capture's date on Today,
its place in the list and the daily brief's note follow `recorded_at`.

### Responses

All bodies are JSON.

| Status | When | Body |
| --- | --- | --- |
| `201` | capture created | `{capture_id, status: "processed", recorded_at, next_route, ...}` (the full capture record follows; clients need only `capture_id` and `status`) |
| `200` | repeat of a key whose capture exists | `{capture_id, status: "processed", idempotent_replay: true, next_route}` — the original capture; nothing new is created or processed |
| `202` | repeat of a key whose first request is still running | `{capture_id, status: "processing", idempotent_replay: true}`, `Retry-After: 5` |
| `400` | bad key, missing file, unsupported type, raw AAC, empty audio, transcript under three words | `{error}` |
| `401` | missing, unknown, regenerated or revoked token | `{error: "unauthorized"}` |
| `413` | over 5 MB | `{error, max_bytes: 5242880}` |
| `500` | transcription or server failure | `{error}` |

Processing is synchronous: a `201` means the capture is transcribed and saved.
Expect 5-30 s for a minute or two of audio.

### Retry guidance

- Generate the `Idempotency-Key` when the recording is made, store it with the
  buffered file, and send the same key on every attempt. Keys are scoped to
  the token's user and kept for 7 days.
- Retry on network errors, timeouts, `202` (after `Retry-After`) and `5xx`,
  with exponential backoff (e.g. 5 s, 15 s, 1 min, 5 min, then hourly).
  Use a client timeout of at least 60 s.
- Treat `200` and `201` as done and delete the buffered file.
- Do not retry `400`, `401` or `413` unchanged: fix the request, ask the user
  to regenerate the token, or split the recording. A failed request releases
  its key, so a corrected retry with the same key is processed normally.
- A request that died mid-processing holds its key for up to 5 minutes; after
  that, a retry with the same key is processed afresh.

```bash
curl -sS -X POST https://memnon.app/api/workflows/captures \
  -H "Authorization: Bearer $MEMNON_CAPTURE_TOKEN" \
  -H "Idempotency-Key: $(uuidgen)" \
  -F "recorded_at=2026-11-28T21:40:00-07:00" \
  -F "file=@note.m4a;type=audio/m4a"
```
