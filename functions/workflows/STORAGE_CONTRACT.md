# Workflows Storage Contract

This vertical slice persists one `WorkflowCaptureRecord` per `capture_id`.

Storage key:
- local file-backed dev store: `uid::capture_id`
- Firestore store: `users/{uid}/workflow_captures/{capture_id}`

Required top-level fields:
- `capture_id: string`
- `input_type: string`
- `context_hint: string`
- `source_event: object`
- `routing: object`
- `result: object`
- `event_manifest: object`
- `created_at: string | timestamp`
- `updated_at: string | timestamp`
- `feedback_choice: null | "useful" | "not_useful"`
- `feedback_updated_at: null | string | timestamp`

Optional top-level fields:
- `recorded_at: null | string` — client-reported recording time (ISO 8601 with
  offset) for a capture uploaded after it was recorded. When set, the result's
  date, capture summaries, sort order and the continuity note follow it;
  `created_at` stays the upload time. Also copied to `source_event.recorded_at`.

Legacy compatibility note:
- Older persisted records may omit `feedback_choice` and `feedback_updated_at`.
- Newly created records persist both fields as nullable top-level fields.
- Older records omit `recorded_at`; treat missing as null.

Idempotency reservations (`Idempotency-Key` on `POST /workflows/captures`):
- Firestore: `users/{uid}/capture_idempotency/{sha256(key)}`; the raw key is never stored.
- Fields: `capture_id`, `status: "processing" | "processed"`, `reserved_at`, `expires_at`
  (reserved_at + 7 days, for a Firestore TTL policy).
- A `processing` reservation older than 5 minutes is abandoned and may be taken over.
- Not readable by clients (firestore.rules only exposes the user document and `notes`).

Required `source_event` fields:
- `capture_id: string`
- `input_type: string`
- `source_text: string`
- `source_preview: string`
- `context_hint: string`
- `likely_themes: string[]`
- `created_at: string | timestamp`

Optional uploaded-file `source_event` fields:
- `source_filename: string`
- `source_file_type: string`
- `source_file_extension: string`
- `source_file_size_bytes: number`

Uploaded-file metadata rules:
- Uploaded-file metadata appears only for `input_type: "file"`.
- `source_filename` is display text only.
- `source_filename` must never be treated as HTML or as a filesystem path.
- `source_file_extension` is normalized lowercase.
- Valid File Upload v1 extensions are `.txt` and `.md`.
- `source_file_size_bytes` records the uploaded file byte size.

Required `routing` fields:
- `route_kind: "direct_professional_note" | "saved_note"`
- `interpretation_line: string`
- `primary_artifact_kind: string`
- `secondary_artifact_kinds: string[]`
- `likely_themes: string[]`
- `saved_note_state: "" | "weak_signal" | "needs_direction"`

Required `result` fields:
- `interpretation_line: string`
- `route_kind: "direct_professional_note" | "saved_note"`
- `primary_artifact: object | null`
- `saved_note_artifact: object | null`
- `secondary_artifacts: object[]`
- `review_queue: object[]`
- `source_preview: string`
- `likely_themes: string[]`

Artifact shape for both `primary_artifact` and `saved_note_artifact`:
- `artifact_id: string`
- `kind: string`
- `title: string`
- `framing_line: string`
- `body: string`
- `status: string`
- `primary_action: string`
- `metadata_line: string`
- `source_excerpt: string`
- `sections: { label: string, text: string }[]`
- `copy_text: string`
- `state: string`
- `secondary_actions: string[]`

Persistence rule:
- The stored payload must be sufficient to re-render `/today/result/:id` without re-running routing or generation.

Optional internal `event_manifest.contextual_suggestions` fields:
- `origin: "original_capture" | "derived_result"`
- `considered_types: string[]`
- `shown_types: string[]`
- `suppression_reasons: object`
- `parent_capture_id: string` for derived results only
- `invoked_type: string` for derived results only

Contextual suggestion metadata rules:
- This metadata is internal-only.
- It may be used to validate immediate suggestion invocation and suppress recursive suggestion chains.
- It must never surface as user-facing lineage, badges, labels, or special saved-results categories.
