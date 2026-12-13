"""
Memnon SaaS — Firebase Cloud Functions.

Two functions:
  api      HTTP function — Google Drive OAuth flow + user setup + data endpoints
  worker   Scheduled function — polls every user's Drive inbox every minute

Environment variables (set via Firebase Secret Manager):
  OPENAI_API_KEY          Your OpenAI key — used for Whisper + GPT-4o-mini
  HUGGING_FACE_API_KEY    HF token (Inference Providers permission): embeddings, and the
                          chat fallback when OpenAI can't answer (see ai_chat.py)
  GOOGLE_CLIENT_SECRETS   Contents of the OAuth client secrets JSON from Google Cloud Console
  FLASK_SECRET            Any random string for Flask session signing

Set secrets:
  firebase functions:secrets:set OPENAI_API_KEY
  firebase functions:secrets:set GOOGLE_CLIENT_SECRETS
  firebase functions:secrets:set FLASK_SECRET

OAuth redirect URI to register in Google Cloud Console:
  https://api-4hth6oktaa-uc.a.run.app/auth/callback
"""

import base64
from collections import Counter
import hashlib
import io
import json
import os
import re
import secrets
import tempfile
import traceback
import urllib.parse
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
from xml.sax.saxutils import escape as xml_escape

import firebase_admin
from firebase_admin import auth as fb_auth
from firebase_admin import firestore
from firebase_admin import storage
from firebase_functions import https_fn, options, scheduler_fn
from flask import Flask, jsonify, redirect, request
from flask_cors import CORS
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import Flow
from googleapiclient.discovery import build
from googleapiclient.http import MediaInMemoryUpload, MediaIoBaseDownload

import ai_chat
from audio_generation import synthesize_daily_brief_bytes, synthesize_reflection_bytes, synthesize_reflection_mp3
from hf_inference import EMBEDDING_MODEL, EMBEDDING_PROVIDER, embed_text, embed_text_details, embedding_runtime_status
import connector
from lanes import daily_feed_passages, extract_themes, professional_prompt, reflect_prompt, teaching_practical_prompt
from weather_context import clear_weather_cache_fields, load_weather_context, with_commute_nudge
from capture_tokens import (
    bearer_token as _bearer_token,
    capture_token_summary,
    is_capture_token,
    issue_capture_token,
    revoke_capture_token,
    verify_capture_token,
)
from workflows.ai import (
    generate_professional_analysis,
    generate_professional_note,
    generate_social_post,
    load_openai_api_key,
    transcribe_audio_bytes,
)
from workflows.blueprint import create_workflows_blueprint
from workflows.continuity_bridge import (
    DAILY_FEED_NOTES_COLLECTION,
    write_firestore_continuity_note,
)
from workflows.repository import FirestoreWorkflowRepository
from workflows.service import WorkflowService

# ── lazy init — do NOT call at module level (hangs CLI analysis) ──────────────

_firebase_app = None
_firestore_client = None
DEFAULT_STORAGE_BUCKET = os.environ.get(
    "FIREBASE_STORAGE_BUCKET",
    "gcf-v2-uploads-714155490867.us-central1.cloudfunctions.appspot.com",
)


def _get_db():
    global _firebase_app, _firestore_client
    if _firebase_app is None:
        _firebase_app = firebase_admin.initialize_app(options={
            "storageBucket": DEFAULT_STORAGE_BUCKET
        })
    if _firestore_client is None:
        _firestore_client = firestore.client()
    return _firestore_client


flask_app = Flask(__name__)
flask_app.secret_key = os.environ.get("FLASK_SECRET", "dev-change-me")
CORS(flask_app, origins=[
    "https://memnon.app",
    "https://memnon-app.web.app",
    "https://memnon-app.firebaseapp.com",
    "http://localhost:5000",
    "http://localhost:5050",
    "http://localhost:8000",
    "http://localhost:8080",
])


def _workflow_service():
    return WorkflowService(
        repository=FirestoreWorkflowRepository(_get_db()),
        note_generator=generate_professional_note,
        now_provider=lambda: datetime.now(timezone.utc).isoformat(),
        api_key_provider=load_openai_api_key,
        continuity_bridge_writer=lambda **payload: write_firestore_continuity_note(
            db=_get_db(),
            **payload,
        ),
        social_post_generator=generate_social_post,
        professional_analysis_generator=generate_professional_analysis,
        embedding_provider=_semantic_threading_embedding_provider(),
        usage_logger=_log_usage_event,
        generator_label="llm",
    )


# Semantic thread matching is built and tested but OFF by default: measured on
# real BAAI/bge-small-en-v1.5 vectors, absolute cosine does not separate a
# correct thread from a wrong one (matched 0.492-0.620, unmatched 0.450-0.635),
# so the similarity floor in workflows.service is not yet calibrated against
# real data. Set SEMANTIC_THREADING_ENABLED=1 to turn it on once the scoring is
# reworked around the top-vs-runner-up margin, where the signal actually lives.
def _semantic_threading_embedding_provider():
    enabled = os.environ.get("SEMANTIC_THREADING_ENABLED", "").strip().lower() in ("1", "true", "yes")
    if not enabled or not HUGGING_FACE_API_KEY:
        return None
    return lambda text: embed_text(text, HUGGING_FACE_API_KEY)


def _workflow_capture_note_label(record) -> str:
    result = dict(getattr(record, "result", {}) or {})
    artifact = dict(
        result.get("primary_artifact")
        or result.get("saved_note_artifact")
        or {}
    )
    return (artifact.get("title") or "Saved result").strip() or "Saved result"


def _workflow_capture_compat_response(record):
    return jsonify({
        "ok": True,
        "capture_id": record.capture_id,
        "next_route": f"/today/result/{record.capture_id}",
        "note": _workflow_capture_note_label(record),
        "reflection_audio": None,
    })


# ── constants ─────────────────────────────────────────────────────────────────

BASE_GOOGLE_SCOPES = [
    "https://www.googleapis.com/auth/drive.file",  # access only files created by this app
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/userinfo.profile",
    "openid",
]
TASKS_READONLY_SCOPE = "https://www.googleapis.com/auth/tasks.readonly"
CALENDAR_READONLY_SCOPE = "https://www.googleapis.com/auth/calendar.readonly"
# Grants a user adds after first sign-in. A later, narrower re-auth must not drop them.
OPTIONAL_GOOGLE_SCOPES = (TASKS_READONLY_SCOPE, CALENDAR_READONLY_SCOPE)
API_BASE = "https://api-4hth6oktaa-uc.a.run.app"
REDIRECT_URI = f"{API_BASE}/auth/callback"
FRONTEND_URL = "https://memnon.app"
ALLOWED_FRONTEND_ORIGINS = {
    "https://memnon.app",
    "https://memnon-app.web.app",
    "https://memnon-app.firebaseapp.com",
    "http://localhost:5000",
    "http://localhost:5050",
    "http://localhost:8000",
    "http://localhost:8080",
}

AUDIO_MIME_TYPES = {
    "audio/mp4", "audio/x-m4a", "audio/mpeg", "audio/mp3",
    "audio/wav", "audio/x-wav", "audio/aac", "audio/flac",
    "audio/webm", "audio/ogg", "video/mp4",
}
AUDIO_EXTENSIONS = {".m4a", ".mp3", ".wav", ".aac", ".flac", ".mp4", ".webm", ".ogg"}
IMAGE_MIME_PREFIX = "image/"
MAX_IMAGE_BYTES = 10 * 1024 * 1024
DEFAULT_NARRATION_VOICE = "en-IE-EmilyNeural"
VOICE_PREVIEW_TEXT = "Did Nature, creator of all,\ngive perception and voice to stone?"
NARRATION_VOICES = {
    "en-IE-EmilyNeural": {"label": "Emily", "descriptor": "warm"},
    "en-US-JennyNeural": {"label": "Jenny", "descriptor": "clear"},
    "en-GB-RyanNeural": {"label": "Ryan", "descriptor": "measured"},
}
GOOGLE_TASKS_WEB_URL = "https://tasks.google.com/tasks/"
HUGGING_FACE_API_KEY = os.environ.get("HUGGING_FACE_API_KEY", "")
DEFAULT_DAILY_FEED_TIMEZONE = "America/Denver"
DEFAULT_DAILY_FEED_PUBLISH_HOUR = 4
DEFAULT_DAILY_FEED_RECENT_NOTE_LIMIT = 4
# Fetch more than are offered, so stale or capped notes don't leave gaps.
DAILY_FEED_NOTE_FETCH_LIMIT = 8
DEFAULT_DAILY_FEED_STANDARD_LOOKBACK_DAYS = 7
# Notes older than this are never offered; older material reaches the brief
# only through the context pack.
DAILY_FEED_NOTE_MAX_AGE_DAYS = 21
# A note may lead the brief at most this many times in the trailing window.
DAILY_FEED_THREAD_LEAD_LIMIT = 2
DAILY_FEED_THREAD_WINDOW_DAYS = 7
# A wisdom passage spoken in this window is not offered again.
DAILY_FEED_VOICE_REPEAT_DAYS = 30
DAILY_FEED_VOICE_HISTORY_FIELD = "daily_feed_voice_history"
DAILY_FEED_CONTEXT_PACK_MAX_AGE_DAYS = 3
DAILY_FEED_CONTEXT_PACK_MAX_CHARS = 14000
DAILY_FEED_ANCHOR_SOURCES = ("recent_note", "context_pack_therapy", "context_pack_other", "tasks", "calendar", "day")
DAILY_FEED_AUDIO_PREFIX = "daily-feed"
# Audio fetches, logged per user so the brief can learn when it is heard.
DAILY_FEED_LISTENS_COLLECTION = "daily_feed_listens"
DAILY_FEED_LISTEN_WINDOW_DAYS = 21
DAILY_FEED_LISTEN_FETCH_LIMIT = 300
# A first, unranged fetch this soon after publish is the podcast app's
# prefetch, not the listener pressing play.
DAILY_FEED_PREFETCH_WINDOW_MINUTES = 45
# Fewer listening days than this and the estimate is "unknown".
DAILY_FEED_LISTEN_MIN_DAYS = 3
DAILY_FEED_ROUTE_BASE = f"{API_BASE}/feed"
FOUNDER_METRICS_EMAILS = {
    email.strip().lower()
    for email in (os.environ.get("FOUNDER_METRICS_EMAILS", "eitanfire@gmail.com")).split(",")
    if email.strip()
}
INNEDCO_RESEARCH = {
    "saved_dates": {
        "recording_ledger": "2026-06-18",
        "conference_user_stories": "2026-06-18",
        "speaker_notes": "2026-06-16",
    },
    "recording_ledger": {
        "summary": {
            "total_recordings": 17,
            "already_processed": 13,
            "needs_transcription": 0,
            "needs_review": 2,
            "skip": 1,
        },
        "priority_items": [
            {
                "file": "Beaver Run Resort & Conference Center 9.m4a",
                "duration": "36:47",
                "status": "probable duplicate",
                "type": "session talk",
                "action": "already captured",
                "people": "Confirmed as another capture of the AI/citizenship session family already represented by Beaver Run Resort & Conference Center 4.m4a.",
            },
            {
                "file": "New Recording 27.m4a",
                "duration": "25:14",
                "status": "probable duplicate",
                "type": "session talk",
                "action": "already captured",
                "people": "Confirmed as another capture of the Alexandra Seabourn new-teacher-support session already represented by New Recording 24.m4a and New Recording 25.m4a.",
            },
        ],
    },
    "recording_coverage": {
        "summary": {
            "featured_in_research_view": 6,
            "tracked_background_or_session_audio": 11,
            "still_needs_follow_up": 0,
        },
        "items": [
            {
                "file": "Los Pinos Condos.m4a",
                "duration": "47:02",
                "source_status": "probable duplicate",
                "research_visibility": "tracked background",
                "notes": "Probable duplicate of Los Pinos Condos 2.m4a; keep the better copy for provenance, but do not treat it as separate evidence.",
            },
            {
                "file": "Los Pinos Condos 2.m4a",
                "duration": "47:02",
                "source_status": "already processed",
                "research_visibility": "featured in research view",
                "notes": "Now represented through the Jaylen McGrew user story and manually re-transcribed to verify the Memnon workflow signal.",
            },
            {
                "file": "508 Kings Crown Rd.m4a",
                "duration": "01:50",
                "source_status": "already processed",
                "research_visibility": "tracked background",
                "notes": "Marked already captured in the ledger, but not yet surfaced as its own conference story card.",
            },
            {
                "file": "508 Kings Crown Rd 2.m4a",
                "duration": "05:31",
                "source_status": "already processed",
                "research_visibility": "tracked background",
                "notes": "Mostly ambient or indistinct chatter; kept only for provenance.",
            },
            {
                "file": "Beaver Run Resort & Conference Center 2.m4a",
                "duration": "02:41",
                "source_status": "already processed",
                "research_visibility": "tracked background",
                "notes": "Marked already captured in the ledger, but not yet surfaced as its own conference story card.",
            },
            {
                "file": "Beaver Run Resort & Conference Center 3.m4a",
                "duration": "24:22",
                "source_status": "already processed",
                "research_visibility": "tracked background",
                "notes": "Session talk; not user-research evidence.",
            },
            {
                "file": "Beaver Run Resort & Conference Center 4.m4a",
                "duration": "36:47",
                "source_status": "already processed",
                "research_visibility": "tracked background",
                "notes": "Session talk; not user-research evidence.",
            },
            {
                "file": "Beaver Run Resort & Conference Center 5.m4a",
                "duration": "07:45",
                "source_status": "already processed",
                "research_visibility": "featured in research view",
                "notes": "Represented through the Jasmine McGarr and Erin Quakenbush user story.",
            },
            {
                "file": "Beaver Run Resort & Conference Center 6.m4a",
                "duration": "00:06",
                "source_status": "skip",
                "research_visibility": "tracked background",
                "notes": "Too short and unclear to treat as research evidence.",
            },
            {
                "file": "Beaver Run Resort & Conference Center 7.m4a",
                "duration": "15:43",
                "source_status": "already processed",
                "research_visibility": "featured in research view",
                "notes": "Recovered from the failed folder and reviewed. This is a live Memnon reaction conversation about second-brain framing, Greek naming, and voice-to-workflow AI patterns.",
            },
            {
                "file": "Beaver Run Resort & Conference Center 8.m4a",
                "duration": "04:05",
                "source_status": "already processed",
                "research_visibility": "tracked background",
                "notes": "Session talk; not user-research evidence.",
            },
            {
                "file": "Beaver Run Resort & Conference Center 9.m4a",
                "duration": "36:47",
                "source_status": "probable duplicate",
                "research_visibility": "tracked background",
                "notes": "Reviewed and confirmed as another capture of the same AI/citizenship session family already represented by Beaver Run Resort & Conference Center 4.m4a.",
            },
            {
                "file": "New Recording 23.m4a",
                "duration": "48:27",
                "source_status": "already processed",
                "research_visibility": "tracked background",
                "notes": "Session talk; not user-research evidence.",
            },
            {
                "file": "New Recording 24.m4a",
                "duration": "25:14",
                "source_status": "already processed",
                "research_visibility": "featured in research view",
                "notes": "Represented through the Alexandra Seabourn user story.",
            },
            {
                "file": "New Recording 25.m4a",
                "duration": "25:14",
                "source_status": "already processed",
                "research_visibility": "featured in research view",
                "notes": "Second Alexandra Seabourn recording; represented in the combined Alexandra user story.",
            },
            {
                "file": "New Recording 26.m4a",
                "duration": "01:28",
                "source_status": "already processed",
                "research_visibility": "featured in research view",
                "notes": "Represented as the unidentified educator conversation focused on AI access, creativity, and diversity constraints.",
            },
            {
                "file": "New Recording 27.m4a",
                "duration": "25:14",
                "source_status": "probable duplicate",
                "research_visibility": "tracked background",
                "notes": "Reviewed and confirmed as another capture of the Alexandra Seabourn mentoring and new-teacher-support session already represented by New Recording 24.m4a and New Recording 25.m4a.",
            },
        ],
    },
    "session_highlights": [
        {
            "title": "AI citizenship session: process over product",
            "recordings": [
                "Beaver Run Resort & Conference Center 4.m4a",
                "Beaver Run Resort & Conference Center 9.m4a",
            ],
            "kind": "session talk",
            "why_it_matters": "Relevant because it framed classroom AI use around reflection, verbal response, ethical modeling, and shifting assessment toward thinking rather than speed.",
            "key_points": [
                "Teachers were already using AI as a reflection tool and considering verbal-response workflows that make copy-paste shortcuts less central.",
                "A strong line from the session was that if students are only graded on right answers, they will take the fastest path; the real shift is valuing explanation, critique, and process.",
                "The session reinforced a Memnon-adjacent theme: teachers and students both need guided, visible modeling of ethical AI use rather than abstract prohibition.",
            ],
        },
        {
            "title": "Alexandra Seabourn session: scaffolding new teachers",
            "recordings": [
                "New Recording 24.m4a",
                "New Recording 25.m4a",
                "New Recording 27.m4a",
            ],
            "kind": "session talk",
            "why_it_matters": "Relevant because it made the teacher-support problem concrete: behavior scaffolds, de-escalating language, parent communication templates, observation support, and emotional safety for novice teachers.",
            "key_points": [
                "The session emphasized that novice teachers often seek advice but still need scaffolded language and concrete moves they can actually use in the moment.",
                "Parent communication templates, walkthrough encouragement, and non-punitive observation routines were framed as practical retention support rather than compliance tools.",
                "This session sharpened the Memnon fit around reflective grounding, emotional safety, and practical coaching support for new teachers.",
            ],
        },
    ],
    "user_stories": [
        {
            "name": "Alexandra Seabourn",
            "aliases": ["Alexandra Alexsi Seabourn"],
            "recording": "New Recording 24.m4a and New Recording 25.m4a",
            "role_organization": "Instructional Coach / Mentor context",
            "user_type": "teacher-support leader",
            "active_problem": "supporting and retaining new teachers through practical coaching and encouragement",
            "urgency": "high",
            "signal_strength": "strong",
            "reaction_to_memnon": "strong resonance with honest, vulnerable, safe reflection",
            "what_matters": "new teachers need concrete scaffolds, modeled language, support with parent communication, and non-punitive mentoring",
            "best_follow_up_angle": "Memnon as dual support: practical coaching plus reflective grounding",
            "best_next_steps": [
                "Send a follow-up that explicitly recognizes Alexandra Alexsi Seabourn and Alexandra Seabourn as the same contact record.",
                "Share memnon.app with a short note connecting Memnon to mentoring, scaffolded reflection, and new-teacher retention.",
                "Invite a concrete reaction to one specific use case: reflective support for novice teachers after hard parent or classroom moments.",
            ],
            "draft_next_message": "thank her for the session, share memnon.app, note the overlap with her scaffolding and two-mentor framing, and invite feedback",
        },
        {
            "name": "Unknown Educator From New Recording 26",
            "recording": "New Recording 26.m4a",
            "role_organization": "unknown",
            "user_type": "educator interested in classroom AI access",
            "active_problem": "how to teach students to use AI and technology well, especially where access and resource constraints matter",
            "urgency": "medium",
            "signal_strength": "weak",
            "reaction_to_memnon": "not directly captured",
            "what_matters": "students need access to powerful tools; AI may help with creativity and idea generation; diversity and limited supplies may shape how these tools are used",
            "best_follow_up_angle": "only useful if identity can be recovered from surrounding recordings or memory",
            "best_next_steps": [
                "Do not send outreach yet; first identify the person from adjacent conference notes, badge photos, or nearby recordings.",
                "Once identified, follow up around classroom AI access, constrained-resource settings, and how students actually use the tools.",
                "Ask one concrete discovery question rather than pitching broadly: where does AI access currently break down for students?",
            ],
            "draft_next_message": "not ready until person is identified",
        },
        {
            "name": "Unknown Memnon-Reaction Contact From Beaver Run 7",
            "recording": "Beaver Run Resort & Conference Center 7.m4a",
            "role_organization": "unknown conference contact",
            "user_type": "AI-curious educator or conference peer reacting to workflow tools",
            "active_problem": "how to turn voice, memory, and ongoing thought capture into useful AI-supported workflows rather than scattered notes",
            "urgency": "medium",
            "signal_strength": "medium",
            "reaction_to_memnon": "positive reaction to the second-brain framing, the Greek naming, and the path from a Python script to a usable product; explicitly connected it to tools like Pocket AI, Plaud-style devices, and NotebookLM-like outputs",
            "what_matters": "voice-first capture already reads as a meaningful workflow category to this person; Memnon felt legible not because AI was novel, but because the workflow made sense",
            "best_follow_up_angle": "if the identity can be recovered, follow up around voice-first reflection workflows and what current tools still fail to do for teachers or thoughtful professionals",
            "best_next_steps": [
                "Treat this as product-signal evidence even if the identity remains unknown: the category made immediate sense to the listener.",
                "If you can identify the person, ask which existing voice-to-AI workflow products they have actually tried and where those tools still feel shallow, generic, or poorly contextualized.",
                "Use this recording as support for the claim that Memnon is entering an already-recognizable workflow space rather than inventing behavior from scratch.",
            ],
            "draft_next_message": "not ready until person is identified, but the useful follow-up would be about voice-first AI workflows, second-brain tools, and where teacher-specific context is still missing",
        },
        {
            "name": "Jasmine McGarr and Erin Quakenbush",
            "aliases": ["mcgarr_jasmine@svvsd.org", "Beaver Run 5 educators"],
            "recording": "Beaver Run Resort & Conference Center 5.m4a",
            "role_organization": "specialized-program educators; St. Vrain Valley Schools context",
            "user_type": "educators working close to behavior support, autism support, accessibility, and teacher training",
            "active_problem": "how to help adults and then students use powerful tools safely and usefully, especially in specialized settings with communication and accessibility needs",
            "urgency": "high",
            "signal_strength": "medium",
            "reaction_to_memnon": "conversation suggests openness to educator-facing and accessibility-supportive tools",
            "what_matters": "adult-first piloting reduces risk; accessibility and translation use cases are meaningful; strong professional development access changes adoption; AI may help students who otherwise struggle to communicate or access language",
            "best_follow_up_angle": "position Memnon and related tools as practical supports for educator experimentation, accessibility, and reflective adoption in specialized programs",
            "best_next_steps": [
                "Follow up with Jasmine McGarr and Erin Quakenbush directly, tying the note to adult-first experimentation, accessibility, and communication support.",
                "Offer a lightweight conversation or demo framed around specialized-program use cases rather than general AI enthusiasm.",
                "Probe whether Memnon could support staff reflection, documentation, or communication workflows before moving to student-facing claims.",
            ],
            "draft_next_message": "great meeting you both at InnEdCO. I kept thinking about your comments on adult-first experimentation, accessibility, and communication support in specialized settings. I'd love to stay in touch and hear more about how those needs show up in practice, and whether a tool like Memnon might be useful on the staff reflection or support side.",
        },
        {
            "name": "Toni Rose Deanon",
            "aliases": ["TR"],
            "recording": "Conversation at InnEdCO; no linked recording captured yet",
            "role_organization": "mentor / teacher-support context for math teachers",
            "user_type": "teacher mentor and cohort support lead",
            "active_problem": "supporting a group of math teachers in ways that preserve teacher growth, judgment, and instructional energy",
            "urgency": "high",
            "signal_strength": "strong",
            "reaction_to_memnon": "not directly documented, but the mentoring context suggests strong potential fit",
            "what_matters": "the importance of play in education, supporting math teachers well, and helping teachers grow without collapsing into rigid or compliance-heavy practice",
            "best_follow_up_angle": "Memnon as reflective support for mentors and teacher cohorts, especially where teachers need to process classroom moments while preserving play, judgment, and experimentation",
            "best_next_steps": [
                "Send a direct follow-up that references mentoring math teachers and the importance of play in education.",
                "Share memnon.app as a possible support for mentor reflection, coaching debriefs, and teacher cohort growth rather than as a generic AI tool.",
                "Ask whether Toni Rose reacts more to Memnon as support for mentor reflection, teacher processing after hard class moments, or pattern noticing across a cohort.",
            ],
            "draft_next_message": "I really enjoyed our conversation at InnEdCO, especially your perspective on mentoring math teachers and the importance of play in education. I kept thinking Memnon might be relevant in that context, not as another compliance tool, but as a way to help teachers reflect on classroom moments, process challenges, and stay connected to their own judgment. If you're open to it, I'd love to share it and get your reaction from the perspective of someone supporting a teacher cohort.",
        },
        {
            "name": "Joi Lin",
            "recording": "Conversation at InnEdCO; LinkedIn post follow-up",
            "role_organization": "responsible AI / EdTech / access-oriented education contact",
            "user_type": "equity and learning-access oriented connector",
            "active_problem": "how to use AI and educational technology responsibly while improving learning access for underserved or incarcerated individuals",
            "urgency": "medium",
            "signal_strength": "medium",
            "reaction_to_memnon": "not directly documented",
            "what_matters": "responsible AI, better learning access, and practical responsibility in how educational systems and tools are designed",
            "best_follow_up_angle": "start from responsible AI and access rather than a hard Memnon pitch; explore whether reflective support for educators or facilitators working in constrained contexts is relevant",
            "best_next_steps": [
                "Follow up on LinkedIn with a note tied to responsible AI, EdTech, and learning access for incarcerated individuals.",
                "Use the recent LinkedIn post as the bridge rather than switching immediately into product promotion.",
                "Ask one discovery question about where reflective, educator-support, or workflow-support tools might matter in the contexts Joi cares about.",
            ],
            "draft_next_message": "I really appreciated connecting with you and talking about responsible AI, EdTech, and supporting incarcerated individuals through better learning access. I've kept thinking about that conversation. I'd love to stay in touch, and if it's useful, I'd also be glad to share a bit more about what I'm building with Memnon and Teach League in case any of it connects to the work and questions you care about.",
        },
        {
            "name": "Jaylen McGrew",
            "recording": "Los Pinos Condos 2.m4a",
            "role_organization": "educator / entrepreneurial teacher context",
            "user_type": "teacher with entrepreneurial interest and existing AI workflow habits",
            "active_problem": "how to build tools that genuinely support teaching while preserving teacher voice, autonomy, and sustainable reflective practice",
            "urgency": "high",
            "signal_strength": "strong",
            "reaction_to_memnon": "said he would use something like Memnon and noted that he already talks to his chatbot, with that chatbot reflection hitting many of the same points",
            "what_matters": "teacher autonomy, values-aligned educational tools, reflection that helps with isolation and hard classroom moments, and workflows that feel grounded in real teaching rather than generic edtech sales pitches",
            "best_follow_up_angle": "Memnon as a streamlined version of a real workflow he already performs manually: reflective conversation with a chatbot after teaching challenges",
            "best_next_steps": [
                "Follow up by naming both sides of the conversation: his excitement about Teach League and his existing chatbot-based reflection workflow that maps to Memnon.",
                "Ask what his homebrewed chatbot reflection flow currently gets right and where it is clunky, inconsistent, or missing context.",
                "Position Memnon not as a brand-new behavior to adopt, but as a better-structured, teacher-specific version of a problem he is already solving for himself.",
            ],
            "draft_next_message": "I kept thinking about our condo conversation, especially the moment where you said you already talk to your chatbot and that the reflection it gives you hits many of the same points. That feels like a real signal to me that Memnon is pointed at an actual teacher need rather than an invented one. I'd love to hear more about what your current workflow gets right, where it feels clunky, and whether a more teacher-specific version would actually be useful.",
        },
    ],
    "speaker_notes": {
        "session_title": "Teaching Citizenship in the Age of Artificial Intelligence",
        "event": "InnEdCO 2026",
        "speakers": [
            {
                "name": "LeeAnn Lindsey",
                "role": "Director, EdTech and Innovation",
                "organization": "Northern Arizona University",
                "why_relevant": "institutional innovation and responsible AI implementation perspective",
                "outreach_angle": "connect around responsible AI implementation in education and ask how institutional adoption looks from her vantage point",
                "status": "Need a stronger official public bio or in-app speaker bio to sharpen this profile.",
            },
            {
                "name": "Tara Shanley",
                "role": "Sr. Director, Product & AI Innovation",
                "organization": "Learning.com",
                "why_relevant": "classroom experience plus curriculum and product leadership around digital and AI literacy",
                "outreach_angle": "compare notes on digital literacy, AI literacy, and pedagogy-first product design for teachers",
                "status": "Strong overlap with Memnon and teacher-facing AI positioning.",
            },
            {
                "name": "Carolyne Quintana",
                "role": "CEO",
                "organization": "Teaching Matters",
                "why_relevant": "system-level implementation, literacy, equity, and AI integration perspective",
                "outreach_angle": "ask how she evaluates whether AI supports coherence and equity at scale",
                "status": "Strong system-level leader for responsible AI and teacher-support conversations.",
            },
        ],
        "cross_speaker_themes": [
            "AI literacy versus digital literacy",
            "citizenship, ethics, and truth in student interaction with AI",
            "institutional adoption versus classroom-level practicality",
            "how to support teachers without overwhelming them",
            "what responsible AI looks like in real implementation settings",
        ],
        "positioning": [
            "Teach League as teacher-facing AI work around curriculum and planning",
            "Memnon as work around reflection, grounded perspective, and teacher support",
            "CSTA Responsible AI Fellowship",
            "practical, humane, teacher-trust-centered AI adoption",
        ],
    },
}
RESEARCH_SIGNALS_DOC = ("app_metrics", "research_signals")

RESEARCH_THEME_RULES = {
    "problem_themes": {
        "planning_load": ["plan", "planning", "prep", "preparation", "lesson", "curriculum"],
        "burnout_energy": ["burnout", "exhaust", "drained", "overwhelm", "surviv", "fatigue"],
        "student_behavior": ["behavior", "behaviour", "discipline", "classroom management", "disrupt"],
        "parent_communication": ["parent", "family", "guardian", "email home", "conference"],
        "assessment_feedback": ["grade", "grading", "assessment", "feedback", "rubric"],
        "admin_compliance": ["admin", "paperwork", "documentation", "compliance", "meeting"],
        "time_fragmentation": ["time", "juggle", "too much", "no time", "fragment", "bandwidth"],
        "privacy_trust": ["private", "privacy", "trust", "sensitive", "confidential"],
    },
    "objection_themes": {
        "unclear_value": ["why", "not sure", "unclear", "confus", "don't get", "doesn't make sense"],
        "too_personal": ["too personal", "vulnerable", "private", "intimate", "emotional"],
        "too_much_friction": ["friction", "too many steps", "setup", "complicated", "another app"],
        "voice_discomfort": ["voice", "speaking", "recording", "audio", "talking out loud"],
        "workflow_mismatch": ["workflow", "routine", "habit", "fit", "where this goes"],
        "ai_skepticism": ["ai", "halluc", "accur", "trust the output", "robot"],
    },
    "workflow_stages": {
        "during_school_day": ["during class", "between classes", "prep period", "lunch", "school day"],
        "end_of_day": ["after school", "end of day", "after class", "dismissal"],
        "commute_transition": ["drive home", "commute", "car", "walk home"],
        "planning_block": ["planning time", "lesson planning", "prep block", "sunday"],
        "hard_moment_recovery": ["hard day", "rough day", "bad day", "meltdown", "incident"],
    },
    "desired_outcomes": {
        "emotional_processing": ["process", "decompress", "let go", "feel seen", "reflect"],
        "practical_next_steps": ["next step", "tomorrow", "action", "plan", "decide"],
        "captured_context": ["remember", "context", "keep track", "capture", "hold onto"],
        "sensemaking_patterns": ["pattern", "notice", "make sense", "connect dots", "understand"],
        "communication_support": ["share", "communicate", "email", "talk to", "bring to"],
    },
}

RESEARCH_SEGMENT_RULES = {
    "classroom_teacher": ["teacher", "grade", "classroom", "humanities", "math", "science", "ela"],
    "instructional_coach": ["coach", "instructional coach", "mentor", "facilitator"],
    "school_leader": ["principal", "assistant principal", "director", "admin"],
    "specialist": ["counselor", "counsellor", "intervention", "special education", "sped", "librarian"],
}


def _match_research_labels(text: str, rules: dict[str, list[str]], limit: int = 4) -> list[str]:
    haystack = (text or "").lower()
    if not haystack:
        return []
    matches = []
    for label, patterns in rules.items():
        if any(pattern.lower() in haystack for pattern in patterns):
            matches.append(label)
        if len(matches) >= limit:
            break
    return matches


def _score_research_fit(payload: dict) -> int:
    score = 0
    weekly = (payload.get("would_use_weekly") or "").strip().lower()
    if weekly == "yes":
        score += 2
    elif weekly == "maybe":
        score += 1

    if payload.get("strongest_reaction"):
        score += 1
    if payload.get("quote"):
        score += 1
    if payload.get("next_step"):
        score += 1
    if payload.get("confusions"):
        score -= 1

    return max(1, min(score, 5))


def _code_research_note(payload: dict) -> dict:
    combined_problem_text = " ".join([
        payload.get("top_problem") or "",
        payload.get("current_workaround") or "",
        " ".join(payload.get("tags") or []),
    ])
    combined_objection_text = " ".join([
        payload.get("confusions") or "",
        payload.get("strongest_reaction") or "",
        payload.get("quote") or "",
    ])
    combined_workflow_text = " ".join([
        payload.get("top_problem") or "",
        payload.get("current_workaround") or "",
        payload.get("next_step") or "",
        payload.get("quote") or "",
    ])
    combined_outcome_text = " ".join([
        payload.get("strongest_reaction") or "",
        payload.get("quote") or "",
        payload.get("next_step") or "",
    ])
    segment_text = " ".join([
        payload.get("role") or "",
        payload.get("school_context") or "",
    ])

    segment = _match_research_labels(segment_text, RESEARCH_SEGMENT_RULES, limit=1)

    return {
        "problem_themes": _match_research_labels(combined_problem_text, RESEARCH_THEME_RULES["problem_themes"]),
        "objection_themes": _match_research_labels(combined_objection_text, RESEARCH_THEME_RULES["objection_themes"]),
        "workflow_stages": _match_research_labels(combined_workflow_text, RESEARCH_THEME_RULES["workflow_stages"]),
        "desired_outcomes": _match_research_labels(combined_outcome_text, RESEARCH_THEME_RULES["desired_outcomes"]),
        "segment": segment[0] if segment else "other_educator",
        "fit_score": _score_research_fit(payload),
    }


def _top_counter_items(counter: Counter, limit: int = 6) -> list[dict]:
    return [{"label": name, "count": count} for name, count in counter.most_common(limit)]


def _recommend_reflection_style(problem_counter: Counter, outcome_counter: Counter, objection_counter: Counter) -> str:
    practical_signal = (
        problem_counter.get("planning_load", 0)
        + problem_counter.get("time_fragmentation", 0)
        + outcome_counter.get("practical_next_steps", 0)
    )
    grounded_signal = (
        problem_counter.get("burnout_energy", 0)
        + problem_counter.get("privacy_trust", 0)
        + outcome_counter.get("emotional_processing", 0)
    )
    caution_signal = objection_counter.get("too_personal", 0) + objection_counter.get("voice_discomfort", 0)

    if practical_signal >= grounded_signal + 2:
        return "practical"
    if grounded_signal > practical_signal and caution_signal <= grounded_signal:
        return "grounded"
    return "complete"


def _build_research_recommendations_from_counters(
    problem_counter: Counter,
    objection_counter: Counter,
    outcome_counter: Counter,
) -> dict:
    recommended_style = _recommend_reflection_style(problem_counter, outcome_counter, objection_counter)
    guidance = []
    if problem_counter.get("time_fragmentation", 0) or problem_counter.get("planning_load", 0):
        guidance.append("Keep action items small, concrete, and realistic for a busy teaching day.")
    if problem_counter.get("burnout_energy", 0):
        guidance.append("Name sustainability concerns directly when they are present instead of treating them as secondary.")
    if objection_counter.get("too_personal", 0) or problem_counter.get("privacy_trust", 0):
        guidance.append("Use privacy-respecting language and avoid overstating intimacy or certainty.")
    if outcome_counter.get("practical_next_steps", 0):
        guidance.append("Prioritize useful next-step clarity over abstract inspiration.")
    if not guidance:
        guidance.append("Balance practical help with reflective depth and stay close to the user's words.")

    explanation_map = {
        "practical": "Research notes currently lean toward time pressure, planning load, and demand for concrete next steps.",
        "grounded": "Research notes currently lean toward emotional processing and a calmer reflective return.",
        "complete": "Research notes point to mixed needs: practical clarity plus a more grounded reflective synthesis.",
    }
    return {
        "recommended_reflection_style": recommended_style,
        "prompt_guidance": guidance[:4],
        "explanation": explanation_map[recommended_style],
    }


def _recompute_research_signals() -> dict:
    problem_counter = Counter()
    objection_counter = Counter()
    workflow_counter = Counter()
    outcome_counter = Counter()
    segment_counter = Counter()
    weekly_counter = Counter()
    fit_total = 0
    note_count = 0

    for user_snap in _get_db().collection("users").stream():
        docs = _get_db().collection("users").document(user_snap.id).collection("research_notes").stream()
        for snap in docs:
            payload = snap.to_dict() or {}
            coded_research = {
                "problem_themes": _safe_string_list(payload.get("problem_themes")),
                "objection_themes": _safe_string_list(payload.get("objection_themes")),
                "workflow_stages": _safe_string_list(payload.get("workflow_stages")),
                "desired_outcomes": _safe_string_list(payload.get("desired_outcomes")),
                "segment": _safe_string(payload.get("segment")),
                "fit_score": max(0, _safe_int(payload.get("fit_score"), 0)),
            }
            if not any([
                coded_research["problem_themes"],
                coded_research["objection_themes"],
                coded_research["workflow_stages"],
                coded_research["desired_outcomes"],
                coded_research["segment"],
                coded_research["fit_score"],
            ]):
                coded_research = _code_research_note({
                    "top_problem": payload.get("top_problem") or "",
                    "current_workaround": payload.get("current_workaround") or "",
                    "strongest_reaction": payload.get("strongest_reaction") or "",
                    "confusions": payload.get("confusions") or "",
                    "quote": payload.get("quote") or "",
                    "next_step": payload.get("next_step") or "",
                    "role": payload.get("role") or "",
                    "school_context": payload.get("school_context") or "",
                    "would_use_weekly": payload.get("would_use_weekly") or "",
                    "tags": _safe_string_list(payload.get("tags")),
                })

            note_count += 1
            for item in coded_research["problem_themes"]:
                problem_counter[item] += 1
            for item in coded_research["objection_themes"]:
                objection_counter[item] += 1
            for item in coded_research["workflow_stages"]:
                workflow_counter[item] += 1
            for item in coded_research["desired_outcomes"]:
                outcome_counter[item] += 1
            if coded_research["segment"]:
                segment_counter[coded_research["segment"]] += 1
            weekly_counter[_safe_string(payload.get("would_use_weekly")) or "unspecified"] += 1
            fit_total += _safe_int(coded_research["fit_score"], 0)

    recommendations = _build_research_recommendations_from_counters(
        problem_counter,
        objection_counter,
        outcome_counter,
    )
    signals = {
        "updated_at": firestore.SERVER_TIMESTAMP,
        "summary": {
            "research_notes_count": note_count,
            "research_weekly": dict(weekly_counter),
            "research_avg_fit_score": round(fit_total / note_count, 1) if note_count else 0,
        },
        "top_problem_themes": _top_counter_items(problem_counter),
        "top_objection_themes": _top_counter_items(objection_counter),
        "top_workflow_stages": _top_counter_items(workflow_counter),
        "top_desired_outcomes": _top_counter_items(outcome_counter),
        "top_research_segments": _top_counter_items(segment_counter),
        "recommendations": recommendations,
    }
    _get_db().collection(RESEARCH_SIGNALS_DOC[0]).document(RESEARCH_SIGNALS_DOC[1]).set(signals, merge=True)
    return signals


def _load_research_signals() -> dict:
    try:
        doc = _get_db().collection(RESEARCH_SIGNALS_DOC[0]).document(RESEARCH_SIGNALS_DOC[1]).get()
        if doc.exists:
            data = doc.to_dict() or {}
            if isinstance(data.get("recommendations"), dict):
                return data
    except Exception:
        traceback.print_exc()
    return _recompute_research_signals()


def _research_prompt_guidance(mode: str = "general") -> list[str]:
    signals = _load_research_signals()
    guidance = list((signals.get("recommendations") or {}).get("prompt_guidance") or [])
    if mode in {"practical", "complete"}:
        guidance.append("If workload pressure appears, prefer one or two feasible next steps over a larger plan.")
    if mode in {"grounded", "script"}:
        guidance.append("Stay calm and non-performative; do not intensify the emotional tone beyond what the user actually expressed.")
    if mode == "teaching":
        guidance.append("Treat teacher sustainability as part of the instructional context when it is relevant, not as an afterthought.")
    return guidance[:5]


def _append_research_prompt_guidance(prompt: str, mode: str = "general") -> str:
    guidance = _research_prompt_guidance(mode)
    if not guidance:
        return prompt
    lines = "\n".join(f"- {item}" for item in guidance)
    return f"""{prompt}

Additional product guidance from recent teacher research:
{lines}
"""
FOUNDER_METRICS_EXCLUDED_EMAILS = {
    email.strip().lower()
    for email in (os.environ.get("FOUNDER_METRICS_EXCLUDED_EMAILS", "eitanfire@gmail.com")).split(",")
    if email.strip()
}

# ── helpers ───────────────────────────────────────────────────────────────────

def _client_secrets_path() -> str:
    raw = os.environ.get("GOOGLE_CLIENT_SECRETS", "")
    if not raw:
        raise RuntimeError("GOOGLE_CLIENT_SECRETS env var not set")
    p = Path("/tmp/google_client_secrets.json")
    if raw.strip().startswith("{"):
        p.write_text(raw)
    else:
        p.write_text(Path(raw).read_text())
    return str(p)


def _verify_firebase_token(req) -> str | None:
    """Verify Firebase ID token from Authorization header. Returns uid or None."""
    header = req.headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        return None
    # Capture tokens authenticate POST /workflows/captures and nothing else.
    if is_capture_token(header[7:].strip()):
        return None
    try:
        _get_db()
        return fb_auth.verify_id_token(header[7:])["uid"]
    except Exception:
        return None


def _verify_capture_token(req) -> str | None:
    """uid for a valid `Authorization: Bearer mcap_...` header, else None.
    Only the capture-creation route may call this."""
    raw = _bearer_token(req)
    if not is_capture_token(raw):
        return None
    try:
        return verify_capture_token(_get_db(), raw)
    except Exception as exc:
        print(f"Capture token check failed: {exc}")
        return None


flask_app.register_blueprint(
    create_workflows_blueprint(
        verify_token=_verify_firebase_token,
        # Late-bound so each request uses the current module function.
        verify_capture_token=lambda req: _verify_capture_token(req),
        service_provider=lambda: _workflow_service(),
        transcribe_audio=lambda *args: transcribe_audio_bytes(*args),
        transcription_api_key_provider=load_openai_api_key,
        archive_voice_capture_audio=lambda **kwargs: _upload_workflow_voice_audio(**kwargs),
        download_voice_capture_audio=lambda storage_path: _download_workflow_voice_audio(storage_path),
    ),
    url_prefix="/workflows",
)


def _safe_frontend_return_url(candidate: str | None) -> str:
    """Allow redirects only to known frontend origins."""
    if not candidate:
        return FRONTEND_URL
    try:
        parsed = urllib.parse.urlparse(candidate)
    except Exception:
        return FRONTEND_URL
    origin = f"{parsed.scheme}://{parsed.netloc}"
    if origin not in ALLOWED_FRONTEND_ORIGINS:
        return FRONTEND_URL
    path = parsed.path or "/"
    safe_url = f"{origin}{path}"
    if parsed.query:
        safe_url += f"?{parsed.query}"
    return safe_url


def _append_query_params(url: str, params: dict[str, str]) -> str:
    parsed = urllib.parse.urlparse(url)
    query = dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))
    query.update(params)
    return urllib.parse.urlunparse(parsed._replace(query=urllib.parse.urlencode(query)))


def _sanitize_usage_metadata(value, depth: int = 0):
    if depth > 3:
        return None
    if isinstance(value, dict):
        cleaned = {}
        for key, item in value.items():
            key_str = str(key).strip()[:80]
            if not key_str:
                continue
            normalized = _sanitize_usage_metadata(item, depth + 1)
            if normalized is not None:
                cleaned[key_str] = normalized
        return cleaned
    if isinstance(value, list):
        cleaned = []
        for item in value[:12]:
            normalized = _sanitize_usage_metadata(item, depth + 1)
            if normalized is not None:
                cleaned.append(normalized)
        return cleaned
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value
    if value is None:
        return None
    text = re.sub(r"\s+", " ", str(value)).strip()
    return text[:240] if text else None


def _log_usage_event(uid: str, event_name: str, metadata: dict | None = None) -> None:
    normalized_name = re.sub(r"[^a-z0-9:_-]+", "_", (event_name or "").strip().lower())[:80]
    if not normalized_name:
        return
    payload = {
        "event_name": normalized_name,
        "created_at": firestore.SERVER_TIMESTAMP,
    }
    cleaned_metadata = _sanitize_usage_metadata(metadata or {})
    if cleaned_metadata:
        payload["metadata"] = cleaned_metadata
    _get_db().collection("users").document(uid).collection("usage_events").add(payload)


def _serialize_firestore_value(value):
    if value is None:
        return None
    if isinstance(value, datetime):
        return _normalize_datetime(value).isoformat()
    if hasattr(value, "isoformat"):
        try:
            return _normalize_datetime(datetime.fromisoformat(value.isoformat().replace("Z", "+00:00"))).isoformat()
        except Exception:
            pass
    return value


def _ordinal_day(value: int) -> str:
    if 10 <= value % 100 <= 20:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(value % 10, "th")
    return f"{value}{suffix}"


def _format_natural_date(raw) -> str:
    if not raw:
        return ""
    if isinstance(raw, datetime):
        dt = raw
    else:
        text = str(raw).strip()
        iso_match = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", text)
        if iso_match:
            dt = datetime(int(iso_match.group(1)), int(iso_match.group(2)), int(iso_match.group(3)))
        else:
            try:
                dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            except Exception:
                return text
    return f"{dt.strftime('%B')} {_ordinal_day(dt.day)}"


def _normalize_datetime(value: datetime) -> datetime:
    if value.tzinfo is not None and value.utcoffset() is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def _coerce_datetime(raw):
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return _normalize_datetime(raw)
    if hasattr(raw, "isoformat"):
        try:
            return _normalize_datetime(datetime.fromisoformat(raw.isoformat().replace("Z", "+00:00")))
        except Exception:
            pass
    text = str(raw).strip()
    if not text:
        return None
    iso_match = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", text)
    if iso_match:
        return datetime(int(iso_match.group(1)), int(iso_match.group(2)), int(iso_match.group(3)))
    try:
        return _normalize_datetime(datetime.fromisoformat(text.replace("Z", "+00:00")))
    except Exception:
        return None


def _safe_string(value) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    return str(value).strip()


def _safe_string_list(value, limit: int | None = None) -> list[str]:
    if isinstance(value, str):
        items = [value]
    elif isinstance(value, (list, tuple, set)):
        items = list(value)
    else:
        items = []
    cleaned = []
    for item in items:
        text = _safe_string(item)
        if text:
            cleaned.append(text)
        if limit is not None and len(cleaned) >= limit:
            break
    return cleaned


def _safe_int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _empty_research_summary(requester_data: dict | None = None) -> dict:
    requester_data = requester_data or {}
    return {
        "profile": {
            "preferred_name": requester_data.get("preferred_name") or requester_data.get("name") or "",
            "email": requester_data.get("email") or "",
        },
        "summary": {
            "notes_count": 0,
            "reply_count": 0,
            "research_notes_count": 0,
            "styles": {},
            "teaching_context": {"on": 0, "off": 0},
            "events": {},
            "research_weekly": {},
            "research_avg_fit_score": 0,
            "recent_active_users_7d": 0,
            "newly_activated_users_7d": 0,
            "returned_users_7d": 0,
            "core_action_users_7d": 0,
            "anonymized_research_participants": 0,
            "users_count": 0,
        },
        "guide_usage": {},
        "passage_usage_count": 0,
        "top_voices": [],
        "top_frameworks": [],
        "top_problem_themes": [],
        "top_objection_themes": [],
        "top_workflow_stages": [],
        "top_desired_outcomes": [],
        "top_research_segments": [],
        "recommendations": _build_research_recommendations_from_counters(Counter(), Counter(), Counter()),
        "recent_notes": [],
        "recent_events": [],
        "recent_research_notes": [],
        "recent_users": [],
    }


def _sort_key_with_fallback(payload: dict, *keys: str):
    for key in keys:
        value = _coerce_datetime(payload.get(key))
        if value is not None:
            return value
    return datetime.min


def _same_calendar_day(left: datetime | None, right: datetime | None) -> bool:
    if not left or not right:
        return False
    return left.date() == right.date()


def _user_is_founder(uid: str) -> bool:
    user_doc = _get_db().collection("users").document(uid).get()
    if not user_doc.exists:
        return False
    email = str((user_doc.to_dict() or {}).get("email") or "").strip().lower()
    return email in FOUNDER_METRICS_EMAILS


def _email_is_founder(email: str | None) -> bool:
    return _safe_string(email).lower() in FOUNDER_METRICS_EMAILS


def _user_is_excluded_from_founder_metrics(user_data: dict) -> bool:
    email = str((user_data or {}).get("email") or "").strip().lower()
    return email in FOUNDER_METRICS_EXCLUDED_EMAILS


def _user_allows_anonymized_research(user_data: dict) -> bool:
    return bool((user_data or {}).get("allow_anonymized_research"))


def _summarize_research(requester_uid: str) -> dict:
    requester_doc = _get_db().collection("users").document(requester_uid).get()
    requester_data = requester_doc.to_dict() if requester_doc.exists else {}

    now = _normalize_datetime(datetime.now(timezone.utc))
    seven_days_ago = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=6)

    style_counter = Counter()
    teaching_context_counter = Counter()
    voice_counter = Counter()
    framework_counter = Counter()
    event_counter = Counter()
    research_problem_counter = Counter()
    research_objection_counter = Counter()
    research_workflow_counter = Counter()
    research_outcome_counter = Counter()
    research_segment_counter = Counter()
    research_weekly_counter = Counter()
    research_fit_total = 0
    research_notes_count = 0

    total_notes_count = 0
    total_reply_count = 0
    all_recent_notes = []
    all_recent_events = []
    all_research_notes = []
    recent_users = []

    recent_active_users_7d = 0
    newly_activated_users_7d = 0
    returned_users_7d = 0
    core_action_users_7d = 0
    anonymized_research_participants = 0
    anonymous_user_counter = 0

    for user_snap in _get_db().collection("users").stream():
        user_id = user_snap.id
        user_data = user_snap.to_dict() or {}
        if _user_is_excluded_from_founder_metrics(user_data):
            continue
        allows_anonymized_research = _user_allows_anonymized_research(user_data)
        if allows_anonymized_research:
            anonymized_research_participants += 1
        anonymous_user_counter += 1
        anonymous_label = f"Teacher {anonymous_user_counter}"
        user_ref = _get_db().collection("users").document(user_id)
        notes = []
        for note_snap in user_ref.collection("notes").stream():
            note = note_snap.to_dict() or {}
            note["_id"] = note_snap.id
            notes.append(note)
        notes.sort(key=lambda item: _sort_key_with_fallback(item, "created_at", "date"), reverse=True)

        events = []
        for event_snap in user_ref.collection("usage_events").stream():
            event = event_snap.to_dict() or {}
            event["_id"] = event_snap.id
            events.append(event)
        events.sort(key=lambda item: _sort_key_with_fallback(item, "created_at"), reverse=True)

        captures_count = len(notes)
        plays_count = sum(1 for event in events if event.get("event_name") == "played_reflection_audio")
        replies_count = sum(int(note.get("participant_response_count") or 0) for note in notes)
        total_notes_count += captures_count
        total_reply_count += replies_count

        for note in notes:
            style = note.get("reflection_style") or "complete"
            if allows_anonymized_research:
                style_counter[style] += 1
                if note.get("include_teaching_context") is False:
                    teaching_context_counter["off"] += 1
                else:
                    teaching_context_counter["on"] += 1
                for voice in _safe_string_list(note.get("voice_labels")):
                    voice_name = re.sub(r"\s+", " ", voice).strip()
                    if voice_name:
                        voice_counter[voice_name] += 1
                all_recent_notes.append({
                    "id": note.get("_id") or "",
                    "user_id": user_id,
                    "anonymous_label": anonymous_label,
                    "date": _format_natural_date(note.get("date") or note.get("created_at")),
                    "reflection_style": style,
                    "include_teaching_context": note.get("include_teaching_context") is not False,
                    "voices_count": len(_safe_string_list(note.get("voice_labels"))),
                    "_sort_at": _sort_key_with_fallback(note, "created_at", "date"),
                })

        for event in events:
            event_name = event.get("event_name") or "unknown"
            event_counter[event_name] += 1
            all_recent_events.append({
                "id": event.get("_id") or "",
                "user_id": user_id,
                "anonymous_label": anonymous_label,
                "event_name": event_name,
                "created_at": _serialize_firestore_value(event.get("created_at")),
                "metadata": event.get("metadata") if isinstance(event.get("metadata"), dict) else {},
                "_sort_at": _sort_key_with_fallback(event, "created_at"),
            })

        if allows_anonymized_research:
            for framework in _safe_string_list(user_data.get("state_standards")):
                framework_name = re.sub(r"\s+", " ", framework).strip()
                if framework_name:
                    framework_counter[framework_name] += 1

        for research_snap in user_ref.collection("research_notes").stream():
            research_note = research_snap.to_dict() or {}
            coded_research = {
                "problem_themes": _safe_string_list(research_note.get("problem_themes")),
                "objection_themes": _safe_string_list(research_note.get("objection_themes")),
                "workflow_stages": _safe_string_list(research_note.get("workflow_stages")),
                "desired_outcomes": _safe_string_list(research_note.get("desired_outcomes")),
                "segment": _safe_string(research_note.get("segment")),
                "fit_score": max(0, _safe_int(research_note.get("fit_score"), 0)),
            }
            if not any([
                coded_research["problem_themes"],
                coded_research["objection_themes"],
                coded_research["workflow_stages"],
                coded_research["desired_outcomes"],
                coded_research["segment"],
                coded_research["fit_score"],
            ]):
                coded_research = _code_research_note({
                    "top_problem": research_note.get("top_problem") or "",
                    "current_workaround": research_note.get("current_workaround") or "",
                    "strongest_reaction": research_note.get("strongest_reaction") or "",
                    "confusions": research_note.get("confusions") or "",
                    "quote": research_note.get("quote") or "",
                    "next_step": research_note.get("next_step") or "",
                    "role": research_note.get("role") or "",
                    "school_context": research_note.get("school_context") or "",
                    "would_use_weekly": research_note.get("would_use_weekly") or "",
                    "tags": _safe_string_list(research_note.get("tags")),
                })
            research_notes_count += 1
            for item in coded_research["problem_themes"]:
                research_problem_counter[item] += 1
            for item in coded_research["objection_themes"]:
                research_objection_counter[item] += 1
            for item in coded_research["workflow_stages"]:
                research_workflow_counter[item] += 1
            for item in coded_research["desired_outcomes"]:
                research_outcome_counter[item] += 1

            segment = (coded_research["segment"] or "").strip()
            if segment:
                research_segment_counter[segment] += 1

            weekly_signal = _safe_string(research_note.get("would_use_weekly")) or "unspecified"
            research_weekly_counter[weekly_signal] += 1
            research_fit_total += _safe_int(coded_research["fit_score"], 0)

            all_research_notes.append({
                "id": research_snap.id,
                "user_id": user_id,
                "owner_label": (user_data.get("preferred_name") or user_data.get("name") or user_data.get("email") or "Unknown").strip(),
                "teacher_name": _safe_string(research_note.get("teacher_name")),
                "role": _safe_string(research_note.get("role")),
                "school_context": _safe_string(research_note.get("school_context")),
                "top_problem": _safe_string(research_note.get("top_problem")),
                "strongest_reaction": _safe_string(research_note.get("strongest_reaction")),
                "quote": _safe_string(research_note.get("quote")),
                "next_step": _safe_string(research_note.get("next_step")),
                "would_use_weekly": weekly_signal,
                "problem_themes": coded_research["problem_themes"],
                "objection_themes": coded_research["objection_themes"],
                "workflow_stages": coded_research["workflow_stages"],
                "desired_outcomes": coded_research["desired_outcomes"],
                "segment": segment,
                "fit_score": _safe_int(coded_research["fit_score"], 0),
                "_sort_at": _coerce_datetime(research_note.get("created_at")) or datetime.min,
            })

        note_times = [_coerce_datetime(note.get("created_at") or note.get("date")) for note in notes]
        event_times = [_coerce_datetime(event.get("created_at")) for event in events]
        all_activity_times = [value for value in (note_times + event_times) if value is not None]
        last_seen_at = max(all_activity_times) if all_activity_times else None
        first_capture_at = min([value for value in note_times if value is not None], default=None)
        latest_note = notes[0] if notes else {}
        latest_style = latest_note.get("reflection_style") or (user_data.get("reflection_style") or "complete")
        completed_core_action = captures_count > 0 and plays_count > 0

        capture_days = sorted({value.date().isoformat() for value in note_times if value is not None})
        activity_days = sorted({value.date().isoformat() for value in all_activity_times})
        returned_after_first_use = False
        if first_capture_at:
            for day_text in activity_days:
                if day_text != first_capture_at.date().isoformat():
                    returned_after_first_use = True
                    break

        active_in_last_7d = bool(last_seen_at and last_seen_at >= seven_days_ago)
        if active_in_last_7d:
            recent_active_users_7d += 1
        if first_capture_at and first_capture_at >= seven_days_ago:
            newly_activated_users_7d += 1
        if active_in_last_7d and returned_after_first_use:
            returned_users_7d += 1
        if active_in_last_7d and completed_core_action:
            core_action_users_7d += 1

        recent_users.append({
            "user_id": user_id,
            "anonymous_label": anonymous_label,
            "last_seen_at": _serialize_firestore_value(last_seen_at),
            "first_capture_at": _serialize_firestore_value(first_capture_at),
            "captures_count": captures_count,
            "plays_count": plays_count,
            "replies_count": replies_count,
            "activated": captures_count > 0,
            "completed_core_action": completed_core_action,
            "returned_after_first_use": returned_after_first_use,
            "latest_reflection_style": latest_style,
            "allow_anonymized_research": allows_anonymized_research,
            "_sort_at": last_seen_at or datetime.min,
        })

    recent_users.sort(key=lambda item: item.get("_sort_at") or datetime.min, reverse=True)
    all_recent_notes.sort(key=lambda item: item.get("_sort_at") or datetime.min, reverse=True)
    all_recent_events.sort(key=lambda item: item.get("_sort_at") or datetime.min, reverse=True)
    all_research_notes.sort(key=lambda item: item.get("_sort_at") or datetime.min, reverse=True)

    for item in recent_users:
        item.pop("_sort_at", None)
    for item in all_recent_notes:
        item.pop("_sort_at", None)
    for item in all_recent_events:
        item.pop("_sort_at", None)
    for item in all_research_notes:
        item.pop("_sort_at", None)

    return {
        "profile": {
            "preferred_name": requester_data.get("preferred_name") or requester_data.get("name") or "",
            "email": requester_data.get("email") or "",
        },
        "summary": {
            "notes_count": total_notes_count,
            "reply_count": total_reply_count,
            "research_notes_count": research_notes_count,
            "styles": dict(style_counter),
            "teaching_context": {
                "on": teaching_context_counter.get("on", 0),
                "off": teaching_context_counter.get("off", 0),
            },
            "events": dict(event_counter),
            "research_weekly": dict(research_weekly_counter),
            "research_avg_fit_score": round(research_fit_total / research_notes_count, 1) if research_notes_count else 0,
            "recent_active_users_7d": recent_active_users_7d,
            "newly_activated_users_7d": newly_activated_users_7d,
            "returned_users_7d": returned_users_7d,
            "core_action_users_7d": core_action_users_7d,
            "anonymized_research_participants": anonymized_research_participants,
            "users_count": len(recent_users),
        },
        "guide_usage": {},
        "passage_usage_count": 0,
        "top_voices": [{"label": name, "count": count} for name, count in voice_counter.most_common(6)],
        "top_frameworks": [{"label": name, "count": count} for name, count in framework_counter.most_common(6)],
        "top_problem_themes": _top_counter_items(research_problem_counter),
        "top_objection_themes": _top_counter_items(research_objection_counter),
        "top_workflow_stages": _top_counter_items(research_workflow_counter),
        "top_desired_outcomes": _top_counter_items(research_outcome_counter),
        "top_research_segments": _top_counter_items(research_segment_counter),
        "recommendations": _build_research_recommendations_from_counters(
            research_problem_counter,
            research_objection_counter,
            research_outcome_counter,
        ),
        "conference_research": INNEDCO_RESEARCH,
        "recent_notes": all_recent_notes[:8],
        "recent_events": all_recent_events[:20],
        "recent_research_notes": all_research_notes[:12],
        "recent_users": recent_users[:18],
    }


def _requested_google_scopes(include_tasks: bool = False, include_calendar: bool = False) -> list[str]:
    scopes = list(BASE_GOOGLE_SCOPES)
    if include_tasks:
        scopes.append(TASKS_READONLY_SCOPE)
    if include_calendar:
        scopes.append(CALENDAR_READONLY_SCOPE)
    return scopes


def _scopes_from_token_data(token_data: dict | None) -> set[str]:
    if not token_data:
        return set()
    raw = token_data.get("scopes")
    if isinstance(raw, list):
        return {scope for scope in raw if isinstance(scope, str) and scope}
    if isinstance(raw, str):
        return {scope for scope in raw.split() if scope}
    return set()


def _merge_google_token(existing_token: dict | None, new_token: dict) -> dict:
    """Keep the stored token refreshable.

    A token's scopes must be exactly what its refresh token was granted:
    Google rejects a refresh that asks for more (invalid_scope), which
    takes Drive, Tasks and Calendar down together. So a new grant that
    carries its own refresh token replaces the stored one outright; the
    sign-in asks for include_granted_scopes, so Google folds earlier
    grants into it. Only when Google re-issues no refresh token do we keep
    the existing one, and then the existing scopes are the ones it can
    refresh, plus whatever the new access token was just granted."""
    if not existing_token:
        return new_token
    if new_token.get("refresh_token"):
        return new_token

    existing_scopes = _scopes_from_token_data(existing_token)
    new_scopes = _scopes_from_token_data(new_token)
    merged = dict(new_token)
    if existing_token.get("refresh_token"):
        merged["refresh_token"] = existing_token["refresh_token"]
    if existing_scopes or new_scopes:
        merged["scopes"] = sorted(existing_scopes | new_scopes)
    return merged


def _drive_creds(uid: str) -> Credentials | None:
    doc = _get_db().collection("users").document(uid).get()
    if not doc.exists:
        return None
    token_data = doc.to_dict().get("google_drive_token")
    if not token_data:
        return None
    creds = Credentials(
        token=token_data.get("token"),
        refresh_token=token_data.get("refresh_token"),
        token_uri=token_data.get("token_uri", "https://oauth2.googleapis.com/token"),
        client_id=token_data.get("client_id"),
        client_secret=token_data.get("client_secret"),
        scopes=token_data.get("scopes", BASE_GOOGLE_SCOPES),
    )
    if creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
            _get_db().collection("users").document(uid).update(
                {"google_drive_token": json.loads(creds.to_json())}
            )
        except Exception as exc:
            print(f"Token refresh failed for {uid}: {exc}")
            return None
    return creds


# ── Drive helpers ──────────────────────────────────────────────────────────────

def _find_or_create_folder(service, name: str, parent_id: str | None = None) -> str:
    parent_q = f"and '{parent_id}' in parents" if parent_id else "and 'root' in parents"
    q = (f"name='{name}' and mimeType='application/vnd.google-apps.folder' "
         f"{parent_q} and trashed=false")
    files = service.files().list(q=q, fields="files(id)", pageSize=1).execute().get("files", [])
    if files:
        return files[0]["id"]
    meta = {"name": name, "mimeType": "application/vnd.google-apps.folder"}
    if parent_id:
        meta["parents"] = [parent_id]
    return service.files().create(body=meta, fields="id").execute()["id"]


def _drive_service_for_user(uid: str):
    creds = _drive_creds(uid)
    if not creds:
        return None
    return build("drive", "v3", credentials=creds, cache_discovery=False)


def _tasks_service_for_user(uid: str):
    creds = _drive_creds(uid)
    if not creds:
        return None
    return build("tasks", "v1", credentials=creds, cache_discovery=False)


def _user_tasks_connected(user_data: dict | None) -> bool:
    token_scopes = _scopes_from_token_data((user_data or {}).get("google_drive_token"))
    if TASKS_READONLY_SCOPE in token_scopes:
        return True
    return bool((user_data or {}).get("google_tasks_connected"))


def _calendar_service_for_user(uid: str):
    creds = _drive_creds(uid)
    if not creds:
        return None
    return build("calendar", "v3", credentials=creds, cache_discovery=False)


def _user_calendar_connected(user_data: dict | None) -> bool:
    token_scopes = _scopes_from_token_data((user_data or {}).get("google_drive_token"))
    if CALENDAR_READONLY_SCOPE in token_scopes:
        return True
    return bool((user_data or {}).get("google_calendar_connected"))


def _normalize_task_item(item: dict) -> dict:
    return {
        "id": item.get("id", ""),
        "title": (item.get("title") or "").strip(),
        "due": item.get("due"),
        "notes": (item.get("notes") or "").strip(),
        "status": item.get("status", ""),
        "updated": item.get("updated"),
    }


TODAY_OVERVIEW_MAX_CANDIDATES = 8


def _task_due_date(task: dict) -> date | None:
    """Google Tasks stores only a due date; the time part is always midnight UTC."""
    raw = _safe_string(task.get("due"))
    if len(raw) < 10:
        return None
    try:
        return date.fromisoformat(raw[:10])
    except ValueError:
        return None


def _task_title_is_speakable(title: str) -> bool:
    return bool(re.search(r"[A-Za-z0-9]", title or "")) and len(title.strip()) >= 2


def _rank_overview_tasks(items: list[dict], today: date, limit: int = TODAY_OVERVIEW_MAX_CANDIDATES) -> list[dict]:
    """Order open tasks for the spoken overview: due today or overdue first,
    then due this week, then everything else by most recently updated."""
    candidates = []
    for item in items or []:
        task = _normalize_task_item(item)
        if task["status"] == "completed" or not task["id"] or not _task_title_is_speakable(task["title"]):
            continue
        due = _task_due_date(task)
        if due is not None and due <= today:
            bucket = 0
        elif due is not None and due <= today + timedelta(days=7):
            bucket = 1
        else:
            bucket = 2
        task["due_date"] = due.isoformat() if due else ""
        task["bucket"] = bucket
        candidates.append(task)
    # Stable sorts: newest update first, then by due date within the dated
    # buckets, then by bucket.
    candidates.sort(key=lambda t: _safe_string(t.get("updated")), reverse=True)
    candidates.sort(key=lambda t: t["due_date"] if t["bucket"] < 2 else "")
    candidates.sort(key=lambda t: t["bucket"])
    return candidates[:limit]


def _load_overview_tasks(uid: str, user_data: dict, today: date) -> tuple[list[dict], str]:
    """Read open personal tasks for the spoken overview. Read-only. Returns
    (ranked candidates, omission_reason); any failure is a silent omission.
    `today` is the user's local date. No to-do reminders on days off: on
    Saturday and Sunday nothing is fetched at all."""
    if today.weekday() >= 5:
        return [], "weekend"
    if not _user_tasks_connected(user_data):
        return [], "not_connected"
    tasklist_id = _safe_string(user_data.get("google_tasks_list_id"))
    if not tasklist_id:
        return [], "no_list"
    try:
        service = _tasks_service_for_user(uid)
        if not service:
            return [], "no_credentials"
        result = service.tasks().list(
            tasklist=tasklist_id,
            maxResults=100,
            showCompleted=False,
            showHidden=False,
        ).execute()
    except Exception as exc:
        print(f"[{uid}] Tasks overview unavailable: {exc}")
        return [], "api_error"
    ranked = _rank_overview_tasks((result or {}).get("items") or [], today)
    if not ranked:
        return [], "no_open_tasks"
    return ranked, ""


def _overview_task_ref(index: int) -> str:
    return f"T{index + 1}"


def _overview_tasks_used(result: dict, tasks: list[dict]) -> tuple[list[dict], dict | None]:
    """Map the model's task refs back to real tasks, keeping only refs that
    were offered. Nothing is recorded when the overview was not spoken."""
    if not tasks or not _safe_string(((result or {}).get("segments") or {}).get("today_overview")):
        return [], None
    by_ref = {_overview_task_ref(i): t for i, t in enumerate(tasks)}
    claimed = result.get("tasks_used")
    used: list[dict] = []
    for ref in claimed if isinstance(claimed, list) else []:
        task = by_ref.get(_safe_string(ref).upper())
        if task and all(u["id"] != task["id"] for u in used):
            used.append({"id": task["id"], "title": task["title"]})
    drop_task = by_ref.get(_safe_string(result.get("task_drop_suggested")).upper())
    drop = {"id": drop_task["id"], "title": drop_task["title"]} if drop_task else None
    return used, drop


# A bare weekday ("due Sunday") is only unambiguous inside the coming week.
SPOKEN_WEEKDAY_HORIZON_DAYS = 6


def _spoken_due_date(due: date, today: date) -> str:
    """How a due date is said aloud: today, tomorrow, a weekday within the
    next 6 days, otherwise the month and day so a far date never sounds
    like this week."""
    days = (due - today).days
    if days == 0:
        return "today"
    if days == 1:
        return "tomorrow"
    if 1 < days <= SPOKEN_WEEKDAY_HORIZON_DAYS:
        return due.strftime("%A")
    return f"{due.strftime('%B')} {_ordinal_day(due.day)}"


def _spoken_due(task: dict, today: date) -> str:
    due = _task_due_date(task)
    if due is None:
        return ""
    if due < today:
        return "it is overdue"
    return f"it is due {_spoken_due_date(due, today)}"


def _prompt_due(task: dict, today: date) -> str:
    """Due wording handed to the model: the exact spoken form plus the day
    count, so it cannot turn a far date into a bare weekday."""
    due = _task_due_date(task)
    if due is None:
        return "no due date"
    days = (due - today).days
    if days < 0:
        late = -days
        return f"overdue since {due.strftime('%B')} {_ordinal_day(due.day)}, {late} day{'s' if late != 1 else ''} late"
    if days == 0:
        return "due today"
    if days == 1:
        return "due tomorrow"
    return f'due in {days} days; say "{_spoken_due_date(due, today)}"'


def _build_deterministic_today_overview(tasks: list[dict], today: date) -> tuple[str, list[str], str]:
    """Spoken overview without the model: up to three priorities and one
    thing to let go of. Returns (text, task refs named, drop ref)."""
    if not tasks:
        return "", [], ""
    count = len(tasks)
    priority_count = min(3, count - 1) if count > 1 else 1
    priorities = list(range(priority_count))
    drop_index = None
    if count > 1:
        later = [i for i in range(priority_count, count) if tasks[i]["bucket"] > 0]
        drop_index = later[-1] if later else count - 1
    lead_ins = ["Start with", "After that,", "And if there is room,"]
    sentences = ["Here is the shape of the day before anything else."]
    for position, index in enumerate(priorities):
        task = tasks[index]
        due = _spoken_due(task, today)
        sentence = f"{lead_ins[position]} {task['title']}"
        sentence += f", because {due}." if due else "."
        sentences.append(sentence)
    if drop_index is not None:
        sentences.append(
            f"One thing to set down or hand off today: {tasks[drop_index]['title']}. It can wait without costing you."
        )
    refs = [_overview_task_ref(i) for i in priorities]
    drop_ref = _overview_task_ref(drop_index) if drop_index is not None else ""
    return " ".join(sentences), refs, drop_ref


CALENDAR_TODAY_MAX_EVENTS = 12


def _parse_event_edge(raw: dict | None, tz: ZoneInfo) -> tuple[datetime | None, bool]:
    """A Google event edge is either {"dateTime": ...} or, for all-day events,
    {"date": "YYYY-MM-DD"}. Returns (local datetime, is_all_day)."""
    raw = raw or {}
    date_time = _safe_string(raw.get("dateTime"))
    if date_time:
        try:
            parsed = datetime.fromisoformat(date_time.replace("Z", "+00:00"))
        except ValueError:
            return None, False
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=tz)
        return parsed.astimezone(tz), False
    date_only = _safe_string(raw.get("date"))
    if date_only:
        try:
            return datetime.combine(date.fromisoformat(date_only), datetime.min.time(), tzinfo=tz), True
        except ValueError:
            return None, True
    return None, False


def _event_is_declined(item: dict) -> bool:
    for attendee in item.get("attendees") or []:
        if isinstance(attendee, dict) and attendee.get("self") and attendee.get("responseStatus") == "declined":
            return True
    return False


CALENDAR_OWNER_LISTENER = "listener"
CALENDAR_OWNER_OTHER = "other"
CALENDAR_OWNER_UNKNOWN = "unknown"


def _is_calendar_address(email: str) -> bool:
    """A calendar's own id, not a person: shared and imported calendars are
    the organizer of their own events, with self set for the calendar's owner."""
    email = (email or "").lower()
    return email.endswith(".calendar.google.com") or email.endswith("@group.v.calendar.google.com")


def _calendar_person_name(person: dict | None, people_by_email: dict[str, str]) -> str:
    """Spoken name for a creator or organizer: a known person's name, else a
    display name that is not an address. Never an email address."""
    if not isinstance(person, dict):
        return ""
    known = people_by_email.get(_safe_string(person.get("email")).lower(), "")
    if known:
        return known
    name = _safe_string(person.get("displayName"))
    return name[:60] if name and "@" not in name else ""


def _calendar_event_ownership(
    item: dict,
    listener_emails: set[str] | None = None,
    people_by_email: dict[str, str] | None = None,
    calendar_id: str = "",
) -> dict:
    """Whose event this is, for the spoken brief: {"kind", "name", "listener_attending"}.

    A visible event is not the listener's work by default. Shared family
    calendars put other people's plans in front of the listener, and the
    calendar itself is the organizer (with self set) for whoever owns it."""
    listener_emails = {e.lower() for e in (listener_emails or set()) if e}
    people_by_email = people_by_email or {}

    def is_listener(person: dict | None) -> bool:
        if not isinstance(person, dict):
            return False
        email = _safe_string(person.get("email")).lower()
        if email and _is_calendar_address(email):
            return False
        return bool(person.get("self")) or (bool(email) and email in listener_emails)

    attendees = [a for a in (item.get("attendees") or []) if isinstance(a, dict) and not a.get("resource")]
    listener_attending = any(is_listener(a) for a in attendees)
    if listener_attending:
        return {"kind": CALENDAR_OWNER_LISTENER, "name": "", "listener_attending": True}

    organizer = item.get("organizer") if isinstance(item.get("organizer"), dict) else None
    if organizer and _is_calendar_address(_safe_string(organizer.get("email"))):
        organizer = None  # the shared calendar, not a person
    creator = item.get("creator") if isinstance(item.get("creator"), dict) else None

    # A person who organizes an event the listener is not attending owns it;
    # otherwise whoever created it does.
    for person in (organizer, creator):
        if not person or not (_safe_string(person.get("email")) or person.get("self")):
            continue
        if is_listener(person):
            return {"kind": CALENDAR_OWNER_LISTENER, "name": "", "listener_attending": False}
        name = _calendar_person_name(person, people_by_email)
        if name:
            return {"kind": CALENDAR_OWNER_OTHER, "name": name, "listener_attending": False}
        return {"kind": CALENDAR_OWNER_UNKNOWN, "name": "", "listener_attending": False}

    # No creator or organizer: fall back on whose calendar it is.
    calendar_id = (calendar_id or "").lower()
    if calendar_id == "primary" or (calendar_id and calendar_id in listener_emails):
        return {"kind": CALENDAR_OWNER_LISTENER, "name": "", "listener_attending": False}
    if calendar_id in people_by_email:
        return {"kind": CALENDAR_OWNER_OTHER, "name": people_by_email[calendar_id], "listener_attending": False}
    return {"kind": CALENDAR_OWNER_UNKNOWN, "name": "", "listener_attending": False}


def _calendar_event_is_listeners(event: dict) -> bool:
    """Events normalized before ownership existed count as the listener's."""
    return _safe_string(event.get("owner_kind") or CALENDAR_OWNER_LISTENER) == CALENDAR_OWNER_LISTENER


def _normalize_calendar_event(
    item: dict,
    tz: ZoneInfo,
    today: date,
    listener_emails: set[str] | None = None,
    people_by_email: dict[str, str] | None = None,
) -> dict | None:
    """One event as the brief needs it, or None when it should not be spoken:
    cancelled, declined, untitled, or not actually on today's date."""
    if not isinstance(item, dict) or item.get("status") == "cancelled" or _event_is_declined(item):
        return None
    title = _safe_string(item.get("summary"))
    if not _task_title_is_speakable(title):
        return None
    start, all_day = _parse_event_edge(item.get("start"), tz)
    end, _ = _parse_event_edge(item.get("end"), tz)
    if start is None:
        return None
    if all_day:
        # All-day events end on the day after their last day.
        last_day = (end.date() - timedelta(days=1)) if end else start.date()
        if not (start.date() <= today <= last_day):
            return None
    elif start.date() != today:
        return None
    ownership = _calendar_event_ownership(item, listener_emails, people_by_email, _safe_string(item.get("_calendar_id")))
    return {
        "id": _safe_string(item.get("id")),
        "title": title,
        "start": start.isoformat(),
        "end": end.isoformat() if end else "",
        "all_day": all_day,
        "location": _safe_string(item.get("location"))[:120],
        "calendar": _safe_string(item.get("_calendar_name")),
        "people": _calendar_event_people(item),
        "owner_kind": ownership["kind"],
        "owner_name": ownership["name"],
        "listener_attending": ownership["listener_attending"],
    }


def _calendar_event_people(item: dict, limit: int = 6) -> list[str]:
    """Display names of the other people on an event. When the listener is
    attending, these are who they meet. No email addresses: a name that
    cannot be spoken is left out."""
    people = []
    for attendee in item.get("attendees") or []:
        if not isinstance(attendee, dict) or attendee.get("self") or attendee.get("resource"):
            continue
        if attendee.get("responseStatus") == "declined":
            continue
        name = _safe_string(attendee.get("displayName"))
        if not name or "@" in name or name in people:
            continue
        people.append(name[:60])
        if len(people) >= limit:
            break
    return people


def _spoken_clock(value: datetime) -> str:
    hour = value.hour % 12 or 12
    suffix = "AM" if value.hour < 12 else "PM"
    if value.minute == 0:
        return f"{hour} {suffix}"
    return f"{hour}:{value.minute:02d} {suffix}"


def _spoken_event_time(event: dict) -> str:
    if event.get("all_day"):
        return "all day"
    start = datetime.fromisoformat(event["start"])
    text = _spoken_clock(start)
    if event.get("end"):
        end = datetime.fromisoformat(event["end"])
        if end > start:
            text += f" to {_spoken_clock(end)}"
    return text


def _event_day_and_part(event: dict) -> str:
    """Weekday and part of day ("Saturday afternoon") for the prompt, so the
    model can tell a weekend drink from a school meeting."""
    if event.get("all_day"):
        return ""
    start = datetime.fromisoformat(event["start"])
    return f"{start.strftime('%A')} {_part_of_day(start.hour)}"


def _is_commute_day(user_data: dict, local_now: datetime, calendar_events: list[dict] | None) -> bool:
    if local_now.weekday() < 5:
        return True
    home = _normalize_for_match(_safe_string(user_data.get("home_address")))
    for event in calendar_events or []:
        if not _calendar_event_is_listeners(event):
            continue
        location = _normalize_for_match(_safe_string(event.get("location")))
        if not event.get("all_day") and location and location != home:
            return True
    return False


def _calendar_event_ref(index: int) -> str:
    return f"C{index + 1}"


def _load_calendar_events(
    uid: str,
    user_data: dict,
    local_now: datetime,
    people_by_email: dict[str, str] | None = None,
) -> tuple[list[dict], str]:
    """Read today's events from the calendars the user shows in Google
    Calendar. Read-only. Returns (events in start order, omission_reason);
    any failure is a silent omission, the way tasks and weather are.

    people_by_email maps known addresses to names (from the private context
    pack), so an event someone else added can be spoken as theirs."""
    if not _user_calendar_connected(user_data):
        return [], "not_connected"
    tz = local_now.tzinfo if isinstance(local_now.tzinfo, ZoneInfo) else ZoneInfo(_safe_timezone_name(user_data.get("daily_feed_timezone")))
    today = local_now.date()
    day_start = datetime.combine(today, datetime.min.time(), tzinfo=tz)
    day_end = day_start + timedelta(days=1)
    try:
        service = _calendar_service_for_user(uid)
        if not service:
            return [], "no_credentials"
        calendars = (service.calendarList().list(minAccessRole="reader", maxResults=50).execute() or {}).get("items") or []
        chosen = [c for c in calendars if isinstance(c, dict) and (c.get("selected") or c.get("primary"))]
        if not chosen:
            chosen = [{"id": "primary", "summary": ""}]
        # The listener is the signed-in account; their primary calendar id is
        # their address.
        listener_emails = {_safe_string(user_data.get("email")).lower()}
        for calendar in calendars:
            if isinstance(calendar, dict) and calendar.get("primary") and "@" in _safe_string(calendar.get("id")):
                listener_emails.add(_safe_string(calendar.get("id")).lower())
        listener_emails.discard("")
        raw_events: list[dict] = []
        for calendar in chosen:
            calendar_id = _safe_string(calendar.get("id")) or "primary"
            result = service.events().list(
                calendarId=calendar_id,
                timeMin=day_start.isoformat(),
                timeMax=day_end.isoformat(),
                singleEvents=True,
                orderBy="startTime",
                maxResults=50,
            ).execute() or {}
            for item in result.get("items") or []:
                if isinstance(item, dict):
                    raw_events.append({
                        **item,
                        "_calendar_name": _safe_string(calendar.get("summary")),
                        "_calendar_id": "primary" if calendar.get("primary") else calendar_id,
                    })
    except Exception as exc:
        print(f"[{uid}] Calendar unavailable: {exc}")
        return [], "api_error"
    events = []
    seen: set[tuple[str, str]] = set()
    for item in raw_events:
        event = _normalize_calendar_event(item, tz, today, listener_emails, people_by_email)
        if not event:
            continue
        key = (event["title"].lower(), event["start"])
        if key in seen:
            continue
        seen.add(key)
        events.append(event)
    events.sort(key=lambda e: (not e["all_day"], e["start"]))
    if not events:
        return [], "no_events_today"
    return events[:CALENDAR_TODAY_MAX_EVENTS], ""


def _calendar_event_family_label(event: dict) -> str:
    """Where an event of unknown ownership sits, without saying whose it is."""
    calendar = _safe_string(event.get("calendar"))
    if calendar and "@" not in calendar:
        return f"the {calendar} calendar" if not calendar.lower().startswith("the ") else calendar
    return "the shared calendar"


def _calendar_event_third_party_sentence(event: dict) -> str:
    """One sentence for an event that is not the listener's: the owner's
    activity when known, otherwise a family-calendar item with no owner."""
    when = _spoken_event_time(event)
    if event.get("all_day"):
        timing = "all day"
    else:
        timing = f"from {when}" if " to " in when else f"at {when}"
    name = _safe_string(event.get("owner_name"))
    if _safe_string(event.get("owner_kind")) == CALENDAR_OWNER_OTHER and name:
        return f"{name} has {event['title']} {timing}."
    return f"On {_calendar_event_family_label(event)}, {event['title']}, {timing}."


def _calendar_event_owner_note(event: dict) -> str:
    """Whose event, for the prompt line. Names only, never addresses."""
    calendar = _safe_string(event.get("calendar"))
    on_calendar = f' on the "{calendar}" calendar' if calendar and "@" not in calendar else ""
    kind = _safe_string(event.get("owner_kind") or CALENDAR_OWNER_LISTENER)
    if kind == CALENDAR_OWNER_LISTENER:
        if event.get("listener_attending"):
            return f"the listener is attending{on_calendar}"
        return f"the listener's own plan{on_calendar}"
    name = _safe_string(event.get("owner_name"))
    if kind == CALENDAR_OWNER_OTHER and name:
        return f"{name}'s event, added by {name}{on_calendar}; the listener is not attending"
    return f"owner unknown{on_calendar or ' on a shared calendar'}; the listener is not attending"


def _build_deterministic_calendar_today(events: list[dict]) -> str:
    """Spoken calendar walk-through without the model: all-day items, then
    the timed appointments in order, with a note on the first open stretch.
    Other people's events are spoken as theirs, after the listener's own."""
    if not events:
        return ""
    own = [e for e in events if _calendar_event_is_listeners(e)]
    others = [e for e in events if not _calendar_event_is_listeners(e)]
    all_day = [e for e in own if e.get("all_day")]
    timed = [e for e in own if not e.get("all_day")]
    sentences = []
    if all_day:
        names = ", ".join(e["title"] for e in all_day[:3])
        sentences.append(f"Running through the whole day: {names}.")
    if timed:
        count = len(timed)
        sentences.append(f"You have {count} appointment{'s' if count != 1 else ''} on the calendar today.")
        for event in timed[:5]:
            line = f"At {_spoken_event_time(event)}, {event['title']}"
            if event.get("location"):
                line += f", at {event['location']}"
            sentences.append(line + ".")
        if count > 5:
            sentences.append(f"And {count - 5} more after that.")
    else:
        sentences.append("No timed appointments of your own today, so the hours are yours to shape." if others else
                         "No timed appointments today, so the hours are yours to shape.")
    for event in others[:3]:
        sentences.append(_calendar_event_third_party_sentence(event))
    return " ".join(sentences)


def _find_or_create_media_folder(service) -> str:
    return _find_or_create_folder(service, "memnon-media")


def _is_audio(f: dict) -> bool:
    return (f.get("mimeType") in AUDIO_MIME_TYPES or
            any(f.get("name", "").lower().endswith(ext) for ext in AUDIO_EXTENSIONS))


def _normalize_narration_voice(raw: str | None) -> str:
    if raw in NARRATION_VOICES:
        return raw  # type: ignore[return-value]
    return DEFAULT_NARRATION_VOICE


def _normalize_reflection_style(raw: str | None) -> str:
    if raw in {"practical", "grounded", "complete"}:
        return raw  # type: ignore[return-value]
    return "complete"


def _coerce_bool(raw, default: bool = True) -> bool:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    return str(raw).strip().lower() not in {"0", "false", "off", "no", ""}


def _safe_timezone_name(raw: str | None) -> str:
    candidate = _safe_string(raw) or DEFAULT_DAILY_FEED_TIMEZONE
    try:
        ZoneInfo(candidate)
        return candidate
    except Exception:
        return DEFAULT_DAILY_FEED_TIMEZONE


def _daily_feed_local_now(user_data: dict, now_utc: datetime | None = None) -> datetime:
    base = now_utc if now_utc is not None else datetime.now(timezone.utc)
    if base.tzinfo is None:
        base = base.replace(tzinfo=timezone.utc)
    tz_name = _safe_timezone_name(user_data.get("daily_feed_timezone"))
    return base.astimezone(ZoneInfo(tz_name))


def _daily_feed_date_key(user_data: dict, now_utc: datetime | None = None) -> str:
    return _daily_feed_local_now(user_data, now_utc).date().isoformat()


def _daily_feed_publish_hour(user_data: dict) -> int:
    hour = _safe_int(user_data.get("daily_feed_publish_hour_local"), DEFAULT_DAILY_FEED_PUBLISH_HOUR)
    return min(23, max(0, hour))


def _generate_daily_feed_token() -> str:
    return secrets.token_urlsafe(24)


def _daily_feed_url_for_token(token: str) -> str:
    return f"{DAILY_FEED_ROUTE_BASE}/{urllib.parse.quote(token)}.xml"


def _daily_feed_audio_url(token: str, episode_id: str) -> str:
    return f"{DAILY_FEED_ROUTE_BASE}/{urllib.parse.quote(token)}/{urllib.parse.quote(episode_id)}.mp3"


def _ensure_daily_feed_config(uid: str, user_data: dict, enable: bool | None = None) -> dict:
    user_data = dict(user_data or {})
    updates = {}

    token = _safe_string(user_data.get("daily_feed_token"))
    if not token:
        token = _generate_daily_feed_token()
        updates["daily_feed_token"] = token

    tz_name = _safe_timezone_name(user_data.get("daily_feed_timezone"))
    if _safe_string(user_data.get("daily_feed_timezone")) != tz_name:
        updates["daily_feed_timezone"] = tz_name

    publish_hour = user_data.get("daily_feed_publish_hour_local")
    if publish_hour is None or _safe_int(publish_hour, -1) not in range(24):
        updates["daily_feed_publish_hour_local"] = DEFAULT_DAILY_FEED_PUBLISH_HOUR

    if enable is True and not _coerce_bool(user_data.get("daily_feed_enabled"), False):
        updates["daily_feed_enabled"] = True
    elif enable is False and _coerce_bool(user_data.get("daily_feed_enabled"), False):
        updates["daily_feed_enabled"] = False

    if updates:
        _get_db().collection("users").document(uid).set(updates, merge=True)
        user_data.update(updates)

    return user_data


def _daily_feed_episode_ref(uid: str, episode_id: str):
    return _get_db().collection("users").document(uid).collection("daily_feed_episodes").document(episode_id)


def _load_latest_daily_feed_episode(uid: str) -> dict | None:
    docs = list(
        _get_db()
        .collection("users")
        .document(uid)
        .collection("daily_feed_episodes")
        .order_by("published_at", direction=firestore.Query.DESCENDING)
        .limit(1)
        .stream()
    )
    if not docs:
        return None
    snap = docs[0]
    payload = snap.to_dict() or {}
    payload["id"] = snap.id
    return payload


def _feed_listen_ua_family(user_agent: str) -> str:
    """Coarse client family from a User-Agent; never the raw string."""
    ua = (user_agent or "").lower()
    for needle, family in (
        ("overcast", "overcast"),
        ("pocket casts", "pocket_casts"),
        ("pocketcasts", "pocket_casts"),
        ("castro", "castro"),
        ("spotify", "spotify"),
        ("podcasts/", "apple_podcasts"),
        ("applecoremedia", "apple_podcasts"),
        ("itunes", "apple_podcasts"),
        ("watchos", "apple_watch"),
        ("mozilla", "browser"),
    ):
        if needle in ua:
            return family
    return "other" if ua else "unknown"


def _feed_listen_range_start(range_header: str) -> int | None:
    match = re.match(r"\s*bytes\s*=\s*(\d*)\s*-", range_header or "")
    if not match:
        return None
    return int(match.group(1)) if match.group(1) else 0


def _coerce_utc(raw) -> datetime | None:
    """_coerce_datetime returns naive UTC; make it aware for clock math."""
    value = _coerce_datetime(raw)
    return value.replace(tzinfo=timezone.utc) if value is not None else None


def _record_feed_listen(uid: str, kind: str, episode_id: str, published_at=None, now_utc: datetime | None = None) -> None:
    """Log one audio fetch: when, Range start, client family. No IP, no raw
    User-Agent. Fail-silent: logging never blocks the audio."""
    try:
        now_utc = now_utc or datetime.now(timezone.utc)
        range_header = request.headers.get("Range", "")
        published = _coerce_utc(published_at)
        _get_db().collection("users").document(uid).collection(DAILY_FEED_LISTENS_COLLECTION).add({
            "fetched_at": now_utc,
            "kind": kind,
            "episode_id": episode_id,
            "range_present": bool(range_header),
            "range_start": _feed_listen_range_start(range_header),
            "ua_family": _feed_listen_ua_family(request.headers.get("User-Agent", "")),
            "minutes_after_publish": (
                round((now_utc - published).total_seconds() / 60, 1) if published is not None else None
            ),
        })
    except Exception as exc:
        print(f"[{uid}] Feed listen not logged: {type(exc).__name__}")


def _load_feed_listens(uid: str, now_utc: datetime) -> list[dict]:
    since = now_utc - timedelta(days=DAILY_FEED_LISTEN_WINDOW_DAYS)
    docs = (
        _get_db().collection("users").document(uid).collection(DAILY_FEED_LISTENS_COLLECTION)
        .where("fetched_at", ">=", since)
        .limit(DAILY_FEED_LISTEN_FETCH_LIMIT)
        .stream()
    )
    return [doc.to_dict() or {} for doc in docs]


def _estimate_listening_time(listens: list[dict], tz: ZoneInfo) -> dict:
    """When the listener actually plays the brief, learned from audio fetches.

    Heuristic: a fetch looks like playback when its Range starts past byte 0
    (streaming or resuming), when it repeats an earlier fetch of the same
    episode, or when it comes at least DAILY_FEED_PREFETCH_WINDOW_MINUTES
    after publish. Anything else (the first unranged or bytes=0- fetch right
    after publish) is the app's prefetch and is ignored. Per local day the
    earliest playback-shaped fetch counts; the estimate is the median of those
    times. Fewer than DAILY_FEED_LISTEN_MIN_DAYS days -> unknown."""
    ordered = sorted(
        (item for item in listens if _coerce_utc(item.get("fetched_at")) is not None),
        key=lambda item: _coerce_utc(item.get("fetched_at")),
    )
    seen: set[tuple[str, str]] = set()
    first_by_day: dict[date, datetime] = {}
    prefetch_ignored = 0
    for item in ordered:
        fetched = _coerce_utc(item.get("fetched_at"))
        key = (_safe_string(item.get("kind")), _safe_string(item.get("episode_id")))
        repeat = key in seen
        seen.add(key)
        range_start = item.get("range_start")
        minutes_after = item.get("minutes_after_publish")
        late = isinstance(minutes_after, (int, float)) and minutes_after >= DAILY_FEED_PREFETCH_WINDOW_MINUTES
        if not (repeat or (isinstance(range_start, int) and range_start > 0) or late):
            prefetch_ignored += 1
            continue
        local = fetched.astimezone(tz)
        if local.date() not in first_by_day or local < first_by_day[local.date()]:
            first_by_day[local.date()] = local
    minutes = sorted(t.hour * 60 + t.minute for t in first_by_day.values())
    estimate = {
        "known": len(minutes) >= DAILY_FEED_LISTEN_MIN_DAYS,
        "days_observed": len(minutes),
        "fetches_considered": len(ordered),
        "prefetch_ignored": prefetch_ignored,
        "minute_of_day": None,
    }
    if estimate["known"]:
        mid = len(minutes) // 2
        estimate["minute_of_day"] = minutes[mid] if len(minutes) % 2 else (minutes[mid - 1] + minutes[mid]) // 2
    return estimate


def _part_of_day(hour: int) -> str:
    # The brief releases a little after 4 AM; that is morning, not night.
    if 4 <= hour < 12:
        return "morning"
    if 12 <= hour < 17:
        return "afternoon"
    if 17 <= hour < 21:
        return "evening"
    return "night"


def _spoken_minute_of_day(minute_of_day: int) -> str:
    return _spoken_clock(datetime(2000, 1, 1, minute_of_day // 60, minute_of_day % 60))


def _build_daily_feed_status(uid: str, user_data: dict, now_utc: datetime | None = None) -> dict:
    enabled = _coerce_bool((user_data or {}).get("daily_feed_enabled"), False)
    timezone_name = _safe_timezone_name((user_data or {}).get("daily_feed_timezone"))
    publish_hour = _daily_feed_publish_hour(user_data or {})
    local_now = _daily_feed_local_now(user_data or {}, now_utc)
    today_key = _daily_feed_date_key(user_data or {}, now_utc)
    publish_at_local = local_now.replace(hour=publish_hour, minute=0, second=0, microsecond=0)

    latest = _load_latest_daily_feed_episode(uid)
    latest_episode = None
    latest_date_key = ""
    if latest:
        latest_date_key = _safe_string(latest.get("date_key"))
        latest_episode = {
            "id": _safe_string(latest.get("id") or latest.get("date_key")),
            "title": _safe_string(latest.get("title")),
            "description": _safe_string(latest.get("description")),
            "episode_type": _safe_string(latest.get("episode_type")),
            "date_key": latest_date_key,
            "published_at": _serialize_firestore_value(latest.get("published_at")),
            # None means the episode predates the record, not that no voice
            # shaped it; Today must not render a voices line from None.
            "guide_voices_used": (
                [
                    {"guide_id": _safe_string(v.get("guide_id")), "author": _safe_string(v.get("author"))}
                    for v in latest["guide_voices_used"]
                    if isinstance(v, dict) and _safe_string(v.get("author"))
                ]
                if isinstance(latest.get("guide_voices_used"), list)
                else None
            ),
        }

    state = "disabled"
    if enabled:
        if latest_episode and latest_date_key == today_key:
            state = "ready"
        elif local_now < publish_at_local:
            state = "scheduled"
        elif local_now < publish_at_local + timedelta(minutes=90):
            state = "preparing"
        else:
            state = "missing"

    return {
        "enabled": enabled,
        "state": state,
        "timezone": timezone_name,
        "publish_hour_local": publish_hour,
        "today_key": today_key,
        "scheduled_for_local": publish_at_local.isoformat(),
        "latest_episode": latest_episode,
        "last_generated_at": _serialize_firestore_value((user_data or {}).get("daily_feed_last_generated_at")),
        "last_attempted_at": _serialize_firestore_value((user_data or {}).get("daily_feed_last_attempted_at")),
        "last_error": _safe_string((user_data or {}).get("daily_feed_last_error")),
        "last_error_at": _serialize_firestore_value((user_data or {}).get("daily_feed_last_error_at")),
    }


def _daily_feed_audio_storage_path(uid: str, episode_id: str) -> str:
    return f"{DAILY_FEED_AUDIO_PREFIX}/{uid}/{episode_id}.mp3"


def _get_storage_bucket():
    _get_db()
    return storage.bucket()


# Feed audio (daily briefings and library episodes) lives in its own bucket. The default
# bucket is the Cloud Functions upload bucket, which deletes every object after one day,
# so a daily episode used to vanish before the next one replaced it. The feed bucket keeps
# library audio and deletes daily-feed/ objects after 30 days (bucket lifecycle rule).
FEED_AUDIO_BUCKET = os.environ.get("MEMNON_FEED_AUDIO_BUCKET", "memnon-app-feed-audio")


def _get_feed_audio_bucket():
    _get_db()
    return storage.bucket(FEED_AUDIO_BUCKET)


def _upload_daily_feed_audio(uid: str, episode_id: str, audio_bytes: bytes) -> str:
    path = _daily_feed_audio_storage_path(uid, episode_id)
    blob = _get_feed_audio_bucket().blob(path)
    blob.upload_from_string(audio_bytes, content_type="audio/mpeg")
    return path


def _download_daily_feed_audio(storage_path: str) -> bytes:
    blob = _get_feed_audio_bucket().blob(storage_path)
    return blob.download_as_bytes()


# Library feed: a second private feed on the same token that keeps every episode
# (readings, recorded talks), unlike the daily feed, which only serves the latest.
LIBRARY_FEED_AUDIO_PREFIX = "library-feed"
LIBRARY_FEED_EPISODE_LIMIT = 300


def _library_feed_url_for_token(token: str) -> str:
    return f"{DAILY_FEED_ROUTE_BASE}/{urllib.parse.quote(token)}/library.xml"


def _library_feed_audio_url(token: str, episode_id: str) -> str:
    return f"{DAILY_FEED_ROUTE_BASE}/{urllib.parse.quote(token)}/library/{urllib.parse.quote(episode_id)}.mp3"


def _library_feed_audio_storage_path(uid: str, episode_id: str) -> str:
    return f"{LIBRARY_FEED_AUDIO_PREFIX}/{uid}/{episode_id}.mp3"


def _load_library_feed_episodes(uid: str) -> list[dict]:
    docs = (
        _get_db()
        .collection("users")
        .document(uid)
        .collection("library_episodes")
        .order_by("published_at", direction=firestore.Query.DESCENDING)
        .limit(LIBRARY_FEED_EPISODE_LIMIT)
        .stream()
    )
    episodes = []
    for snap in docs:
        payload = snap.to_dict() or {}
        payload["id"] = snap.id
        episodes.append(payload)
    return episodes


def _user_for_feed_token(token: str):
    matches = list(_get_db().collection("users").where("daily_feed_token", "==", token).limit(1).stream())
    return matches[0] if matches else None


WORKFLOW_VOICE_AUDIO_PREFIX = "workflow-voice-audio"


def _workflow_voice_audio_storage_path(uid: str, capture_id: str, filename: str) -> str:
    suffix = Path(filename or "").suffix.lower() or ".webm"
    return f"{WORKFLOW_VOICE_AUDIO_PREFIX}/{uid}/{capture_id}{suffix}"


def _upload_workflow_voice_audio(
    uid: str,
    capture_id: str,
    audio_bytes: bytes,
    filename: str,
    content_type: str,
) -> str:
    path = _workflow_voice_audio_storage_path(uid, capture_id, filename)
    blob = _get_storage_bucket().blob(path)
    blob.upload_from_string(audio_bytes, content_type=content_type or "audio/webm")
    return path


def _download_workflow_voice_audio(storage_path: str) -> bytes:
    blob = _get_storage_bucket().blob(storage_path)
    return blob.download_as_bytes()


def _maybe_archive_workflow_voice_audio(
    uid: str,
    capture_id: str,
    audio_bytes: bytes,
    filename: str,
    content_type: str,
) -> dict[str, object] | None:
    try:
        storage_path = _upload_workflow_voice_audio(
            uid,
            capture_id,
            audio_bytes,
            filename,
            content_type,
        )
    except Exception as exc:
        print(f"[{uid}] Warning: workflow voice audio archive failed: {exc}")
        return None
    return {
        "source_audio_storage_path": storage_path,
        "source_audio_content_type": content_type,
        "source_audio_filename": filename,
        "source_audio_size_bytes": len(audio_bytes),
    }


def _estimate_audio_duration_seconds(text: str) -> int:
    words = len(re.findall(r"\b\S+\b", text or ""))
    if words <= 0:
        return 0
    return max(10, int(round(words / 2.5)))


def _daily_feed_note_identity_keys(note: dict) -> set[str]:
    keys: set[str] = set()
    bridge_capture_id = _safe_string(note.get("bridge_capture_id"))
    if bridge_capture_id:
        keys.add(f"bridge:{bridge_capture_id}")

    date_text = _safe_string(note.get("date"))
    title = _safe_string(note.get("title")).lower()
    anchor = _safe_string(note.get("insight") or note.get("summary")).lower()
    if date_text and title and anchor:
        keys.add(f"content:{date_text}|{title}|{anchor}")
    return keys


def _load_recent_feed_notes(uid: str, limit: int = DEFAULT_DAILY_FEED_RECENT_NOTE_LIMIT) -> list[dict]:
    user_ref = _get_db().collection("users").document(uid)
    docs = []
    seen_keys: set[tuple[str, str]] = set()
    seen_identity_keys: set[str] = set()
    for collection_name in (DAILY_FEED_NOTES_COLLECTION, "notes"):
        notes_ref = user_ref.collection(collection_name)
        for field_name in ("created_at", "date"):
            try:
                field_docs = list(
                    notes_ref.order_by(field_name, direction=firestore.Query.DESCENDING).limit(limit).stream()
                )
            except Exception:
                continue
            for doc in field_docs:
                doc_key = (collection_name, doc.id)
                if not doc.exists or doc_key in seen_keys:
                    continue
                seen_keys.add(doc_key)
                payload = doc.to_dict() or {}
                payload["_id"] = doc.id
                identity_keys = _daily_feed_note_identity_keys(payload)
                if identity_keys and seen_identity_keys.intersection(identity_keys):
                    continue
                seen_identity_keys.update(identity_keys)
                docs.append(payload)
    docs.sort(key=lambda item: _sort_key_with_fallback(item, "created_at", "date"), reverse=True)
    return docs[:limit]


def _daily_feed_has_recent_reflection(notes: list[dict], now_local: datetime) -> bool:
    cutoff = now_local.date() - timedelta(days=DEFAULT_DAILY_FEED_STANDARD_LOOKBACK_DAYS)
    for note in notes:
        note_dt = _coerce_datetime(note.get("created_at") or note.get("date"))
        if note_dt and note_dt.date() >= cutoff:
            return True
    return False


def _build_feed_note_brief(note: dict) -> str:
    pieces = []
    title = _safe_string(note.get("title"))
    if title:
        pieces.append(f"Title: {title}")
    date_text = _safe_string(note.get("date"))
    if date_text:
        pieces.append(f"Date: {date_text}")
    insight = _safe_string(note.get("insight"))
    if insight:
        pieces.append(f"Insight: {insight}")
    summary = _safe_string(note.get("summary"))
    if summary:
        pieces.append(f"Summary: {summary}")
    themes = _safe_string_list(note.get("themes"), limit=5)
    if themes:
        pieces.append("Themes: " + ", ".join(themes))
    replies = int(note.get("participant_response_count") or 0)
    if replies:
        pieces.append(f"Replies: {replies}")
    response_summary = _safe_string(note.get("participant_response_summary") or note.get("participant_response_excerpt"))
    if response_summary:
        pieces.append(f"Teacher follow-up: {response_summary}")
    voices = _safe_string_list(note.get("voice_labels"), limit=3)
    if voices:
        pieces.append("Voices: " + ", ".join(voices))
    return "\n".join(pieces)


def _daily_feed_continuity_anchor(notes: list[dict]) -> str:
    for note in notes:
        for key in ("insight", "summary", "title"):
            text = _safe_string(note.get(key))
            if text:
                return text[:220]
    return ""


def _daily_feed_present_day_anchor(local_now: datetime) -> str:
    return f"Today is {local_now.strftime('%A, %B')} {_ordinal_day(local_now.day)}."


def _daily_feed_fresh_notes(notes: list[dict], today: date) -> tuple[list[dict], int]:
    """Drop notes older than DAILY_FEED_NOTE_MAX_AGE_DAYS. Undated notes stay:
    their age is unknown, not old. Returns (kept, dropped_count)."""
    cutoff = today - timedelta(days=DAILY_FEED_NOTE_MAX_AGE_DAYS)
    kept = []
    for note in notes:
        note_dt = _coerce_datetime(note.get("created_at") or note.get("date"))
        if note_dt and note_dt.date() < cutoff:
            continue
        kept.append(note)
    return kept, len(notes) - len(kept)


def _daily_feed_thread_key(note: dict) -> str:
    """Stable key for 'the same thread' across days."""
    bridge = _safe_string(note.get("bridge_capture_id"))
    if bridge:
        return f"bridge:{bridge}"
    doc_id = _safe_string(note.get("_id"))
    if doc_id:
        return f"doc:{doc_id}"
    return "title:" + _safe_string(note.get("title")).lower()


def _daily_feed_note_ref(index: int) -> str:
    return f"N{index + 1}"


def _load_prior_daily_feed_episodes(uid: str, today: date, days: int = DAILY_FEED_THREAD_WINDOW_DAYS) -> list[dict]:
    """Published episodes from the `days` before today, newest first. Read-only."""
    docs = (
        _get_db()
        .collection("users")
        .document(uid)
        .collection("daily_feed_episodes")
        .order_by("date_key", direction=firestore.Query.DESCENDING)
        .limit(days + 3)
        .stream()
    )
    earliest = (today - timedelta(days=days)).isoformat()
    episodes = []
    for doc in docs:
        payload = doc.to_dict() or {}
        date_key = _safe_string(payload.get("date_key") or doc.id)
        if earliest <= date_key < today.isoformat():
            payload["date_key"] = date_key
            episodes.append(payload)
    episodes.sort(key=lambda e: e["date_key"], reverse=True)
    return episodes


def _daily_feed_capped_threads(prior_episodes: list[dict]) -> dict[str, int]:
    """Thread keys that already led DAILY_FEED_THREAD_LEAD_LIMIT times in the window."""
    counts: dict[str, int] = {}
    for episode in prior_episodes:
        key = _safe_string((episode.get("generation_meta") or {}).get("lead_thread_key"))
        if key:
            counts[key] = counts.get(key, 0) + 1
    return {key: count for key, count in counts.items() if count >= DAILY_FEED_THREAD_LEAD_LIMIT}


def _normalize_daily_feed_theme(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]+", "", _safe_string(text).lower())).strip()


def _daily_feed_title_theme(title: str) -> str:
    """The theme half of 'November 27 — Theme', normalised for comparison."""
    text = _safe_string(title)
    for separator in (" — ", " – ", " - ", ": "):
        if separator in text:
            text = text.split(separator, 1)[1]
            break
    return _normalize_daily_feed_theme(text)


def _clip_daily_feed_theme(text: str, limit: int = 64) -> str:
    text = re.sub(r"\s+", " ", _safe_string(text)).strip().rstrip(".!?,;:")
    if len(text) > limit:
        text = text[:limit].rsplit(" ", 1)[0].rstrip(".!?,;:")
    return text[:1].upper() + text[1:]


def _daily_feed_recent_voice_ids(user_data: dict, today: date) -> set[str]:
    """source_ids spoken in the DAILY_FEED_VOICE_REPEAT_DAYS before today."""
    earliest = (today - timedelta(days=DAILY_FEED_VOICE_REPEAT_DAYS)).isoformat()
    ids = set()
    for entry in user_data.get(DAILY_FEED_VOICE_HISTORY_FIELD) or []:
        if not isinstance(entry, dict):
            continue
        day = _safe_string(entry.get("date"))
        if earliest <= day < today.isoformat() and _safe_string(entry.get("source_id")):
            ids.add(entry["source_id"])
    return ids


def _daily_feed_updated_voice_history(history: list, voices_used: list[dict], today: date) -> list[dict]:
    """Replace today's entries with this episode's voices; keep 60 days."""
    earliest = (today - timedelta(days=DAILY_FEED_VOICE_REPEAT_DAYS * 2)).isoformat()
    kept = [
        entry for entry in (history or [])
        if isinstance(entry, dict)
        and earliest <= _safe_string(entry.get("date")) < today.isoformat()
    ]
    for voice in voices_used or []:
        for source_id in voice.get("source_ids") or []:
            kept.append({"source_id": source_id, "guide_id": voice.get("guide_id", ""), "date": today.isoformat()})
    return kept


_PROPER_TERM = re.compile(r"\b(?:[A-Z]{2,}|[A-Z][a-z]{2,}(?:\s+[A-Z][a-z]{2,})*)\b")
_COMMON_CAPITALIZED = {
    "the", "this", "that", "these", "today", "you", "your", "and", "but", "for", "with", "what", "when",
    "while", "each", "every", "may", "remember", "consider", "take", "keep", "let", "good", "morning",
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
    "january", "february", "march", "april", "june", "july", "august", "september", "october",
    "november", "december", "summary", "title", "date", "insight", "themes", "recent", "open", "therapy",
}


def _daily_feed_context_pack_terms_used(script_text: str, pack_markdown: str, other_context: str) -> list[str]:
    """Proper names that appear only in the context pack and also in the
    script. The model's own context_pack_used claim proved unreliable."""
    other = other_context.lower()
    terms = set()
    for match in _PROPER_TERM.findall(pack_markdown or ""):
        for term in {match, match.split()[0]}:
            key = term.lower()
            if key in _COMMON_CAPITALIZED or key in other:
                continue
            terms.add(term)
    script = script_text or ""
    return sorted(t for t in terms if re.search(rf"\b{re.escape(t)}\b", script))


def _context_pack_people_by_email(people) -> dict[str, str]:
    """Known people's addresses -> spoken names, from the pack's structured
    people field. Used only to say whose calendar event something is; the
    addresses never reach the prompt."""
    mapping: dict[str, str] = {}
    for person in people if isinstance(people, list) else []:
        if not isinstance(person, dict):
            continue
        name = _safe_string(person.get("name"))[:60]
        if not name or "@" in name:
            continue
        for email in _safe_string_list(person.get("emails"), limit=10):
            email = email.strip().lower()
            if "@" in email:
                mapping.setdefault(email, name)
    return mapping


def _load_context_pack(uid: str, now_utc: datetime) -> tuple[dict | None, str]:
    """users/{uid}/context_pack/current, read-only. Returns (pack, omission_reason)."""
    doc = _get_db().collection("users").document(uid).collection("context_pack").document("current").get()
    if not doc.exists:
        return None, "not_built"
    payload = doc.to_dict() or {}
    markdown = _safe_string(payload.get("markdown"))
    if not markdown:
        return None, "empty"
    generated_at = _coerce_datetime(payload.get("generated_at"))
    if generated_at is not None:
        if generated_at.tzinfo is None:
            generated_at = generated_at.replace(tzinfo=timezone.utc)
        if now_utc - generated_at > timedelta(days=DAILY_FEED_CONTEXT_PACK_MAX_AGE_DAYS):
            return None, "stale"
    if len(markdown) > DAILY_FEED_CONTEXT_PACK_MAX_CHARS:
        markdown = markdown[:DAILY_FEED_CONTEXT_PACK_MAX_CHARS].rsplit("\n", 1)[0] + "\n…"
    sources = payload.get("sources") if isinstance(payload.get("sources"), list) else []
    return {
        "markdown": markdown,
        "people_by_email": _context_pack_people_by_email(payload.get("people")),
        "generated_at": generated_at.isoformat() if generated_at else "",
        "source_ids": [
            _safe_string(s.get("id")) for s in sources
            if isinstance(s, dict) and not _safe_string(s.get("omitted"))
        ],
    }, ""


def _build_daily_feed_prompt(
    user_data: dict,
    notes: list[dict],
    episode_type: str,
    local_now: datetime,
    weather_context: dict | None = None,
    guide_passages: list[dict] | None = None,
    overview_tasks: list[dict] | None = None,
    calendar_events: list[dict] | None = None,
    context_pack: dict | None = None,
    prior_episode: dict | None = None,
    capped_thread_keys: set[str] | None = None,
    listening_estimate: dict | None = None,
) -> str:
    preferred_name = (_safe_string(user_data.get("preferred_name")) or _safe_string(user_data.get("name")) or "teacher").strip()
    style = _normalize_reflection_style(user_data.get("reflection_style"))
    capped_thread_keys = capped_thread_keys or set()
    subjects = _safe_string(user_data.get("subjects"))
    grades = ", ".join(_safe_string_list(user_data.get("grade_levels"), limit=6))
    context_parts = []
    if subjects:
        context_parts.append(f"subjects: {subjects}")
    if grades:
        context_parts.append(f"grades: {grades}")
    school_name = _safe_string(user_data.get("school_name"))
    if school_name:
        context_parts.append(f"school: {school_name}")
    context_line = "; ".join(context_parts) or "teacher context not specified"
    offered_notes = notes[:DEFAULT_DAILY_FEED_RECENT_NOTE_LIMIT]
    note_entries = []
    for index, note in enumerate(offered_notes):
        entry = f"[{_daily_feed_note_ref(index)}]\n{_build_feed_note_brief(note)}"
        if _daily_feed_thread_key(note) in capped_thread_keys:
            entry += (
                f"\n(Background only: this thread already led the brief {DAILY_FEED_THREAD_LEAD_LIMIT} times "
                f"in the last {DAILY_FEED_THREAD_WINDOW_DAYS} days. Do not lead with it, title it, or anchor on it.)"
            )
        note_entries.append(entry)
    notes_block = "\n\n---\n\n".join(note_entries) or "No reflections available."
    day_anchor = _daily_feed_present_day_anchor(local_now)
    continuity_anchor = _daily_feed_continuity_anchor(
        [note for note in notes if _daily_feed_thread_key(note) not in capped_thread_keys]
    )
    recent_reflection_available = _daily_feed_has_recent_reflection(notes, local_now)
    if recent_reflection_available:
        reflection_heading = "Recent reflection context:"
        quiet_rules = ""
    elif notes:
        reflection_heading = (
            f"Reflection context (none captured in the last {DEFAULT_DAILY_FEED_STANDARD_LOOKBACK_DAYS} days; "
            "these are older):"
        )
        quiet_rules = (
            "- No reflection was captured recently. Do not pretend one was. Build practical_briefing from the "
            "open tasks, the calendar, and the day itself; draw on the older reflections only where a thread genuinely still applies, "
            "and say it is from a while back.\n"
        )
    else:
        reflection_heading = "Reflection context:"
        quiet_rules = (
            "- There are no reflections at all. Build practical_briefing from the open tasks, the calendar, and the day itself. "
            "Keep reflective_grounding to one or two honest sentences about the day ahead, and use the present-day "
            "anchor as the continuity_anchor.\n"
        )
    # The model is never told a clock time unless we give it one, and it
    # invents greetings otherwise. Greet for when the brief is heard.
    release_time = f"{local_now.strftime('%A')} at {_spoken_clock(local_now)} ({_part_of_day(local_now.hour)})"
    listening_minute = (listening_estimate or {}).get("minute_of_day") if (listening_estimate or {}).get("known") else None
    if listening_minute is not None:
        expected_listening = (
            f"around {_spoken_minute_of_day(listening_minute)} ({_part_of_day(listening_minute // 60)}), "
            f"learned from {listening_estimate.get('days_observed')} days of playback"
        )
    else:
        expected_listening = "unknown"
    if listening_minute is not None:
        greeting_rule = (
            "- Any greeting or time-of-day word (\"good morning\", \"this afternoon\", \"tonight\") is for when the "
            "listener will hear the brief: use the expected listening time above, never the release time."
        )
    else:
        # Until a listening window is learned, a time of day is a guess.
        greeting_rule = (
            f"- Open with a time-neutral greeting: begin the opening with \"Hi {_greeting_name(preferred_name)},\". The listening time "
            "is unknown, so never guess when the listener is hearing this: no \"good morning\", \"this morning\", "
            "\"tonight\" or similar. Times of calendar events (\"4 PM\", \"Saturday afternoon\") are fine."
        )
    timing_block = (
        "--- WHEN THIS IS HEARD ---\n"
        f"Release time: {release_time}\n"
        f"Expected listening time: {expected_listening}\n\n"
    )

    weather_block = ""
    weather_is_speakable = bool(weather_context) and (
        "should_surface" not in weather_context
        or _coerce_bool(weather_context.get("should_surface"), False)
    )
    if weather_is_speakable:
        weather_block = (
            "--- WEATHER CONTEXT ---\n"
            + (
                f"Chance of precipitation (daily maximum): {weather_context['precipitation_probability']}%\n"
                if weather_context.get("precipitation_probability") is not None else ""
            )
            + f"Orientation cue: {_safe_string(weather_context.get('orientation_cue'))}\n"
            "This is a forecast made at release time, not an observation.\n\n"
        )
    if weather_block:
        weather_rules = (
            "- Do not create a weather segment.\n"
            "- Weather is at most one short \"Outside context\" micro-cue near the opening.\n"
            "- Weather is a forecast made at release time. Say only what the orientation cue says, in the same plain, "
            "hedged words, never as present fact: never say it is raining, snowing or sunny now, and never describe "
            "what is falling outside or the sky. Never add rain, snow, storms, cold, heat or wind the cue does not name. "
            "A temperature is said only as the number the cue gives (\"a high of 14 today\").\n"
            "- Never give the day a weather label (\"a mixed weather day\", \"a snowy day\", \"a colder day ahead\").\n"
            "- Do not weave weather into practical_briefing, reflective_grounding, or meditative_close."
        )
    else:
        # No examples of weather words here: the model echoes them.
        weather_rules = (
            "- No weather was given. Say nothing at all about weather, temperature, the season's conditions or the "
            "sky, and never give the day a weather label."
        )
    guides_block = ""
    if guide_passages:
        passage_lines = []
        for p in guide_passages:
            name = _safe_string(p.get("spoken_name")) or p["author"]
            also = f"{p['author']}; " if name != p["author"] else ""
            passage_lines.append(f'[{p["source_id"]}] {name} ({also}{p["work"]}, {p["ref"]}):\n"{p["text"]}"')
        guides_block = (
            "--- WISDOM VOICES THE LISTENER HAS CHOSEN ---\n"
            "These passages were selected because they relate to the recent reflections. "
            "Each voice is shown first by the name to speak aloud.\n\n"
            + "\n\n".join(passage_lines)
            + "\n\n"
        )

    context_pack_block = ""
    context_pack_rules = ""
    if context_pack and _safe_string(context_pack.get("markdown")):
        context_pack_block = (
            "--- CONTEXT PACK: THE LISTENER'S OWN SECOND BRAIN (background, not news) ---\n"
            + _safe_string(context_pack["markdown"])
            + "\n\n"
        )
        prior_meta = (prior_episode or {}).get("generation_meta") or {}
        therapy_blocked = _safe_string(prior_meta.get("anchor_source")) == "context_pack_therapy"
        context_pack_rules = (
            "- The context pack is backdrop. Recent reflections lead when there are any; use the pack to know what is "
            "current in the listener's life and to choose what matters. Lead with the pack only when no recent reflection fits.\n"
            "- Therapy themes from the pack may be named plainly, in your own words. Never quote session notes or the "
            "therapist verbatim.\n"
            "- Use the people and household section to get names and relationships right. An event in one person's "
            "life never moves to another person or another family.\n"
            + (
                "- Therapy material anchored yesterday's brief. Today it may shape tone, but it must not be the title, "
                "the continuity anchor, or the lead thread.\n"
                if therapy_blocked else ""
            )
            + "- Set context_pack_used to true whenever the script draws on anything that appears in the context pack "
            "and not in the reflections above; otherwise false.\n"
        )

    prior_rules = ""
    if prior_episode:
        prior_title = _safe_string(prior_episode.get("title"))
        prior_anchor = _safe_string((prior_episode.get("script_meta") or {}).get("continuity_anchor"))
        lines = []
        if prior_title:
            lines.append(f'- The previous brief was titled "{prior_title}". Do not reuse its theme in the title.')
        if prior_anchor:
            lines.append(f'- The previous brief\'s continuity anchor was "{prior_anchor}". Do not use it again today.')
        prior_rules = "\n".join(lines) + ("\n" if lines else "")

    tasks_block = ""
    if overview_tasks:
        today = local_now.date()
        task_lines = []
        for index, task in enumerate(overview_tasks):
            task_lines.append(f"[{_overview_task_ref(index)}] {task['title']} ({_prompt_due(task, today)})")
        tasks_block = (
            "--- OPEN PERSONAL TASKS (ranked: overdue or due today, then this week, then recently updated) ---\n"
            + "\n".join(task_lines)
            + "\n\n"
        )

    calendar_block = ""
    if calendar_events:
        event_lines = []
        for index, event in enumerate(calendar_events):
            day_and_part = _event_day_and_part(event)
            when = f"{day_and_part}, {_spoken_event_time(event)}" if day_and_part else _spoken_event_time(event)
            line = f"[{_calendar_event_ref(index)}] {when} — {event['title']}"
            if event.get("location"):
                line += f" (at {event['location']})"
            if event.get("people") and _calendar_event_is_listeners(event):
                line += " — with " + ", ".join(event["people"])
            line += " — " + _calendar_event_owner_note(event)
            event_lines.append(line)
        calendar_block = (
            "--- TODAY'S CALENDAR (in start order; times are the listener's local time) ---\n"
            + "\n".join(event_lines)
            + "\n\n"
        )

    overview_requirement = (
        '"today_overview": "60 to 90 seconds, spoken orientation to the day from the open tasks",\n'
        if overview_tasks else ""
    )
    calendar_requirement = (
        '"calendar_today": "20 to 45 seconds, the shape of today\'s appointments: what comes first, where the day is tight, what needs a moment of preparation",\n'
        if calendar_events else
        '"calendar_today": "leave as an empty string; no calendar context was provided",\n'
    )
    segment_requirements = (
        '"opening": "15 to 25 seconds, name the day and orient the listener",\n'
        + overview_requirement +
        '"practical_briefing": "60 to 120 seconds, name what matters most and why",\n'
        + calendar_requirement +
        '"reflective_grounding": "60 to 120 seconds, connect today to a real pattern across time",\n'
        '"meditative_close": "20 to 45 seconds, brief closing line that can later seed a meditative-only feed"'
    )

    tasks_schema = ""
    tasks_rules = ""
    if overview_tasks:
        tasks_schema = (
            '\n  "tasks_used": ["ref (T1, T2, ...) of each task today_overview names"],'
            '\n  "task_drop_suggested": "ref of the one task today_overview says to drop or delegate",'
        )
        tasks_rules = (
            "- today_overview comes right after the opening and orients the day from the open tasks. "
            "Name 3 to 5 priorities (fewer only if fewer tasks exist), each with a short reason it matters today, "
            "and say plainly what is due or overdue.\n"
            "- Say due dates exactly as given in quotes for each task. Never use a bare weekday for a task due more than 6 days out.\n"
            "- today_overview must suggest exactly one task to drop or delegate today, and say why it can wait or who could take it.\n"
            "- Never read the task list out in order or recite every task. Choose, group, and speak like a chief of staff in the car.\n"
            "- Do not repeat today_overview content in practical_briefing; practical_briefing stays grounded in the reflections.\n"
            "- tasks_used lists the refs today_overview names; task_drop_suggested is the single ref it says to drop or delegate.\n"
        )
    calendar_rules = ""
    if calendar_events:
        calendar_rules = (
            "- calendar_today walks through today's appointments in order. Say each time exactly as given. "
            "Name what comes first, where two things sit close together, and anything that needs preparation. "
            "Do not invent appointments, and do not restate the calendar in any other segment.\n"
            "- If a task is clearly tied to an appointment, today_overview may say so in a few words.\n"
            "- The names after \"with\" are the people the listener meets today. Use them to know who is who; "
            "never move one person's matters onto another.\n"
            "- Infer what kind of event each one likely is from the venue type, the weekday and the time of day: "
            "a weekend or evening event at a cidery, brewery, bar, restaurant, cafe or park is most likely social or "
            "leisure time. Hold the inference lightly (\"time with friends\", not a guess at its purpose), and never "
            "connect a leisure event to work threads, students, tasks, reflections or wisdom voices. If an event "
            "lists names after \"with\", those names outrank any inference.\n"
            "- Each calendar event is spoken once, in calendar_today, which must not be empty. practical_briefing, the "
            "opening and every other segment must not name or restate a calendar event.\n"
            "- Each calendar line ends by saying whose event it is. Being visible on the listener's calendars does not make "
            "an event the listener's. Speak of an event marked \"the listener's own plan\" or \"the listener is attending\" "
            "as the listener's (\"you have...\"). An event marked as another person's is that person's activity: name them "
            "(\"Sam has a shift from 2 PM to 6 PM\"), and never say \"you\", \"your\" or \"you're scheduled\" about it. "
            "An event whose owner is unknown is on the family or shared calendar: say so by the calendar's name, without "
            "saying whose it is and without implying the listener is doing it.\n"
            "- In every segment, never pull another person's calendar event, or one whose owner is unknown, into the "
            "listener's work, schedule, tasks, reflections, therapeutic themes or wisdom voices. It may shape the "
            "listener's day only as what it is (for example, someone being out that afternoon), never as something "
            "the listener is carrying or showing up for.\n"
        )

    anchor_source_options = ", ".join(DAILY_FEED_ANCHOR_SOURCES)

    return f"""You are writing a private daily audio briefing for {preferred_name}.

This is for spoken audio. The tone should be warm, grounded, specific, and restrained.

Episode type: {episode_type}
Reflection style: {style}
Person context: name {preferred_name}; {context_line}
Present-day anchor available: {day_anchor}
Continuity anchor candidate: {continuity_anchor or "none"}

{timing_block}{weather_block}{tasks_block}{calendar_block}{guides_block}{context_pack_block}{reflection_heading}
{notes_block}

Return strict JSON only with this schema:
{{
  "title": "Natural date plus concise theme, e.g. June 22 — Protect the morning",
  "description": "One sentence describing what shaped today's briefing.",
  "time_anchor": "The present-day anchor actually used.",
  "continuity_anchor": "The cross-time continuity anchor actually used.",
  "lead_note": "ref (N1, N2, ...) of the reflection practical_briefing leads with; empty string if none",
  "anchor_source": "one of {anchor_source_options}: where the title and continuity anchor come from",
  "context_pack_used": "true or false: does any part of the script draw on the context pack?",
  "voices_used": ["source_id of each wisdom-voice passage the script actually draws on; [] if none"],{tasks_schema}
  "segments": {{
    {segment_requirements}
  }}
}}

Rules:
- Return JSON only.
- Write for the ear, not the page.
- Use the name "{preferred_name}" only if natural. Write it exactly so; pronunciation is handled when the audio is made.
- Keep each segment within its soft duration budget.
- Do not produce generic encouragement.
- The opening must contain a real present-day anchor.
{greeting_rule}
- The reflective grounding must contain a real continuity anchor drawn from reflection history when any exists.
- Set calendar_today to an empty string unless today's calendar is provided above.
{weather_rules}
- Keep meditative_close concise; it is the seed of a future optional meditative-only feed.
- If there is too little specific material, be sparse rather than repetitive.
- Never repeat a sentence or phrase from one segment in another.
- The reflections and captures describe the listener's own life and household. Speak about them in the second person ("you", "your daughter", "your family"). Never retell them as a third party's story or as something that happened to another family.
- Every reflection above is from the last {DAILY_FEED_NOTE_MAX_AGE_DAYS} days. A dated event in them that falls before today is over: never preview it as upcoming, and speak of it in the past tense if at all.
- If wisdom voices are provided, let one inform reflective_grounding by weaving its teaching into the listener's own situation. No standalone quotations: say the idea in your own words, with at most one short phrase in the source's own words. Attribute it inline by the name shown first (for example "as the Rambam teaches, ..."). Never write "X once said", "in the words of", or a quotation set apart from the sentence. Do not force a connection, and use at most two voices in the whole episode.
- voices_used must list exactly the passages the script draws on, by the source_id shown in brackets. Offered is not used: leave out any passage the script does not draw on.
- lead_note is the ref of the reflection practical_briefing leads with. Never lead with a reflection marked background only.
{prior_rules}{context_pack_rules}{quiet_rules}{tasks_rules}{calendar_rules}"""


def _greeting_name(name: str) -> str:
    """A bare name: spoken_name in particular can be a pronunciation hint
    stored with quotes or a full stop ('"Ay-tahn".')."""
    return _safe_string(name).strip().strip("\"'“”‘’.,;:!? ").strip()


def _daily_feed_tts_text(text: str, user_data: dict) -> str:
    """The script is written with the listener's name ("Eitan"); the audio
    says it the way spoken_name spells it ("Ay-tahn"). Only the TTS input
    changes; the stored script keeps the written name."""
    written = _greeting_name(_safe_string(user_data.get("preferred_name")) or _safe_string(user_data.get("name")))
    spoken = _greeting_name(user_data.get("spoken_name"))
    if not text or not written or not spoken or written == spoken:
        return text
    return re.sub(rf"(?<!\w){re.escape(written)}(?!\w)", spoken, text)


_TIMED_GREETING_RE = re.compile(r"^\s*good\s+(morning|afternoon|evening|day)\b(\s*,\s*[^.!?,]{1,40})?\s*[,.!]?\s*", re.I)
_NEUTRAL_GREETING_RE = re.compile(r"^\s*(hi|hello|hey)\b", re.I)
_LOWERCASE_AFTER_GREETING = {"today", "it's", "it", "as", "this", "the", "here", "there", "we", "a"}


def _ensure_neutral_greeting(opening: str, name: str) -> tuple[str, bool]:
    """With no learned listening time, the opening starts "Hi <name>," and
    never with a timed greeting. Returns the opening and whether it changed."""
    text = _safe_string(opening)
    if not text or _NEUTRAL_GREETING_RE.match(text):
        return text, False
    rest = _TIMED_GREETING_RE.sub("", text, count=1).lstrip()
    if not rest:
        return text, False
    name = _greeting_name(name)
    greeting = f"Hi {name}," if name else "Hi,"
    first_word = rest.split(" ", 1)[0].lower()
    if first_word in _LOWERCASE_AFTER_GREETING:
        return f"{greeting} {rest[0].lower()}{rest[1:]}", True
    return f"{greeting[:-1]}. {rest}", True


def _build_opening_weather_rewrite_prompt(
    user_data: dict,
    opening: str,
    weather_context: dict,
) -> str:
    preferred_name = (_safe_string(user_data.get("preferred_name")) or _safe_string(user_data.get("name")) or "teacher").strip()
    return f"""You are revising exactly one segment of a private daily audio briefing for {preferred_name}.

Revise only the opening segment below. Keep the date anchor and tone intact. Add at most one short weather micro-cue near the end of the opening.

Existing opening:
{opening}

Weather micro-cue label: {_safe_string(weather_context.get("micro_cue_label")) or "Outside context"}
Weather micro-cue text: {_safe_string(weather_context.get("micro_cue_text"))}

Return strict JSON only with this schema:
{{
  "opening": "Rewritten opening text only"
}}

Rules:
- Rewrite only opening.
- Preserve the existing date anchor.
- Prefer the label "Outside context".
- Keep the weather line short and spoken naturally.
- Do not turn this into a forecast readout.
- The cue is a forecast made before the listener wakes. Speak it in plain, hedged words like the cue itself ("snow is possible today"), never as present fact; never describe the sky or what is falling outside.
- Never give the day a weather label ("a mixed weather day", "a snowy day", "a colder day ahead").
- Name only the conditions in the micro-cue text. Never add rain, snow or storms it does not name.
- Do not change any greeting or time-of-day word already in the opening.
- Do not mention calendar, tasks, classrooms, or students unless they were already present.
- Use the name "{preferred_name}" only if natural. Write it exactly so; pronunciation is handled when the audio is made.
"""


def _rewrite_opening_with_weather_cue(
    user_data: dict,
    opening: str,
    weather_context: dict | None,
    api_key: str,
) -> tuple[str, bool]:
    original_text = _safe_string(opening)
    if not original_text or not weather_context or not _coerce_bool(weather_context.get("should_surface"), False):
        return original_text, False
    prompt = _build_opening_weather_rewrite_prompt(user_data, original_text, weather_context)
    result = _summarize(
        prompt,
        api_key,
        json_mode=True,
        timeout_seconds=60,
        max_output_tokens=180,
    )
    rewritten = _safe_string((result or {}).get("opening"))
    if not rewritten:
        return original_text, False
    return rewritten, rewritten != original_text


def _build_daily_feed_generation_meta(
    *,
    recent_notes_available: bool,
    generation_mode: str,
    weather_context: dict | None,
    weather_diagnostics: dict,
    weather_applied: bool,
    tasks_offered: int = 0,
    tasks_applied: bool = False,
    tasks_omission_reason: str = "",
    tasks_used: list[dict] | None = None,
    task_drop_suggested: dict | None = None,
    calendar_offered: int = 0,
    calendar_applied: bool = False,
    calendar_omission_reason: str = "",
    continuity: dict | None = None,
) -> dict:
    weather_context = weather_context or {}
    weather_diagnostics = weather_diagnostics or {}
    tasks_used = tasks_used or []
    continuity = continuity or {}
    return {
        **continuity,
        "tasks_overview": {
            "offered": tasks_offered,
            "applied": tasks_applied,
            "omission_reason": "" if tasks_applied else (tasks_omission_reason or ("not_spoken" if tasks_offered else "")),
        },
        "tasks_used": tasks_used,
        "task_drop_suggested": task_drop_suggested,
        "recent_notes_available": recent_notes_available,
        "generation_mode": generation_mode,
        "calendar_context_available": calendar_offered > 0,
        "calendar_today": {
            "offered": calendar_offered,
            "applied": calendar_applied,
            "omission_reason": "" if calendar_applied else (calendar_omission_reason or ("not_spoken" if calendar_offered else "")),
        },
        "weather": {
            "available": bool(weather_context) or _coerce_bool(weather_diagnostics.get("available"), False),
            "applied": weather_applied,
            "placement": "opening_micro_cue" if weather_applied else "",
            "label": _safe_string(weather_context.get("micro_cue_label")) if weather_applied else "",
            "source": _safe_string(weather_diagnostics.get("source")),
            "day_type": _safe_string(weather_context.get("day_type")),
            "forecast_condition": _safe_string(weather_context.get("forecast_condition")),
            "precipitation_probability": weather_context.get("precipitation_probability"),
            "commute_nudge": bool(weather_context.get("commute_nudge")) and weather_applied,
            "omission_reason": "" if weather_applied else _safe_string(weather_context.get("omission_reason")),
            "unavailable_reason": _safe_string(weather_diagnostics.get("unavailable_reason")),
        },
    }

def _daily_feed_voices_used(result: dict, guide_passages: list[dict], user_data: dict) -> list[dict]:
    """The voices an episode drew on: the model's claim, kept only where it
    names a passage that was actually offered, one entry per voice, in the
    user's selection order so the primary voice leads."""
    claimed = result.get("voices_used")
    claimed_ids = {_safe_string(item) for item in claimed} if isinstance(claimed, list) else set()
    selection = list(((user_data.get("reflect_config") or {}).get("selected_guides")) or [])
    used: dict[str, dict] = {}
    for passage in guide_passages or []:
        guide_id = _safe_string(passage.get("guide_id"))
        if passage.get("source_id") in claimed_ids and guide_id not in used:
            used[guide_id] = {
                "guide_id": guide_id,
                "author": _safe_string(passage.get("author")),
                "source_ids": [],
            }
        if guide_id in used and passage.get("source_id") in claimed_ids:
            used[guide_id]["source_ids"].append(passage["source_id"])
    rank = {gid: index for index, gid in enumerate(selection)}
    return sorted(used.values(), key=lambda v: rank.get(v["guide_id"], len(rank)))


def _build_deterministic_daily_feed_result(
    user_data: dict,
    notes: list[dict],
    local_now: datetime,
    episode_type: str = "fallback",
    weather_context: dict | None = None,
    guide_passages: list[dict] | None = None,
    overview_tasks: list[dict] | None = None,
    calendar_events: list[dict] | None = None,
) -> dict:
    latest_note = notes[0] if notes else {}
    preferred_name = (_safe_string(user_data.get("preferred_name")) or _safe_string(user_data.get("name")) or "listener").strip()
    latest_title = _safe_string(latest_note.get("title")) or ("recent reflection" if notes else "")
    latest_summary = _safe_string(latest_note.get("summary"))
    latest_insight = _safe_string(latest_note.get("insight"))
    time_anchor = _daily_feed_present_day_anchor(local_now)
    lead_task_title = _safe_string((overview_tasks or [{}])[0].get("title"))
    # Only the listener's own appointment can anchor their day.
    lead_event_title = _safe_string(next((e for e in calendar_events or [] if _calendar_event_is_listeners(e)), {}).get("title"))
    # With no reflections the day still needs an anchor: the lead task, the first appointment, else today itself.
    continuity_anchor = _daily_feed_continuity_anchor(notes) or latest_title or lead_task_title or lead_event_title or time_anchor
    theme = latest_title or lead_task_title or lead_event_title or "Today's priorities"
    weather_micro_cue = ""
    if weather_context and _coerce_bool(weather_context.get("should_surface"), False):
        weather_micro_cue = _safe_string(weather_context.get("micro_cue_text"))

    if notes:
        description = f"Grounded in {latest_title} and oriented to today."
    elif overview_tasks or calendar_events:
        description = "Oriented to today's open tasks and calendar; no recent reflections to draw on."
    else:
        description = "A short orientation to the day; no reflections or open tasks to draw on."

    opening_parts = [f"{time_anchor} {preferred_name}, here is your Memnon briefing for the day."]
    if weather_micro_cue:
        opening_parts.append(weather_micro_cue)
    opening = " ".join(part for part in opening_parts if part).strip()

    def _sentence(text: str, limit: int = 240) -> str:
        text = text.strip()
        if len(text) > limit:
            cut = text[:limit]
            boundary = max(cut.rfind(". "), cut.rfind("? "), cut.rfind("! "))
            text = cut[: boundary + 1] if boundary > 0 else cut.rsplit(" ", 1)[0]
        if text and not re.search(r"[.!?\"”]$", text):
            text += "."
        return text

    # Each source line is spoken once: the latest insight carries the
    # practical briefing, and the grounding draws on something else.
    used_lines: set[str] = set()
    stance_seed = latest_insight or latest_summary or (continuity_anchor if notes else "")
    if stance_seed:
        practical_briefing = f"From your latest reflection, {latest_title}: {_sentence(stance_seed)}"
        used_lines.add(stance_seed)
    elif lead_task_title:
        practical_briefing = (
            f"Nothing new has been captured lately, so today is shaped by what is on the list. "
            f"Keep {lead_task_title} in front of you and let the rest follow."
        )
    elif lead_event_title:
        practical_briefing = (
            f"Nothing new has been captured lately, so today is shaped by the calendar. "
            f"Arrive at {lead_event_title} with a clear head and let the rest follow."
        )
    else:
        practical_briefing = "Keep the pace simple today and protect one important thread."

    reflective_parts = []
    voices_used = []
    passage = (guide_passages or [None])[0]
    if passage and _safe_string(passage.get("text")):
        # No standalone quotation: name the teaching inline by its spoken
        # name and its theme, tied to the listener's own thread.
        voices_used.append(passage["source_id"])
        voice_name = _safe_string(passage.get("spoken_name")) or _safe_string(passage.get("author"))
        topics = [t.replace("_", " ") for t in _safe_string_list(passage.get("tags"), limit=2)]
        teaching = f"teaching on {' and '.join(topics)}" if topics else "teaching"
        if latest_title:
            reflective_parts.append(f"What you are carrying from {latest_title} sits close to {voice_name}'s {teaching}.")
        else:
            reflective_parts.append(f"Today, keep {voice_name}'s {teaching} close.")
    if latest_summary and latest_summary not in used_lines:
        reflective_parts.append(_sentence(latest_summary, 300))
        used_lines.add(latest_summary)
    elif len(notes) > 1:
        earlier = notes[1]
        earlier_line = _safe_string(earlier.get("insight") or earlier.get("summary"))
        earlier_title = _safe_string(earlier.get("title"))
        if earlier_line and earlier_line not in used_lines:
            prefix = f"Earlier, in {earlier_title}, you were working with this: " if earlier_title else "Earlier, you were working with this: "
            reflective_parts.append(prefix + _sentence(earlier_line))
    response_summary = _safe_string(latest_note.get("participant_response_summary") or latest_note.get("participant_response_excerpt"))
    if response_summary:
        reflective_parts.append(f"You also answered back to the reflection in this way: {_sentence(response_summary, 220)}")
    if not reflective_parts and not notes:
        reflective_parts.append(
            "There is no recent reflection to return to, and that is fine. "
            "Notice what today asks of you, and capture one thought when there is a moment."
        )
    reflective_grounding = " ".join(reflective_parts)

    today_overview, overview_refs, overview_drop_ref = _build_deterministic_today_overview(
        overview_tasks or [], local_now.date()
    )

    calendar_today = _build_deterministic_calendar_today(calendar_events or [])

    meditative_close = "Carry one clear intention into the day: stay close to what feels true, and let one next step be enough."

    return {
        "title": f"{_format_natural_date(local_now.date().isoformat())} — {theme[:64]}",
        "description": description[:500],
        "time_anchor": time_anchor,
        "continuity_anchor": continuity_anchor[:240],
        "_weather_applied": bool(weather_micro_cue),
        "voices_used": voices_used,
        "tasks_used": overview_refs,
        "task_drop_suggested": overview_drop_ref,
        "segments": {
            "opening": opening,
            "today_overview": today_overview,
            "practical_briefing": practical_briefing,
            "calendar_today": calendar_today,
            "reflective_grounding": reflective_grounding,
            "meditative_close": meditative_close,
        },
    }


def _normalize_for_match(text: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).split())


def _calendar_events_in_segment(segments: dict, calendar_events: list[dict], segment_id: str) -> list[str]:
    """Refs of calendar events whose title is spoken in one segment."""
    text = _normalize_for_match(_safe_string((segments or {}).get(segment_id)))
    if not text:
        return []
    refs = []
    for index, event in enumerate(calendar_events or []):
        title = _normalize_for_match(_safe_string(event.get("title")))
        if len(title) >= 4 and re.search(rf"(?<!\w){re.escape(title)}(?!\w)", text):
            refs.append(_calendar_event_ref(index))
    return refs


CALENDAR_GENERIC_TITLE_WORDS = {
    "the", "and", "for", "with", "from", "at", "on", "in", "of", "to", "a", "an", "my", "our",
    "meeting", "appointment", "appt", "event", "time", "call", "class", "session", "shift", "practice",
    "day", "today", "morning", "afternoon", "evening", "night", "lunch", "dinner", "breakfast", "reg",
}
_SECOND_PERSON_RE = re.compile(r"\b(you|your|yours|yourself|you're|you’re|you'll|you’ll|you've|you’ve|you'd|you’d)\b", re.IGNORECASE)
_FOLLOWUP_RE = re.compile(r"^(that|it|this|which)\b", re.IGNORECASE)
# A sentence ends at . ! ? before a capital or quote, so "reg. shift" stays whole.
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z\"“'‘(])")


def _calendar_title_tokens(title: str) -> tuple[set[str], set[str]]:
    """(acronyms, distinctive words) of an event title, lowercased."""
    acronyms = {w.lower() for w in re.findall(r"\b[A-Z][A-Z0-9]{2,}\b", title or "")}
    words = {
        w for w in _normalize_for_match(title).split()
        if len(w) >= 3 and w not in CALENDAR_GENERIC_TITLE_WORDS and w not in acronyms
    }
    return acronyms, words


def _sentence_mentions_event(sentence: str, event: dict) -> bool:
    """Loose match: an acronym from the title, or most of its distinctive
    words (by prefix, so "reg." matches "registration")."""
    spoken = _normalize_for_match(sentence).split()
    if not spoken:
        return False
    acronyms, words = _calendar_title_tokens(_safe_string(event.get("title")))
    if any(a in spoken for a in acronyms):
        return True
    if not words:
        return False
    hits = sum(1 for w in words if any(s.startswith(w[:5]) for s in spoken))
    return hits >= max(1, (len(words) + 1) // 2)


def _enforce_calendar_ownership(segments: dict, calendar_events: list[dict]) -> list[dict]:
    """Correct sentences that speak another person's event as the listener's.

    A sentence that names such an event in the second person without naming
    its owner is rewritten in calendar_today (the one place the event
    belongs) and removed from every other segment. The prompt rule alone did
    not hold. Returns what was changed, for generation_meta; edits segments
    in place."""
    others = [(index, e) for index, e in enumerate(calendar_events or []) if not _calendar_event_is_listeners(e)]
    if not others or not isinstance(segments, dict):
        return []
    corrections = []
    for segment_id in list(segments.keys()):
        text = _safe_string(segments.get(segment_id))
        if not text:
            continue
        sentences = _SENTENCE_SPLIT_RE.split(text.strip())
        kept = []
        changed = False
        rewritten_refs: set[str] = set()
        previous_offended = False
        for sentence in sentences:
            if previous_offended and _FOLLOWUP_RE.match(sentence) and _SECOND_PERSON_RE.search(sentence):
                # "That's the first thing on your calendar..." points back at
                # the corrected sentence and repeats its error.
                changed = True
                corrections.append({"segment": segment_id, "event": corrections[-1]["event"], "action": "removed_followup"})
                previous_offended = False
                continue
            previous_offended = False
            offending = None
            for index, event in others:
                if not _sentence_mentions_event(sentence, event):
                    continue
                owner = _safe_string(event.get("owner_name"))
                if owner and re.search(rf"\b{re.escape(owner)}\b", sentence, re.IGNORECASE):
                    continue
                if _SECOND_PERSON_RE.search(sentence):
                    offending = (index, event)
                    break
            if not offending:
                kept.append(sentence)
                continue
            previous_offended = True
            index, event = offending
            ref = _calendar_event_ref(index)
            changed = True
            if segment_id == "calendar_today" and ref not in rewritten_refs:
                kept.append(_calendar_event_third_party_sentence(event))
                rewritten_refs.add(ref)
                corrections.append({"segment": segment_id, "event": ref, "action": "rewritten"})
            else:
                corrections.append({"segment": segment_id, "event": ref, "action": "removed"})
        if changed:
            segments[segment_id] = " ".join(kept).strip()
    return corrections


def _calendar_events_restated(segments: dict, calendar_events: list[dict]) -> list[str]:
    """Refs of calendar events spoken both in calendar_today and in
    practical_briefing. Each event should be said once."""
    in_calendar = set(_calendar_events_in_segment(segments, calendar_events, "calendar_today"))
    return [ref for ref in _calendar_events_in_segment(segments, calendar_events, "practical_briefing") if ref in in_calendar]


def _assemble_daily_feed_script(segments: dict) -> tuple[str, list[str]]:
    ordered_ids = ["opening", "today_overview", "practical_briefing", "calendar_today", "reflective_grounding", "meditative_close"]
    parts = []
    used = []
    for segment_id in ordered_ids:
        text = _safe_string((segments or {}).get(segment_id))
        if not text:
            continue
        parts.append(text)
        used.append(segment_id)
    return "\n\n".join(parts).strip(), used


def _daily_feed_section_text(segments: dict, segment_ids: list[str]) -> str:
    parts = []
    for segment_id in segment_ids:
        text = _safe_string((segments or {}).get(segment_id))
        if text:
            parts.append(text)
    return "\n\n".join(parts).strip()


def _build_daily_feed_episode(uid: str, user_data: dict, now_utc: datetime | None = None, force: bool = False) -> dict:
    now_utc = now_utc if now_utc is not None else datetime.now(timezone.utc)
    local_now = _daily_feed_local_now(user_data, now_utc)
    episode_id = _daily_feed_date_key(user_data, now_utc)
    existing = _daily_feed_episode_ref(uid, episode_id).get()
    if existing.exists and not force:
        payload = existing.to_dict() or {}
        payload["id"] = existing.id
        return payload

    api_key = os.environ.get("OPENAI_API_KEY", "")
    if not ai_chat.any_provider_configured():
        raise RuntimeError("No AI provider key set (OPENAI_API_KEY or HUGGING_FACE_API_KEY)")

    # A quiet stretch is not a reason to skip the day: tasks and the present-day
    # anchor still give the brief something real to say, and older reflections
    # are offered as background rather than as "recent".
    notes = _load_recent_feed_notes(uid, limit=DAILY_FEED_NOTE_FETCH_LIMIT)
    today = local_now.date()
    # Stale notes are never offered; anything older reaches the brief only
    # through the context pack.
    notes, notes_dropped_stale = _daily_feed_fresh_notes(notes, today)

    # The briefs just before today, for no-repeat rules. Read-only, fail-silent.
    try:
        prior_episodes = _load_prior_daily_feed_episodes(uid, today)
    except Exception as exc:
        print(f"[{uid}] Prior daily feed episodes unavailable: {exc}")
        prior_episodes = []
    prior_episode = prior_episodes[0] if prior_episodes else None
    capped_threads = _daily_feed_capped_threads(prior_episodes)
    # A thread that already led twice this week goes to the back for the fallback too.
    notes = (
        [n for n in notes if _daily_feed_thread_key(n) not in capped_threads]
        + [n for n in notes if _daily_feed_thread_key(n) in capped_threads]
    )

    # The local vault digest. Read-only; any failure omits it silently.
    try:
        context_pack, context_pack_omission_reason = _load_context_pack(uid, now_utc)
    except Exception as exc:
        print(f"[{uid}] Context pack unavailable: {exc}")
        context_pack, context_pack_omission_reason = None, "read_error"

    weather_context = None
    weather_diagnostics = {
        "available": False,
        "source": "",
        "unavailable_reason": "",
    }
    try:
        weather_context, weather_cache_updates, weather_diagnostics = load_weather_context(user_data)
        if weather_cache_updates:
            _get_db().collection("users").document(uid).set(weather_cache_updates, merge=True)
            user_data = {**user_data, **weather_cache_updates}
    except Exception as exc:
        print(f"[{uid}] Weather enrichment unavailable: {exc}")
        weather_context = None
        weather_diagnostics = {
            "available": False,
            "source": "",
            "unavailable_reason": "unexpected_weather_exception",
        }

    recent_notes_available = _daily_feed_has_recent_reflection(notes, local_now)

    # When the brief is actually heard, learned from audio fetches. Fail-silent.
    try:
        listening_estimate = _estimate_listening_time(_load_feed_listens(uid, now_utc), local_now.tzinfo)
    except Exception as exc:
        print(f"[{uid}] Listening estimate unavailable: {type(exc).__name__}")
        listening_estimate = {"known": False, "days_observed": 0, "fetches_considered": 0, "prefetch_ignored": 0, "minute_of_day": None}

    episode_type = "standard"
    recent_voice_ids = _daily_feed_recent_voice_ids(user_data, today)
    try:
        guide_passages = daily_feed_passages(
            user_data,
            " ".join(_build_feed_note_brief(note) for note in notes),
            exclude_source_ids=recent_voice_ids,
        )
    except Exception as exc:
        print(f"[{uid}] Daily feed guide passages unavailable: {exc}")
        guide_passages = []

    # Personal tasks for the spoken overview. Read-only; any failure omits
    # the segment silently, the way weather does.
    try:
        overview_tasks, tasks_omission_reason = _load_overview_tasks(uid, user_data, local_now.date())
    except Exception as exc:
        print(f"[{uid}] Tasks overview unavailable: {exc}")
        overview_tasks, tasks_omission_reason = [], "unexpected_tasks_exception"

    # Today's appointments for the spoken calendar segment. Same contract as
    # tasks: read-only, and any failure omits the segment silently.
    try:
        calendar_events, calendar_omission_reason = _load_calendar_events(
            uid, user_data, local_now, people_by_email=(context_pack or {}).get("people_by_email"),
        )
    except Exception as exc:
        print(f"[{uid}] Calendar unavailable: {exc}")
        calendar_events, calendar_omission_reason = [], "unexpected_calendar_exception"

    # A workday, or a day with an appointment somewhere other than home, is a
    # commute day: bad weather may earn a traffic check in the cue.
    commute_day = _is_commute_day(user_data, local_now, calendar_events)
    weather_context = with_commute_nudge(weather_context, commute_day)
    display_name = (_safe_string(user_data.get("preferred_name")) or _safe_string(user_data.get("name"))).strip()

    def _save_episode_from_result(result: dict, selected_type: str, weather_applied: bool = False) -> dict:
        time_anchor = _safe_string(result.get("time_anchor"))
        continuity_anchor = _safe_string(result.get("continuity_anchor"))
        if not time_anchor:
            time_anchor = _daily_feed_present_day_anchor(local_now)
        if not continuity_anchor:
            continuity_anchor = _daily_feed_continuity_anchor(notes)
        if selected_type == "fallback" and (not time_anchor or not continuity_anchor):
            raise RuntimeError("Fallback episode missing required anchors")
        segments = result.get("segments") if isinstance(result.get("segments"), dict) else {}
        if not overview_tasks:
            segments.pop("today_overview", None)
        if not calendar_events:
            # Nothing was offered, so anything here is invented.
            segments.pop("calendar_today", None)
        calendar_ownership_corrections = _enforce_calendar_ownership(segments, calendar_events)
        greeting_enforced = False
        if not listening_estimate.get("known") and segments.get("opening"):
            segments["opening"], greeting_enforced = _ensure_neutral_greeting(segments["opening"], display_name)
        tasks_used, task_drop_suggested = _overview_tasks_used(result, overview_tasks)
        script_text, segments_used = _assemble_daily_feed_script(segments)
        if not script_text:
            raise RuntimeError("Daily feed script is empty")
        title = _safe_string(result.get("title")) or f"{_format_natural_date(episode_id)} — Daily Memnon briefing"
        prior_title = _safe_string((prior_episode or {}).get("title"))
        prior_anchor = _safe_string(((prior_episode or {}).get("script_meta") or {}).get("continuity_anchor"))
        prior_theme = _daily_feed_title_theme(prior_title)
        title_repeat_prevented = False
        if prior_theme and _daily_feed_title_theme(title) == prior_theme:
            # Never two days running under the same theme. Keep the episode's
            # own date wording and swap only the theme.
            date_part = title.split(" — ", 1)[0] if " — " in title else _format_natural_date(episode_id)
            for candidate in (
                continuity_anchor,
                _safe_string((overview_tasks or [{}])[0].get("title")),
                _safe_string(next((e for e in calendar_events or [] if _calendar_event_is_listeners(e)), {}).get("title")),
                "A day of its own",
            ):
                candidate = _clip_daily_feed_theme(candidate)
                if candidate and _normalize_daily_feed_theme(candidate) != prior_theme:
                    title = f"{date_part} — {candidate}"
                    title_repeat_prevented = True
                    break

        offered_notes = notes[:DEFAULT_DAILY_FEED_RECENT_NOTE_LIMIT]
        if selected_type == "fallback":
            lead_note = notes[0] if notes else None
        else:
            lead_ref = _safe_string(result.get("lead_note")).upper()
            lead_index = int(lead_ref[1:]) - 1 if re.fullmatch(r"N\d+", lead_ref) else -1
            lead_note = offered_notes[lead_index] if 0 <= lead_index < len(offered_notes) else None
        anchor_source = _safe_string(result.get("anchor_source"))
        if anchor_source not in DAILY_FEED_ANCHOR_SOURCES:
            anchor_source = ("recent_note" if lead_note else "") if selected_type == "fallback" else ""
        prior_anchor_source = _safe_string(((prior_episode or {}).get("generation_meta") or {}).get("anchor_source"))
        context_pack_claimed = result.get("context_pack_used") is True or _safe_string(result.get("context_pack_used")).lower() == "true"
        context_pack_terms: list[str] = []
        if context_pack and selected_type != "fallback":
            other_context = " ".join(
                [_build_feed_note_brief(note) for note in notes]
                + [f"{p.get('author', '')} {p.get('spoken_name', '')} {p.get('work', '')} {p.get('text', '')}" for p in guide_passages]
                + [_safe_string(t.get("title")) for t in overview_tasks]
                + [f"{_safe_string(e.get('title'))} {_safe_string(e.get('location'))}" for e in calendar_events]
                + [_safe_string(user_data.get("preferred_name")), _safe_string(user_data.get("spoken_name")),
                   _safe_string(user_data.get("name")), _safe_string(user_data.get("school_name"))]
            )
            context_pack_terms = _daily_feed_context_pack_terms_used(script_text, context_pack["markdown"], other_context)
        context_pack_applied = bool(context_pack) and selected_type != "fallback" and (context_pack_claimed or bool(context_pack_terms))
        if not context_pack:
            context_pack_reason = context_pack_omission_reason
        elif selected_type == "fallback":
            context_pack_reason = "fallback"
        else:
            context_pack_reason = "" if context_pack_applied else "not_used"
        continuity_meta = {
            "prior_date_key": _safe_string((prior_episode or {}).get("date_key")),
            "prior_title": prior_title[:120],
            "prior_continuity_anchor": prior_anchor[:240],
            "title_repeat_prevented": title_repeat_prevented,
            "anchor_repeated": bool(prior_anchor) and continuity_anchor.strip().lower() == prior_anchor.strip().lower(),
            "anchor_source": anchor_source,
            "therapy_anchor_repeated": anchor_source == "context_pack_therapy" and prior_anchor_source == "context_pack_therapy",
            "lead_thread_key": _daily_feed_thread_key(lead_note) if lead_note else "",
            "lead_thread_title": _safe_string((lead_note or {}).get("title"))[:120],
            "lead_thread_over_cap": bool(lead_note) and _daily_feed_thread_key(lead_note) in capped_threads,
            "threads_capped": sorted(capped_threads),
            "notes_dropped_stale": notes_dropped_stale,
            "calendar_people_offered": sum(len(e.get("people") or []) for e in calendar_events),
            "calendar_owners_offered": {
                kind: sum(1 for e in calendar_events if _safe_string(e.get("owner_kind") or CALENDAR_OWNER_LISTENER) == kind)
                for kind in (CALENDAR_OWNER_LISTENER, CALENDAR_OWNER_OTHER, CALENDAR_OWNER_UNKNOWN)
            },
            "calendar_ownership_corrections": calendar_ownership_corrections,
            "calendar_restated_in_briefing": _calendar_events_restated(segments, calendar_events),
            # Spoken in the briefing at all, including when calendar_today was left empty.
            "calendar_named_in_briefing": _calendar_events_in_segment(segments, calendar_events, "practical_briefing"),
            "listening": {
                "known": bool(listening_estimate.get("known")),
                "minute_of_day": listening_estimate.get("minute_of_day"),
                "days_observed": listening_estimate.get("days_observed", 0),
                "fetches_considered": listening_estimate.get("fetches_considered", 0),
                "prefetch_ignored": listening_estimate.get("prefetch_ignored", 0),
                "greeting_basis": "listening" if listening_estimate.get("known") else "neutral",
                "greeting_enforced": greeting_enforced,
            },
            "voices_excluded_recent": len(recent_voice_ids),
            "context_pack": {
                "offered": bool(context_pack),
                "applied": context_pack_applied,
                "claimed_by_model": context_pack_claimed,
                "terms_detected": context_pack_terms[:12],
                "omission_reason": context_pack_reason,
                "generated_at": _safe_string((context_pack or {}).get("generated_at")),
                "sources": list((context_pack or {}).get("source_ids") or []),
            },
        }
        description = _safe_string(result.get("description")) or "A grounded daily briefing from Memnon."
        voice = _normalize_narration_voice(user_data.get("narration_voice"))
        professional_text = _daily_feed_section_text(segments, ["opening", "today_overview", "practical_briefing", "calendar_today"])
        reflective_text = _daily_feed_section_text(segments, ["reflective_grounding", "meditative_close"])
        audio_mix_meta = {
            "professional_music_track": "",
            "reflective_music_track": "",
            "used_music_beds": False,
            "mix_fallback_reason": "",
        }
        try:
            audio_bytes, mixed_meta = synthesize_daily_brief_bytes(
                professional_text=_daily_feed_tts_text(professional_text, user_data),
                reflective_text=_daily_feed_tts_text(reflective_text, user_data),
                voice=voice,
            )
            audio_mix_meta.update(mixed_meta or {})
        except Exception as exc:
            print(f"[{uid}] Daily brief music mix unavailable, falling back to spoken audio only: {exc}")
            audio_mix_meta["mix_fallback_reason"] = str(exc)[:240]
            audio_bytes = synthesize_reflection_bytes(_daily_feed_tts_text(script_text, user_data), voice=voice)
        storage_path = _upload_daily_feed_audio(uid, episode_id, audio_bytes)
        duration_seconds = _estimate_audio_duration_seconds(script_text)
        # The model under-reports voices it drew on; a voice named in the
        # script counts as used, so rotation memory never misses it.
        claimed_voice_ids = [
            _safe_string(item) for item in (result.get("voices_used") if isinstance(result.get("voices_used"), list) else [])
        ]
        claimed_guides = {p.get("guide_id") for p in guide_passages if p.get("source_id") in claimed_voice_ids}
        voices_detected_by_name = []
        for passage in guide_passages:
            if passage.get("guide_id") in claimed_guides:
                continue
            names = {_safe_string(passage.get("spoken_name")), _safe_string(passage.get("author"))} - {""}
            if any(re.search(rf"(?<!\w){re.escape(name)}(?!\w)", script_text, re.I) for name in names):
                voices_detected_by_name.append(passage["source_id"])
                claimed_guides.add(passage.get("guide_id"))
        guide_voices_used = _daily_feed_voices_used(
            {**result, "voices_used": claimed_voice_ids + voices_detected_by_name}, guide_passages, user_data
        )
        continuity_meta["voices_detected_by_name"] = voices_detected_by_name
        episode_payload = {
            "date_key": episode_id,
            "published_at": firestore.SERVER_TIMESTAMP,
            "episode_type": selected_type,
            "title": title[:120],
            "description": description[:500],
            "audio_storage_path": storage_path,
            "audio_size_bytes": len(audio_bytes),
            "duration_seconds": duration_seconds,
            "segments_used": segments_used,
            "context_sources_used": (
                (["reflection_history"] if notes else [])
                + (["tasks"] if "today_overview" in segments_used else [])
                + (["calendar"] if "calendar_today" in segments_used else [])
                + (["context_pack"] if context_pack_applied else [])
                + (["guides"] if guide_voices_used else [])
                + (["weather"] if weather_applied else [])
            ),
            "guide_voices_used": guide_voices_used,
            "guide_passages_offered": [
                {key: p[key] for key in ("source_id", "author", "ref")}
                for p in guide_passages
            ],
            "script_text": script_text,
            "ai_backend": _safe_string(result.get("_ai_backend", "deterministic")),
            "model": _safe_string(result.get("_model")),
            "script_segments": {key: _safe_string(value) for key, value in (segments or {}).items() if _safe_string(value)},
            "audio_mix_meta": audio_mix_meta,
            "script_meta": {
                "has_time_anchor": bool(time_anchor),
                "has_continuity_anchor": bool(continuity_anchor),
                "time_anchor": time_anchor[:240],
                "continuity_anchor": continuity_anchor[:240],
            },
            "generation_meta": _build_daily_feed_generation_meta(
                recent_notes_available=recent_notes_available,
                generation_mode=selected_type,
                weather_context=weather_context,
                weather_diagnostics=weather_diagnostics,
                weather_applied=weather_applied,
                tasks_offered=len(overview_tasks),
                tasks_applied="today_overview" in segments_used,
                tasks_omission_reason=tasks_omission_reason,
                tasks_used=tasks_used,
                task_drop_suggested=task_drop_suggested,
                calendar_offered=len(calendar_events),
                calendar_applied="calendar_today" in segments_used,
                calendar_omission_reason=calendar_omission_reason,
                continuity=continuity_meta,
            ),
        }
        _daily_feed_episode_ref(uid, episode_id).set(episode_payload, merge=True)
        _get_db().collection("users").document(uid).set({
            DAILY_FEED_VOICE_HISTORY_FIELD: _daily_feed_updated_voice_history(
                user_data.get(DAILY_FEED_VOICE_HISTORY_FIELD), guide_voices_used, today
            ),
            "daily_feed_last_generated_for": episode_id,
            "daily_feed_last_generated_at": firestore.SERVER_TIMESTAMP,
            "daily_feed_last_published_episode_id": episode_id,
            "daily_feed_last_error": firestore.DELETE_FIELD,
            "daily_feed_last_error_at": firestore.DELETE_FIELD,
        }, merge=True)
        _log_usage_event(uid, "generated_daily_feed_episode", {
            "episode_type": selected_type,
            "date_key": episode_id,
            "segments_used": segments_used,
            "forced": force,
        })
        saved = _daily_feed_episode_ref(uid, episode_id).get().to_dict() or episode_payload
        saved["id"] = episode_id
        return saved

    def _generate_deterministic_fallback() -> dict:
        result = _build_deterministic_daily_feed_result(
            user_data,
            notes,
            local_now,
            episode_type="fallback",
            weather_context=weather_context,
            guide_passages=guide_passages,
            overview_tasks=overview_tasks,
            calendar_events=calendar_events,
        )
        return _save_episode_from_result(
            result,
            "fallback",
            weather_applied=_coerce_bool(result.get("_weather_applied"), False),
        )

    def _generate_for_type(selected_type: str) -> dict:
        if selected_type == "fallback":
            return _generate_deterministic_fallback()
        prompt = _build_daily_feed_prompt(
            user_data,
            notes,
            selected_type,
            local_now,
            weather_context=weather_context,
            guide_passages=guide_passages,
            overview_tasks=overview_tasks,
            calendar_events=calendar_events,
            context_pack=context_pack,
            prior_episode=prior_episode,
            capped_thread_keys=set(capped_threads),
            listening_estimate=listening_estimate,
        )
        script_ai_meta: dict = {}
        result = _summarize(
            prompt,
            api_key,
            json_mode=True,
            timeout_seconds=120,
            max_output_tokens=2600 if (overview_tasks or calendar_events) else 2000,
            meta=script_ai_meta,
        )
        result["_ai_backend"] = script_ai_meta.get("ai_backend", "")
        result["_model"] = script_ai_meta.get("model", "")
        segments = result.get("segments") if isinstance(result.get("segments"), dict) else {}
        original_opening = _safe_string(segments.get("opening"))
        weather_applied = False
        if weather_context and _coerce_bool(weather_context.get("should_surface"), False) and original_opening:
            try:
                rewritten_opening, weather_applied = _rewrite_opening_with_weather_cue(
                    user_data,
                    original_opening,
                    weather_context,
                    api_key,
                )
                segments["opening"] = rewritten_opening
                result["segments"] = segments
            except Exception as exc:
                print(f"[{uid}] Opening weather cue unavailable: {exc}")
                if not _safe_string(weather_context.get("omission_reason")):
                    weather_context["omission_reason"] = "rewrite_failed"
        result["_weather_applied"] = weather_applied
        return _save_episode_from_result(result, selected_type, weather_applied=weather_applied)

    try:
        return _generate_for_type(episode_type)
    except Exception as exc:
        print(f"[{uid}] Daily feed {episode_type} generation failed: {exc}")
        if episode_type != "fallback":
            fallback_result = _generate_for_type("fallback")
            _log_usage_event(uid, "generated_daily_feed_fallback_after_failure", {
                "date_key": episode_id,
                "original_episode_type": episode_type,
            })
            return fallback_result
        raise


def _render_daily_feed_rss(user_data: dict, token: str, episodes: list[dict]) -> str:
    preferred_name = _safe_string(user_data.get("preferred_name")) or "Memnon listener"
    show_title = xml_escape(f"Memnon Daily — {preferred_name}")
    show_description = xml_escape("A private daily grounded briefing generated by Memnon.")
    feed_link = xml_escape(_daily_feed_url_for_token(token))
    items = []
    for episode in episodes:
        episode_id = _safe_string(episode.get("id") or episode.get("date_key"))
        if not episode_id:
            continue
        title = xml_escape(_safe_string(episode.get("title")) or episode_id)
        description = xml_escape(_safe_string(episode.get("description")) or "Daily briefing")
        enclosure_url = xml_escape(_daily_feed_audio_url(token, episode_id))
        pub_dt = _coerce_datetime(episode.get("published_at")) or _coerce_datetime(episode.get("date_key")) or datetime.utcnow()
        pub_rfc2822 = pub_dt.strftime("%a, %d %b %Y %H:%M:%S GMT")
        length = _safe_int(episode.get("audio_size_bytes"), 0)
        guid = xml_escape(f"{token}:{episode_id}")
        items.append(
            f"<item><title>{title}</title><description>{description}</description>"
            f"<enclosure url=\"{enclosure_url}\" length=\"{length}\" type=\"audio/mpeg\" />"
            f"<guid isPermaLink=\"false\">{guid}</guid><pubDate>{pub_rfc2822}</pubDate></item>"
        )
    item_block = "".join(items)
    return _rss_document(show_title, show_description, feed_link, item_block)


def _render_library_feed_rss(user_data: dict, token: str, episodes: list[dict]) -> str:
    preferred_name = _safe_string(user_data.get("preferred_name")) or "Memnon listener"
    show_title = xml_escape(f"Memnon Library — {preferred_name}")
    show_description = xml_escape("Readings and recordings saved to your private Memnon library.")
    feed_link = xml_escape(_library_feed_url_for_token(token))
    items = []
    for episode in episodes:
        episode_id = _safe_string(episode.get("id"))
        if not episode_id:
            continue
        title = xml_escape(_safe_string(episode.get("title")) or episode_id)
        description = xml_escape(_safe_string(episode.get("description")) or "")
        enclosure_url = xml_escape(_library_feed_audio_url(token, episode_id))
        pub_dt = _coerce_datetime(episode.get("published_at")) or datetime.utcnow()
        pub_rfc2822 = pub_dt.strftime("%a, %d %b %Y %H:%M:%S GMT")
        length = _safe_int(episode.get("audio_size_bytes"), 0)
        guid = xml_escape(f"{token}:library:{episode_id}")
        items.append(
            f"<item><title>{title}</title><description>{description}</description>"
            f"<enclosure url=\"{enclosure_url}\" length=\"{length}\" type=\"audio/mpeg\" />"
            f"<guid isPermaLink=\"false\">{guid}</guid><pubDate>{pub_rfc2822}</pubDate></item>"
        )
    return _rss_document(show_title, show_description, feed_link, "".join(items))


def _rss_document(show_title: str, show_description: str, feed_link: str, item_block: str) -> str:
    return (
        "<?xml version=\"1.0\" encoding=\"UTF-8\"?>"
        "<rss version=\"2.0\"><channel>"
        f"<title>{show_title}</title>"
        f"<description>{show_description}</description>"
        f"<link>{feed_link}</link>"
        f"<lastBuildDate>{datetime.utcnow().strftime('%a, %d %b %Y %H:%M:%S GMT')}</lastBuildDate>"
        f"{item_block}"
        "</channel></rss>"
    )


def _is_teacher_profession(user_data: dict) -> bool:
    profession = (user_data.get("profession") or "").lower().strip()
    return (
        not profession
        or "teach" in profession
        or "educat" in profession
        or "instructor" in profession
        or "professor" in profession
    )


# ── pipeline ──────────────────────────────────────────────────────────────────

def _summarize(
    prompt: str,
    api_key: str,
    json_mode: bool = False,
    timeout_seconds: int = 60,
    max_output_tokens: int | None = None,
    meta: dict | None = None,
) -> dict:
    """One model call through ai_chat, parsed as JSON.

    api_key is the OpenAI key; Hugging Face takes over when OpenAI can't
    answer. When meta is given, it receives the ai_backend and model used.
    """
    messages = [{"role": "user", "content": prompt}]

    def _request() -> tuple[str, str]:
        result = ai_chat.chat(
            messages,
            json_mode=json_mode,
            max_tokens=max_output_tokens,
            temperature=0.2,
            purpose="summarize",
            timeout=timeout_seconds,
            keys={"openai": api_key},
        )
        if meta is not None:
            meta["ai_backend"] = result.provider
            meta["model"] = result.model
        return result.text, result.finish_reason

    raw, finish_reason = _request()
    try:
        return _parse_model_json(raw)
    except json.JSONDecodeError as exc:
        if not json_mode:
            raise
        # Log the shape of the failure, never the content: briefs carry the
        # user's own reflections.
        print(f"Model JSON unparseable (finish_reason={finish_reason or 'unknown'}, "
              f"chars={len(raw)}, error={exc.msg} at {exc.pos}); retrying once")
    raw, finish_reason = _request()
    return _parse_model_json(raw)


def _close_unbalanced_json(text: str) -> str:
    """Append the closers a JSON object is missing at its end, or return it unchanged.

    Only repairs a document that ends outside a string with brackets still
    open, the failure seen in production on 2026-11-17 and 11-18: the model
    closed "segments" and dropped the final "}". Anything else is left for
    json.loads to reject.
    """
    stack = []
    in_string = False
    escaped = False
    for char in text:
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char in "{[":
            stack.append("}" if char == "{" else "]")
        elif char in "}]":
            if not stack or stack[-1] != char:
                return text
            stack.pop()
    if in_string or not stack:
        return text
    return text.rstrip().rstrip(",") + "".join(reversed(stack))


def _parse_model_json(raw: str) -> dict:
    text = (raw or "").strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        repaired = _close_unbalanced_json(text)
        if repaired == text:
            raise
        return json.loads(repaired)


def _build_history_source_text(
    ai: dict,
    sources_used: list[dict],
    participant_response_summary: str = "",
) -> str:
    parts = [
        (ai.get("title") or "").strip(),
        (ai.get("summary") or "").strip(),
        (ai.get("insight") or "").strip(),
    ]
    action_items = [str(item).strip() for item in (ai.get("action_items") or []) if str(item).strip()]
    if action_items:
        parts.append("Action items: " + "; ".join(action_items[:3]))
    voices = [item.get("author", "").strip() for item in (sources_used or []) if item.get("author")]
    if voices:
        parts.append("Voices: " + ", ".join(voices[:5]))
    if participant_response_summary:
        parts.append("Teacher follow-up: " + participant_response_summary.strip())
    return "\n".join(part for part in parts if part)


def _summarize_participant_response(response_text: str, api_key: str) -> str:
    cleaned_response = re.sub(r"\s+", " ", (response_text or "")).strip()
    if not cleaned_response:
        return ""
    if not ai_chat.any_provider_configured({"openai": api_key}):
        return "Teacher added follow-up context on this reflection."

    try:
        result = _summarize(
            f"""You are creating privacy-preserving memory for a teacher reflection app.

Paraphrase the teacher's follow-up reply as a short summary for future context.
Return strict JSON only:
{{"summary":"one sentence, paraphrased, no quotes, no copied phrases longer than 3 words"}}

Rules:
- Do not quote the user verbatim.
- Avoid names or uniquely identifying details unless essential to meaning.
- Keep it under 180 characters.
- Preserve commitments, clarifications, or changed perspective when present.

Teacher reply:
---
{cleaned_response}
---
""",
            api_key,
        )
        summary = re.sub(r"\s+", " ", str(result.get("summary", ""))).strip()
        if summary:
            return summary[:180]
    except Exception:
        pass

    return "Teacher added follow-up context on this reflection."


def _note_has_embedding(note: dict) -> bool:
    embedding = note.get("embedding_v1") or []
    return isinstance(embedding, list) and bool(embedding)


def _summarize_note_embedding_coverage(uid: str, sample_limit: int = 5) -> dict:
    notes_ref = _get_db().collection("users").document(uid).collection("notes")
    try:
        docs = list(notes_ref.stream())
    except Exception as exc:
        return {
            "error": str(exc),
            "total_notes": 0,
            "embedded_notes": 0,
            "missing_embeddings": 0,
            "coverage_ratio": 0.0,
            "sample_missing": [],
        }

    total_notes = 0
    embedded_notes = 0
    missing_metadata_notes = 0
    sample_missing: list[dict] = []

    for doc in docs:
        if not doc.exists:
            continue
        total_notes += 1
        note = doc.to_dict() or {}
        has_embedding = _note_has_embedding(note)
        if has_embedding:
            embedded_notes += 1
        if has_embedding and not note.get("embedding_model"):
            missing_metadata_notes += 1
        if (not has_embedding or not note.get("embedding_model")) and len(sample_missing) < sample_limit:
            sample_missing.append({
                "id": doc.id,
                "title": note.get("title", "Untitled"),
                "date": note.get("date", ""),
                "has_embedding": has_embedding,
                "has_embedding_model": bool(note.get("embedding_model")),
            })

    missing_embeddings = max(total_notes - embedded_notes, 0)
    coverage_ratio = round((embedded_notes / total_notes), 4) if total_notes else 0.0
    return {
        "total_notes": total_notes,
        "embedded_notes": embedded_notes,
        "missing_embeddings": missing_embeddings,
        "missing_metadata_notes": missing_metadata_notes,
        "coverage_ratio": coverage_ratio,
        "sample_missing": sample_missing,
    }


def _sweep_user(uid: str, user_data: dict):
    """
    Ensure the user's Drive folders exist.

    With drive.file scope, we can only access files this app created.
    Live capture processing now happens through the active app endpoints,
    not by polling Drive.
    """
    creds = _drive_creds(uid)
    if not creds:
        return

    service = build("drive", "v3", credentials=creds, cache_discovery=False)

    inbox_id = user_data.get("inbox_folder_id")
    notes_id = user_data.get("notes_folder_id")
    updates = {}
    if not inbox_id:
        inbox_id = _find_or_create_folder(service, "memnon-inbox")
        updates["inbox_folder_id"] = inbox_id
    if not notes_id:
        notes_id = _find_or_create_folder(service, "memnon-notes")
        updates["notes_folder_id"] = notes_id
    if updates:
        _get_db().collection("users").document(uid).update(updates)
        print(f"[{uid}] Drive folders ensured: inbox={inbox_id} notes={notes_id}")


# ── Flask routes ───────────────────────────────────────────────────────────────

def _client_config() -> dict:
    """Return the parsed client secrets dict."""
    raw = os.environ.get("GOOGLE_CLIENT_SECRETS", "")
    if not raw:
        raise RuntimeError("GOOGLE_CLIENT_SECRETS env var not set")
    return json.loads(raw if raw.strip().startswith("{") else Path(raw).read_text())


@flask_app.route("/auth/start")
def auth_start():
    """Redirect user to Google — requests profile + Drive in one consent screen."""
    frontend_return_to = _safe_frontend_return_url(request.args.get("return_to"))
    try:
        cfg = _client_config()["web"]
        # Generate PKCE code verifier + challenge
        code_verifier  = secrets.token_urlsafe(64)
        code_challenge = base64.urlsafe_b64encode(
            hashlib.sha256(code_verifier.encode()).digest()
        ).rstrip(b"=").decode()

        # Generate state token for CSRF protection
        state = secrets.token_urlsafe(32)

        # Store both in Flask session for callback verification
        from flask import session
        session["frontend_return_to"] = frontend_return_to
        session["oauth_state"] = state
        session["code_verifier"] = code_verifier

        include_tasks = request.args.get("include_tasks") == "1"
        include_calendar = request.args.get("include_calendar") == "1"
        params = {
            "client_id":              cfg["client_id"],
            "redirect_uri":           REDIRECT_URI,
            "response_type":          "code",
            "scope":                  " ".join(_requested_google_scopes(include_tasks, include_calendar)),
            # Incremental auth: the new grant (and its refresh token) keeps
            # every scope the user granted before, so connecting Calendar
            # never drops Tasks.
            "include_granted_scopes": "true",
            "access_type":            "offline",
            "state":                  state,
            "code_challenge":         code_challenge,
            "code_challenge_method":  "S256",
        }
        if request.args.get("force_consent") == "1":
            params["prompt"] = "consent"
        params = urllib.parse.urlencode(params)
        return redirect(f"https://accounts.google.com/o/oauth2/auth?{params}")
    except Exception as exc:
        print(f"OAuth start error: {exc}")
        return redirect(_append_query_params(frontend_return_to, {"error": "oauth_start_failed"}))


@flask_app.route("/auth/callback")
def auth_callback():
    """Receive tokens, create/update Firebase user, mint custom token, redirect."""
    from flask import session
    frontend_return_to = _safe_frontend_return_url(session.get("frontend_return_to"))
    try:
        code  = request.args.get("code")
        state = request.args.get("state")

        if not code:
            return redirect(_append_query_params(frontend_return_to, {"error": "missing_code"}))

        # Verify state to prevent CSRF
        if not state or state != session.get("oauth_state"):
            return redirect(_append_query_params(frontend_return_to, {"error": "invalid_state"}))

        code_verifier = session.pop("code_verifier", None)
        session.pop("oauth_state", None)
        session.pop("frontend_return_to", None)

        # Exchange code for tokens with PKCE verifier
        cfg = _client_config()["web"]
        import requests as http_requests
        token_payload = {
            "code":          code,
            "client_id":     cfg["client_id"],
            "client_secret": cfg["client_secret"],
            "redirect_uri":  REDIRECT_URI,
            "grant_type":    "authorization_code",
        }
        if code_verifier:
            token_payload["code_verifier"] = code_verifier

        token_resp = http_requests.post(
            "https://oauth2.googleapis.com/token",
            data=token_payload,
        ).json()

        if "error" in token_resp:
            raise RuntimeError(token_resp.get("error_description") or token_resp["error"])

        creds = Credentials(
            token=token_resp.get("access_token"),
            refresh_token=token_resp.get("refresh_token"),
            token_uri="https://oauth2.googleapis.com/token",
            client_id=cfg["client_id"],
            client_secret=cfg["client_secret"],
            scopes=token_resp.get("scope", "").split(),
        )

        # Ensure Firebase Admin is initialized before any fb_auth calls
        _get_db()

        # Get user profile from Google
        people = build("oauth2", "v2", credentials=creds)
        info = people.userinfo().get().execute()
        email = info["email"]
        name = info.get("name", "")
        google_id = info["id"]

        # Create or fetch Firebase user
        try:
            fb_user = fb_auth.get_user_by_email(email)
        except fb_auth.UserNotFoundError:
            fb_user = fb_auth.create_user(
                email=email,
                display_name=name,
                uid=f"google_{google_id}",
            )

        uid = fb_user.uid

        existing_doc = _get_db().collection("users").document(uid).get()
        existing_user = existing_doc.to_dict() if existing_doc.exists else {}
        merged_token = _merge_google_token(
            existing_user.get("google_drive_token"),
            json.loads(creds.to_json()),
        )
        granted_scopes = _scopes_from_token_data(merged_token)
        tasks_connected = TASKS_READONLY_SCOPE in granted_scopes
        calendar_connected = CALENDAR_READONLY_SCOPE in granted_scopes

        # Persist Drive tokens + user info
        _get_db().collection("users").document(uid).set({
            "email": email,
            "name": name,
            "google_drive_token": merged_token,
            "drive_connected": True,
            "google_tasks_connected": tasks_connected,
            "google_calendar_connected": calendar_connected,
            "active": True,
        }, merge=True)

        # Mint a short-lived Firebase custom token for the frontend
        custom_token = fb_auth.create_custom_token(uid).decode("utf-8")

    except Exception as exc:
        print(f"OAuth callback error: {exc}")
        return redirect(_append_query_params(frontend_return_to, {"error": "oauth_failed"}))

    return redirect(_append_query_params(frontend_return_to, {"token": custom_token}))


@flask_app.route("/setup", methods=["POST"])
def save_setup():
    """Save lane + profession/tradition for the signed-in user."""
    uid = _verify_firebase_token(request)
    if not uid:
        return jsonify({"error": "unauthorized"}), 401
    data = request.get_json(silent=True) or {}
    user_ref = _get_db().collection("users").document(uid)
    existing_doc = user_ref.get()
    existing_user = existing_doc.to_dict() if existing_doc.exists else {}

    school_name = data.get("school_name", "")
    school_state = data.get("school_state", "")
    updates = {
        "lane":           data.get("lane", "professional"),
        "profession":     data.get("profession", "teacher"),
        "reflection_style": _normalize_reflection_style(data.get("reflection_style")),
        "preferred_name": data.get("preferred_name", ""),
        "spoken_name": data.get("spoken_name", ""),
        "preferred_pronouns": data.get("preferred_pronouns", ""),
        "narration_voice": _normalize_narration_voice(data.get("narration_voice")),
        "tradition":      data.get("tradition", "secular"),
        # Teaching-specific fields
        "grade_levels":    data.get("grade_levels", []),
        "subjects":        data.get("subjects", ""),
        "school_state":    school_state,
        "state_standards": data.get("state_standards", []),
        "school_name":     school_name,
        "school_district": data.get("school_district", ""),
        "school_city":     data.get("school_city", ""),
        "allow_anonymized_research": _coerce_bool(data.get("allow_anonymized_research"), False),
        # Reflect lane voices config
        "reflect_config":  data.get("reflect_config", {}),
        "dashboard_image": data.get("dashboard_image", {"kind": "preset", "preset": "lattice"}),
        "google_tasks_list_id": (data.get("google_tasks_list_id") or "").strip(),
        "google_tasks_list_name": (data.get("google_tasks_list_name") or "").strip(),
        "active": True,
    }
    # Used only to geocode the weather forecast; never sent to the model.
    # Older clients don't send it, so absence leaves it alone.
    if "home_address" in data:
        updates["home_address"] = _safe_string(data.get("home_address"))[:200]
    if (
        str(existing_user.get("school_name") or "").strip() != str(school_name).strip()
        or str(existing_user.get("school_state") or "").strip() != str(school_state).strip()
        or ("home_address" in updates and _safe_string(existing_user.get("home_address")) != updates["home_address"])
    ):
        updates.update(clear_weather_cache_fields())
    user_ref.set(updates, merge=True)
    return jsonify({"ok": True})


@flask_app.route("/voice-preview", methods=["POST"])
def voice_preview():
    """Generate a short preview clip for a selected narration voice."""
    uid = _verify_firebase_token(request)
    if not uid:
        return jsonify({"error": "unauthorized"}), 401

    data = request.get_json(silent=True) or {}
    voice = _normalize_narration_voice(data.get("voice"))
    text = (data.get("text") or VOICE_PREVIEW_TEXT).strip()
    if not text:
        text = VOICE_PREVIEW_TEXT

    try:
        audio_bytes = synthesize_reflection_bytes(text, voice=voice)
    except Exception as exc:
        print(f"[{uid}] Voice preview failed: {exc}")
        return jsonify({"error": "preview unavailable"}), 502

    return (
        audio_bytes,
        200,
        {
            "Content-Type": "audio/mpeg",
            "Cache-Control": "private, max-age=60",
        },
    )


@flask_app.route("/tasklists")
def list_tasklists():
    """Return available Google Tasks lists for the signed-in user."""
    uid = _verify_firebase_token(request)
    if not uid:
        return jsonify({"error": "unauthorized"}), 401

    doc = _get_db().collection("users").document(uid).get()
    if not doc.exists:
        return jsonify({"error": "user not found"}), 404
    user_data = doc.to_dict()
    if not _user_tasks_connected(user_data):
        return jsonify({"error": "Tasks not connected", "needs_consent": True}), 403

    service = _tasks_service_for_user(uid)
    if not service:
        return jsonify({"error": "Google account not connected"}), 403

    try:
        result = service.tasklists().list(maxResults=100).execute()
    except Exception as exc:
        print(f"[{uid}] Could not list task lists: {exc}")
        return jsonify({"error": "Could not load task lists"}), 502

    items = [
        {"id": item.get("id", ""), "title": item.get("title", "Untitled")}
        for item in result.get("items", []) if item.get("id")
    ]
    return jsonify({"items": items})


@flask_app.route("/tasks")
def list_tasks():
    """Return open tasks from the user's selected Google Tasks list."""
    uid = _verify_firebase_token(request)
    if not uid:
        return jsonify({"error": "unauthorized"}), 401

    doc = _get_db().collection("users").document(uid).get()
    if not doc.exists:
        return jsonify({"error": "user not found"}), 404
    user_data = doc.to_dict()
    if not _user_tasks_connected(user_data):
        return jsonify({"error": "Tasks not connected", "needs_consent": True}), 403

    tasklist_id = (user_data.get("google_tasks_list_id") or "").strip()
    if not tasklist_id:
        return jsonify({"items": [], "tasklist_configured": False, "tasks_web_url": GOOGLE_TASKS_WEB_URL})

    service = _tasks_service_for_user(uid)
    if not service:
        return jsonify({"error": "Google account not connected"}), 403

    max_results = request.args.get("limit", "5")
    try:
        limit_value = max(1, min(int(max_results), 20))
    except ValueError:
        limit_value = 5

    try:
        result = service.tasks().list(
            tasklist=tasklist_id,
            maxResults=limit_value,
            showCompleted=False,
            showHidden=False,
        ).execute()
    except Exception as exc:
        print(f"[{uid}] Could not list tasks: {exc}")
        return jsonify({"error": "Could not load tasks"}), 502

    items = []
    for item in result.get("items", []):
        if item.get("status") == "completed":
            continue
        items.append({
            "id": item.get("id", ""),
            "title": item.get("title", "").strip(),
            "due": item.get("due"),
            "notes": item.get("notes", "").strip(),
            "status": item.get("status", ""),
            "updated": item.get("updated"),
        })

    return jsonify({
        "items": items,
        "tasklist_configured": True,
        "tasklist_name": user_data.get("google_tasks_list_name", ""),
        "tasks_web_url": GOOGLE_TASKS_WEB_URL,
    })


@flask_app.route("/profile-images")
def list_profile_images():
    """Return recent Drive images accessible to the app for this user."""
    uid = _verify_firebase_token(request)
    if not uid:
        return jsonify({"error": "unauthorized"}), 401

    service = _drive_service_for_user(uid)
    if not service:
        return jsonify({"error": "Drive not connected"}), 403

    try:
        result = service.files().list(
            q="mimeType contains 'image/' and trashed=false",
            pageSize=24,
            orderBy="modifiedTime desc",
            fields="files(id,name,mimeType,modifiedTime,parents)",
        ).execute()
    except Exception as exc:
        print(f"[{uid}] Could not list profile images: {exc}")
        return jsonify({"error": "Could not load Drive images"}), 502

    return jsonify({
        "files": result.get("files", []),
    })


@flask_app.route("/profile-image/upload", methods=["POST"])
def upload_profile_image():
    """Upload a custom dashboard image to Drive and return its file metadata."""
    uid = _verify_firebase_token(request)
    if not uid:
        return jsonify({"error": "unauthorized"}), 401

    if "image" not in request.files:
        return jsonify({"error": "missing image"}), 400

    f = request.files["image"]
    image_bytes = f.read()
    mime_type = (f.mimetype or "").strip().lower()
    filename = f.filename or f"dashboard-image-{datetime.now().strftime('%Y%m%d-%H%M%S')}.png"

    if not mime_type.startswith(IMAGE_MIME_PREFIX):
        return jsonify({"error": "unsupported image type"}), 400
    if not image_bytes:
        return jsonify({"error": "empty image"}), 400
    if len(image_bytes) > MAX_IMAGE_BYTES:
        return jsonify({"error": "image too large"}), 400

    service = _drive_service_for_user(uid)
    if not service:
        return jsonify({"error": "Drive not connected"}), 403

    folder_id = _find_or_create_media_folder(service)
    media = MediaInMemoryUpload(image_bytes, mimetype=mime_type, resumable=False)
    meta = {
        "name": filename,
        "parents": [folder_id],
    }
    try:
        created = service.files().create(
            body=meta,
            media_body=media,
            fields="id,name,mimeType,modifiedTime",
        ).execute()
    except Exception as exc:
        print(f"[{uid}] Could not upload profile image: {exc}")
        return jsonify({"error": "image upload failed"}), 502

    return jsonify({"file": created})


@flask_app.route("/profile-image/<file_id>")
def get_profile_image(file_id: str):
    """Stream a Drive-backed dashboard image for the signed-in user."""
    uid = _verify_firebase_token(request)
    if not uid:
        return jsonify({"error": "unauthorized"}), 401

    service = _drive_service_for_user(uid)
    if not service:
        return jsonify({"error": "Drive not connected"}), 403

    try:
        meta = service.files().get(fileId=file_id, fields="id,name,mimeType").execute()
        mime_type = meta.get("mimeType", "")
        if not mime_type.startswith(IMAGE_MIME_PREFIX):
            return jsonify({"error": "not an image"}), 400

        buf = io.BytesIO()
        dl = MediaIoBaseDownload(buf, service.files().get_media(fileId=file_id), chunksize=4 * 1024 * 1024)
        done = False
        while not done:
            _, done = dl.next_chunk()
    except Exception as exc:
        print(f"[{uid}] Could not fetch profile image {file_id}: {exc}")
        return jsonify({"error": "image unavailable"}), 404

    return (
        buf.getvalue(),
        200,
        {
            "Content-Type": mime_type,
            "Cache-Control": "private, max-age=300",
        },
    )


@flask_app.route("/recordings")
def list_recordings():
    """Return recent recordings saved by the app for this user."""
    uid = _verify_firebase_token(request)
    if not uid:
        return jsonify({"error": "unauthorized"}), 401

    service = _drive_service_for_user(uid)
    if not service:
        return jsonify({"error": "Drive not connected"}), 403

    doc = _get_db().collection("users").document(uid).get()
    if not doc.exists:
        return jsonify({"files": []})
    user_data = doc.to_dict()

    recordings_id = user_data.get("recordings_folder_id")
    if not recordings_id:
        return jsonify({"files": []})

    try:
        result = service.files().list(
            q=f"'{recordings_id}' in parents and trashed=false",
            pageSize=8,
            orderBy="createdTime desc",
            fields="files(id,name,mimeType,createdTime,modifiedTime,size)",
        ).execute()
    except Exception as exc:
        print(f"[{uid}] Could not list recordings: {exc}")
        return jsonify({"error": "Could not load recordings"}), 502

    files = [f for f in result.get("files", []) if _is_audio(f)]
    return jsonify({"files": files})


@flask_app.route("/recording/<file_id>")
def get_recording(file_id: str):
    """Stream a Drive-backed recording for the signed-in user."""
    uid = _verify_firebase_token(request)
    if not uid:
        return jsonify({"error": "unauthorized"}), 401

    service = _drive_service_for_user(uid)
    if not service:
        return jsonify({"error": "Drive not connected"}), 403

    try:
        meta = service.files().get(
            fileId=file_id,
            fields="id,name,mimeType,size,parents",
        ).execute()
        if not _is_audio(meta):
            return jsonify({"error": "not a recording"}), 400

        buf = io.BytesIO()
        dl = MediaIoBaseDownload(
            buf,
            service.files().get_media(fileId=file_id),
            chunksize=4 * 1024 * 1024,
        )
        done = False
        while not done:
            _, done = dl.next_chunk()
    except Exception as exc:
        print(f"[{uid}] Could not fetch recording {file_id}: {exc}")
        return jsonify({"error": "recording unavailable"}), 404

    return (
        buf.getvalue(),
        200,
        {
            "Content-Type": meta.get("mimeType", "audio/webm"),
            "Cache-Control": "private, max-age=300",
        },
    )


@flask_app.route("/reflections")
def list_reflections():
    """Return recent grounded reflection audio files saved by the app for this user."""
    uid = _verify_firebase_token(request)
    if not uid:
        return jsonify({"error": "unauthorized"}), 401

    service = _drive_service_for_user(uid)
    if not service:
        return jsonify({"error": "Drive not connected"}), 403

    doc = _get_db().collection("users").document(uid).get()
    if not doc.exists:
        return jsonify({"files": []})
    user_data = doc.to_dict()

    reflections_id = user_data.get("reflections_folder_id")
    if not reflections_id:
        return jsonify({"files": []})

    try:
        result = service.files().list(
            q=f"'{reflections_id}' in parents and trashed=false",
            pageSize=8,
            orderBy="createdTime desc",
            fields="files(id,name,mimeType,createdTime,modifiedTime,size)",
        ).execute()
    except Exception as exc:
        print(f"[{uid}] Could not list reflections: {exc}")
        return jsonify({"error": "Could not load reflections"}), 502

    files = [f for f in result.get("files", []) if _is_audio(f)]
    return jsonify({"files": files})


@flask_app.route("/reflection/<file_id>")
def get_reflection(file_id: str):
    """Stream a Drive-backed grounded reflection audio file for the signed-in user."""
    uid = _verify_firebase_token(request)
    if not uid:
        return jsonify({"error": "unauthorized"}), 401

    service = _drive_service_for_user(uid)
    if not service:
        return jsonify({"error": "Drive not connected"}), 403

    try:
        meta = service.files().get(
            fileId=file_id,
            fields="id,name,mimeType,size,parents",
        ).execute()
        if not _is_audio(meta):
            return jsonify({"error": "not a reflection"}), 400

        buf = io.BytesIO()
        dl = MediaIoBaseDownload(
            buf,
            service.files().get_media(fileId=file_id),
            chunksize=4 * 1024 * 1024,
        )
        done = False
        while not done:
            _, done = dl.next_chunk()
    except Exception as exc:
        print(f"[{uid}] Could not fetch reflection {file_id}: {exc}")
        return jsonify({"error": "reflection unavailable"}), 404

    return (
        buf.getvalue(),
        200,
        {
            "Content-Type": meta.get("mimeType", "audio/mpeg"),
            "Cache-Control": "private, max-age=300",
        },
    )


@flask_app.route("/upload", methods=["POST"])
def upload_audio():
    """Compatibility adapter into the workflows capture pipeline for audio uploads."""
    uid = _verify_firebase_token(request)
    if not uid:
        return jsonify({"error": "unauthorized"}), 401

    if "file" in request.files:
        f = request.files["file"]
        audio_bytes = f.read()
        filename = f.filename or f"upload-{datetime.now().strftime('%Y%m%d-%H%M%S')}.webm"
        upload_mime_type = f.mimetype or "audio/webm"
    else:
        audio_bytes = request.get_data()
        filename = request.headers.get("X-Filename",
                   f"upload-{datetime.now().strftime('%Y%m%d-%H%M%S')}.webm")
        upload_mime_type = request.headers.get("Content-Type", "audio/webm")

    if not audio_bytes:
        return jsonify({"error": "audio file is empty"}), 400

    api_key = load_openai_api_key()
    if not ai_chat.any_provider_configured({"openai": api_key}):
        return jsonify({"error": "server misconfigured"}), 500

    include_teaching_context = _coerce_bool(request.form.get("include_teaching_context"), True)

    try:
        transcript = transcribe_audio_bytes(audio_bytes, filename, api_key).strip()
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            return jsonify({"error": "transcription service authentication failed"}), 502
        return jsonify({"error": f"transcription failed ({exc.code})"}), 502
    except Exception as exc:
        print(f"[{uid}] Transcription error on upload: {exc}")
        return jsonify({"error": "transcription failed"}), 502

    if len(transcript.split()) < 3:
        return jsonify({"error": "transcript too short"}), 400

    capture_id = f"cap-{secrets.token_hex(6)}"
    source_metadata = _maybe_archive_workflow_voice_audio(
        uid,
        capture_id,
        audio_bytes,
        filename,
        upload_mime_type,
    )
    record = _workflow_service().create_text_capture(
        uid=uid,
        capture_id=capture_id,
        source_text=transcript,
        context_hint="",
        input_type="voice",
        include_teaching_context=include_teaching_context,
        source_metadata=source_metadata,
    )

    _log_usage_event(uid, "captured_reflection_audio", {
        "include_teaching_context": include_teaching_context,
        "input_type": "voice",
        "source": "record",
        "upload_mime_type": upload_mime_type,
    })
    return _workflow_capture_compat_response(record)


@flask_app.route("/reflection-response", methods=["POST"])
def save_reflection_response():
    """Attach a user's reply to an existing reflection note for future context."""
    uid = _verify_firebase_token(request)
    if not uid:
        return jsonify({"error": "unauthorized"}), 401

    data = request.get_json(silent=True) or {}
    note_id = (data.get("note_id") or "").strip()
    response_text = re.sub(r"\s+", " ", (data.get("text") or "")).strip()

    if not note_id:
        return jsonify({"error": "missing note_id"}), 400
    if len(response_text) < 6:
        return jsonify({"error": "response too short"}), 400
    if len(response_text) > 2000:
        return jsonify({"error": "response too long"}), 400

    note_ref = _get_db().collection("users").document(uid).collection("notes").document(note_id)
    snap = note_ref.get()
    if not snap.exists:
        return jsonify({"error": "note not found"}), 404

    note_data = snap.to_dict() or {}
    api_key = os.environ.get("OPENAI_API_KEY", "")
    response_summary = _summarize_participant_response(response_text, api_key)

    existing_summaries = note_data.get("participant_response_summaries") or []
    trimmed_summaries = existing_summaries[-5:] if isinstance(existing_summaries, list) else []
    trimmed_summaries.append({
        "summary": response_summary,
        "created_at": firestore.SERVER_TIMESTAMP,
    })

    updated_history_source_text = _build_history_source_text(
        {
            "title": note_data.get("title", ""),
            "summary": note_data.get("summary", ""),
            "insight": note_data.get("insight", ""),
            "action_items": note_data.get("action_items", []),
        },
        note_data.get("influenced_by") or [],
        participant_response_summary=response_summary,
    )
    embedding_result = embed_text_details(updated_history_source_text, HUGGING_FACE_API_KEY) if HUGGING_FACE_API_KEY else {"vector": []}
    embedding_v1 = embedding_result.get("vector") or []

    update_payload = {
        "participant_response_summaries": trimmed_summaries,
        "participant_response_count": int(note_data.get("participant_response_count") or 0) + 1,
        "participant_response_summary": response_summary,
        "participant_response_updated_at": firestore.SERVER_TIMESTAMP,
        "history_source_text": updated_history_source_text,
    }
    if embedding_v1:
        update_payload["embedding_v1"] = embedding_v1
        update_payload["embedding_model"] = embedding_result.get("model") or EMBEDDING_MODEL
        update_payload["embedding_provider"] = embedding_result.get("provider") or EMBEDDING_PROVIDER
        update_payload["embedding_dim"] = int(embedding_result.get("dimensions") or len(embedding_v1))
        update_payload["embedding_version"] = "v1"
        update_payload["embedding_created_at"] = firestore.SERVER_TIMESTAMP

    note_ref.update(update_payload)
    _log_usage_event(uid, "saved_reflection_reply", {
        "note_id": note_id,
        "response_length": len(response_text),
    })
    return jsonify({
        "ok": True,
        "participant_response_count": update_payload["participant_response_count"],
        "participant_response_summary": update_payload["participant_response_summary"],
    })


@flask_app.route("/text-reflection", methods=["POST"])
def create_text_reflection():
    """Compatibility adapter into the workflows capture pipeline for text capture."""
    uid = _verify_firebase_token(request)
    if not uid:
        return jsonify({"error": "unauthorized"}), 401

    data = request.get_json(silent=True) or {}
    raw_text = (data.get("text") or "").strip()
    include_teaching_context = _coerce_bool(data.get("include_teaching_context"), True)
    transcript = re.sub(r"\n{3,}", "\n\n", raw_text)
    if len(transcript.split()) < 3:
        return jsonify({"error": "text too short"}), 400

    record = _workflow_service().create_text_capture(
        uid=uid,
        source_text=transcript,
        context_hint="",
        input_type="text",
        include_teaching_context=include_teaching_context,
    )

    _log_usage_event(uid, "captured_reflection_text", {
        "include_teaching_context": include_teaching_context,
        "input_type": "text",
        "word_count": len(transcript.split()),
    })
    return _workflow_capture_compat_response(record)


@flask_app.route("/usage-event", methods=["POST"])
def create_usage_event():
    """Store a lightweight product usage event for the signed-in user."""
    uid = _verify_firebase_token(request)
    if not uid:
        return jsonify({"error": "unauthorized"}), 401

    data = request.get_json(silent=True) or {}
    event_name = (data.get("event_name") or "").strip()
    if not event_name:
        return jsonify({"error": "missing event_name"}), 400

    metadata = data.get("metadata")
    if metadata is not None and not isinstance(metadata, dict):
        return jsonify({"error": "metadata must be an object"}), 400

    _log_usage_event(uid, event_name, metadata or {})
    return jsonify({"ok": True})


@flask_app.route("/research-summary")
def get_research_summary():
    """Return a compact research summary for the signed-in user."""
    uid = _verify_firebase_token(request)
    if not uid:
        return jsonify({"error": "unauthorized"}), 401
    if not _user_is_founder(uid):
        return jsonify({"error": "forbidden"}), 403
    try:
        return jsonify(_summarize_research(uid))
    except Exception:
        traceback.print_exc()
        requester_doc = _get_db().collection("users").document(uid).get()
        requester_data = requester_doc.to_dict() if requester_doc.exists else {}
        return jsonify({
            **_empty_research_summary(requester_data),
            "error": "Research summary is temporarily unavailable.",
        }), 500


@flask_app.route("/research-notes")
def list_research_notes():
    """Return saved teacher interview and research notes for the signed-in user."""
    uid = _verify_firebase_token(request)
    if not uid:
        return jsonify({"error": "unauthorized"}), 401
    if not _user_is_founder(uid):
        return jsonify({"error": "forbidden"}), 403

    items = []
    for user_snap in _get_db().collection("users").stream():
        user_data = user_snap.to_dict() or {}
        docs = _get_db().collection("users").document(user_snap.id).collection("research_notes").stream()
        for snap in docs:
            payload = snap.to_dict() or {}
            coded_research = {
                "problem_themes": _safe_string_list(payload.get("problem_themes")),
                "objection_themes": _safe_string_list(payload.get("objection_themes")),
                "workflow_stages": _safe_string_list(payload.get("workflow_stages")),
                "desired_outcomes": _safe_string_list(payload.get("desired_outcomes")),
                "segment": _safe_string(payload.get("segment")),
                "fit_score": max(0, _safe_int(payload.get("fit_score"), 0)),
            }
            if not any([
                coded_research["problem_themes"],
                coded_research["objection_themes"],
                coded_research["workflow_stages"],
                coded_research["desired_outcomes"],
                coded_research["segment"],
                coded_research["fit_score"],
            ]):
                coded_research = _code_research_note({
                    "top_problem": payload.get("top_problem") or "",
                    "current_workaround": payload.get("current_workaround") or "",
                    "strongest_reaction": payload.get("strongest_reaction") or "",
                    "confusions": payload.get("confusions") or "",
                    "quote": payload.get("quote") or "",
                    "next_step": payload.get("next_step") or "",
                    "role": payload.get("role") or "",
                    "school_context": payload.get("school_context") or "",
                    "would_use_weekly": payload.get("would_use_weekly") or "",
                    "tags": _safe_string_list(payload.get("tags")),
                })
            items.append({
                "id": snap.id,
                "user_id": user_snap.id,
                "owner_label": (user_data.get("preferred_name") or user_data.get("name") or user_data.get("email") or "Unknown").strip(),
                "teacher_name": _safe_string(payload.get("teacher_name")),
                "role": _safe_string(payload.get("role")),
                "school_context": _safe_string(payload.get("school_context")),
                "top_problem": _safe_string(payload.get("top_problem")),
                "current_workaround": _safe_string(payload.get("current_workaround")),
                "strongest_reaction": _safe_string(payload.get("strongest_reaction")),
                "confusions": _safe_string(payload.get("confusions")),
                "would_use_weekly": _safe_string(payload.get("would_use_weekly")),
                "quote": _safe_string(payload.get("quote")),
                "next_step": _safe_string(payload.get("next_step")),
                "apps_discussed": _safe_string_list(payload.get("apps_discussed")),
                "tags": _safe_string_list(payload.get("tags")),
                "problem_themes": coded_research["problem_themes"],
                "objection_themes": coded_research["objection_themes"],
                "workflow_stages": coded_research["workflow_stages"],
                "desired_outcomes": coded_research["desired_outcomes"],
                "segment": coded_research["segment"],
                "fit_score": _safe_int(coded_research["fit_score"], 0),
                "created_at": _serialize_firestore_value(payload.get("created_at")),
                "_sort_at": _coerce_datetime(payload.get("created_at")) or datetime.min,
            })

    items.sort(key=lambda item: item.get("_sort_at") or datetime.min, reverse=True)
    for item in items:
        item.pop("_sort_at", None)
    return jsonify({"items": items})


@flask_app.route("/research-notes", methods=["POST"])
def create_research_note():
    """Save a structured teacher conversation note for product research."""
    uid = _verify_firebase_token(request)
    if not uid:
        return jsonify({"error": "unauthorized"}), 401
    if not _user_is_founder(uid):
        return jsonify({"error": "forbidden"}), 403

    data = request.get_json(silent=True) or {}

    def clean_text(key: str, limit_value: int = 800) -> str:
        return re.sub(r"\s+", " ", str(data.get(key) or "")).strip()[:limit_value]

    def clean_list(key: str, limit_items: int = 8) -> list[str]:
        raw = data.get(key) or []
        if isinstance(raw, str):
            raw = [part.strip() for part in raw.split(",")]
        if not isinstance(raw, list):
            return []
        cleaned = []
        for item in raw[:limit_items]:
            text = re.sub(r"\s+", " ", str(item or "")).strip()
            if text:
                cleaned.append(text[:120])
        return cleaned

    top_problem = clean_text("top_problem", 1200)
    if len(top_problem) < 8:
        return jsonify({"error": "top_problem is too short"}), 400

    payload = {
        "teacher_name": clean_text("teacher_name", 120),
        "role": clean_text("role", 160),
        "school_context": clean_text("school_context", 240),
        "top_problem": top_problem,
        "current_workaround": clean_text("current_workaround", 1200),
        "strongest_reaction": clean_text("strongest_reaction", 1200),
        "confusions": clean_text("confusions", 1200),
        "would_use_weekly": clean_text("would_use_weekly", 80),
        "quote": clean_text("quote", 1200),
        "next_step": clean_text("next_step", 600),
        "apps_discussed": clean_list("apps_discussed"),
        "tags": clean_list("tags"),
        "created_at": firestore.SERVER_TIMESTAMP,
    }
    payload.update(_code_research_note(payload))

    note_ref = _get_db().collection("users").document(uid).collection("research_notes").document()
    note_ref.set(payload)
    try:
        _recompute_research_signals()
    except Exception as exc:
        print(f"[{uid}] Warning: could not refresh research signals: {exc}")
    _log_usage_event(uid, "saved_research_note", {
        "apps_discussed_count": len(payload["apps_discussed"]),
        "tags_count": len(payload["tags"]),
        "would_use_weekly": payload["would_use_weekly"] or "unspecified",
        "problem_themes": payload["problem_themes"],
        "objection_themes": payload["objection_themes"],
        "segment": payload["segment"],
        "fit_score": payload["fit_score"],
    })
    return jsonify({"ok": True, "id": note_ref.id})


@flask_app.route("/daily-feed/setup", methods=["POST"])
def setup_daily_feed():
    """Enable or inspect the caller's private daily feed configuration."""
    uid = _verify_firebase_token(request)
    if not uid:
        return jsonify({"error": "unauthorized"}), 401

    data = request.get_json(silent=True) or {}
    enable = None
    if "enabled" in data:
        enable = _coerce_bool(data.get("enabled"), False)
    doc = _get_db().collection("users").document(uid).get()
    if not doc.exists:
        return jsonify({"error": "user not found"}), 404
    user_data = _ensure_daily_feed_config(uid, doc.to_dict() or {}, enable=enable)
    token = _safe_string(user_data.get("daily_feed_token"))

    if enable is True:
        _log_usage_event(uid, "enabled_daily_feed", {"publish_hour": _daily_feed_publish_hour(user_data)})

    return jsonify({
        "ok": True,
        "enabled": _coerce_bool(user_data.get("daily_feed_enabled"), False),
        "feed_url": _daily_feed_url_for_token(token),
        "daily_feed_timezone": _safe_timezone_name(user_data.get("daily_feed_timezone")),
        "daily_feed_publish_hour_local": _daily_feed_publish_hour(user_data),
        "daily_feed_status": _build_daily_feed_status(uid, user_data),
        "daily_feed_can_regenerate": _email_is_founder(user_data.get("email")),
    })


@flask_app.route("/daily-feed/generate-today", methods=["POST"])
def generate_daily_feed_today():
    """Generate today's daily feed episode for the signed-in user."""
    uid = _verify_firebase_token(request)
    if not uid:
        return jsonify({"error": "unauthorized"}), 401
    if not _user_is_founder(uid):
        return jsonify({"error": "forbidden"}), 403

    doc = _get_db().collection("users").document(uid).get()
    if not doc.exists:
        return jsonify({"error": "user not found"}), 404
    user_data = _ensure_daily_feed_config(uid, doc.to_dict() or {}, enable=True)
    _get_db().collection("users").document(uid).set({
        "daily_feed_last_attempted_at": firestore.SERVER_TIMESTAMP,
    }, merge=True)

    try:
        episode = _build_daily_feed_episode(uid, user_data, force=True)
    except Exception as exc:
        print(f"[{uid}] Could not generate daily feed episode: {exc}")
        _get_db().collection("users").document(uid).set({
            "daily_feed_last_error": str(exc)[:500],
            "daily_feed_last_error_at": firestore.SERVER_TIMESTAMP,
        }, merge=True)
        return jsonify({"error": str(exc)}), 502

    token = _safe_string(user_data.get("daily_feed_token"))
    refreshed = _get_db().collection("users").document(uid).get()
    refreshed_data = refreshed.to_dict() if refreshed.exists else user_data
    return jsonify({
        "ok": True,
        "feed_url": _daily_feed_url_for_token(token),
        "daily_feed_status": _build_daily_feed_status(uid, refreshed_data),
        "episode": {
            "id": episode.get("id") or episode.get("date_key"),
            "title": episode.get("title", ""),
            "description": episode.get("description", ""),
            "episode_type": episode.get("episode_type", ""),
            "duration_seconds": episode.get("duration_seconds", 0),
            "audio_url": _daily_feed_audio_url(token, _safe_string(episode.get("id") or episode.get("date_key"))),
        },
    })


@flask_app.route("/feed/<token>.xml")
def daily_feed_rss(token: str):
    """Return the private RSS feed for a user's latest Memnon audio."""
    token = _safe_string(token)
    if not token:
        return ("not found", 404)

    matches = list(_get_db().collection("users").where("daily_feed_token", "==", token).limit(1).stream())
    if not matches:
        return ("not found", 404)
    user_doc = matches[0]
    user_data = user_doc.to_dict() or {}

    latest_episode = _load_latest_daily_feed_episode(user_doc.id)
    episodes = [latest_episode] if latest_episode else []

    xml_body = _render_daily_feed_rss(user_data, token, episodes)
    return (
        xml_body,
        200,
        {
            "Content-Type": "application/rss+xml; charset=utf-8",
            "Cache-Control": "private, max-age=300",
        },
    )


@flask_app.route("/feed/<token>/library.xml")
def library_feed_rss(token: str):
    """Return the private library feed: every saved reading or recording, newest first."""
    token = _safe_string(token)
    user_doc = _user_for_feed_token(token) if token else None
    if not user_doc:
        return ("not found", 404)
    xml_body = _render_library_feed_rss(user_doc.to_dict() or {}, token, _load_library_feed_episodes(user_doc.id))
    return (xml_body, 200, {"Content-Type": "application/rss+xml; charset=utf-8", "Cache-Control": "private, max-age=300"})


@flask_app.route("/feed/<token>/library/<episode_id>.mp3")
def library_feed_audio(token: str, episode_id: str):
    """Stream one library episode for the token's owner."""
    token = _safe_string(token)
    episode_id = _safe_string(episode_id)
    user_doc = _user_for_feed_token(token) if token and episode_id else None
    if not user_doc:
        return ("not found", 404)
    snap = _get_db().collection("users").document(user_doc.id).collection("library_episodes").document(episode_id).get()
    if not snap.exists:
        return ("not found", 404)
    storage_path = _safe_string((snap.to_dict() or {}).get("audio_storage_path"))
    if not storage_path:
        return ("not found", 404)
    try:
        audio_bytes = _download_daily_feed_audio(storage_path)
    except Exception as exc:
        print(f"[{user_doc.id}] Could not read library audio {episode_id}: {exc}")
        return ("not found", 404)
    _record_feed_listen(user_doc.id, "library", episode_id, (snap.to_dict() or {}).get("published_at"))
    return (audio_bytes, 200, {"Content-Type": "audio/mpeg", "Content-Length": str(len(audio_bytes)), "Cache-Control": "private, max-age=3600"})


@flask_app.route("/feed/<token>/<episode_id>.mp3")
def daily_feed_audio(token: str, episode_id: str):
    """Stream only the latest private daily feed episode for a token."""
    token = _safe_string(token)
    episode_id = _safe_string(episode_id)
    if not token or not episode_id:
        return ("not found", 404)

    matches = list(_get_db().collection("users").where("daily_feed_token", "==", token).limit(1).stream())
    if not matches:
        return ("not found", 404)
    user_doc = matches[0]
    latest_episode = _load_latest_daily_feed_episode(user_doc.id)
    if not latest_episode or _safe_string(latest_episode.get("id")) != episode_id:
        return ("not found", 404)
    storage_path = _safe_string(latest_episode.get("audio_storage_path"))
    if not storage_path:
        return ("not found", 404)

    try:
        audio_bytes = _download_daily_feed_audio(storage_path)
    except Exception as exc:
        print(f"[{user_doc.id}] Could not read daily feed audio {episode_id}: {exc}")
        return ("unavailable", 502)

    _log_usage_event(user_doc.id, "fetched_daily_feed_audio", {"episode_id": episode_id})
    _record_feed_listen(user_doc.id, "daily", episode_id, latest_episode.get("published_at"))
    return (
        audio_bytes,
        200,
        {
            "Content-Type": "audio/mpeg",
            "Cache-Control": "private, max-age=3600",
        },
    )


@flask_app.route("/capture-token", methods=["GET", "POST", "DELETE"])
def capture_token_route():
    """Show, create/regenerate, or revoke the signed-in user's capture token.
    The raw token appears only in the POST response, once."""
    uid = _verify_firebase_token(request)
    if not uid:
        return jsonify({"error": "unauthorized"}), 401
    db = _get_db()
    if request.method == "POST":
        raw, summary = issue_capture_token(db, uid)
        _log_usage_event(uid, "issued_capture_token", {})
        return jsonify({**summary, "token": raw}), 201
    if request.method == "DELETE":
        existed = revoke_capture_token(db, uid, firestore.DELETE_FIELD)
        _log_usage_event(uid, "revoked_capture_token", {"existed": existed})
        return jsonify({"active": False})
    doc = db.collection("users").document(uid).get()
    return jsonify(capture_token_summary(doc.to_dict() if doc.exists else {}))


@flask_app.route("/me")
def get_me():
    """Return user config (no tokens) for the signed-in user."""
    uid = _verify_firebase_token(request)
    if not uid:
        return jsonify({"error": "unauthorized"}), 401
    doc = _get_db().collection("users").document(uid).get()
    data = doc.to_dict() if doc.exists else {}
    data.pop("google_drive_token", None)   # never send tokens to frontend
    data["capture_token"] = capture_token_summary(data)
    data["google_tasks_connected"] = _user_tasks_connected(data)
    data["google_calendar_connected"] = _user_calendar_connected(data)
    data["research_recommendations"] = (_load_research_signals().get("recommendations") or {})
    if data.get("daily_feed_token"):
        data["daily_feed_url"] = _daily_feed_url_for_token(_safe_string(data.get("daily_feed_token")))
    data["daily_feed_status"] = _build_daily_feed_status(uid, data)
    data["daily_feed_can_regenerate"] = _email_is_founder(data.get("email"))
    return jsonify(data)


@flask_app.route("/hf-status")
def get_hf_status():
    """Return Hugging Face runtime health plus embedding coverage for the signed-in user."""
    uid = _verify_firebase_token(request)
    if not uid:
        return jsonify({"error": "unauthorized"}), 401

    doc = _get_db().collection("users").document(uid).get()
    if not doc.exists:
        return jsonify({"error": "user not found"}), 404

    user_data = doc.to_dict() or {}
    return jsonify({
        "hugging_face_configured": bool(HUGGING_FACE_API_KEY),
        "runtime": embedding_runtime_status(),
        "user": {
            "uid": uid,
            "email": user_data.get("email", ""),
        },
        "coverage": _summarize_note_embedding_coverage(uid),
    })


@flask_app.route("/mcp", methods=["GET", "POST", "DELETE"])
def mcp_endpoint():
    """Remote MCP server (Streamable HTTP, stateless). Phase 1: public,
    read-only tools only, so no token is read."""
    if request.method == "POST" and (request.content_length or 0) > connector.MAX_BODY_BYTES:
        status, payload = connector.too_large()  # without reading the body
    else:
        status, payload = connector.handle_http(request.method, request.get_data())
    if payload is None:
        response = flask_app.response_class(status=status)
    else:
        response = jsonify(payload)
        response.status_code = status
    if status == 405:
        response.headers["Allow"] = "POST"
    return response


# ── Cloud Functions ────────────────────────────────────────────────────────────

@https_fn.on_request(
    region="us-central1",
    memory=options.MemoryOption.MB_512,
    timeout_sec=60,
    secrets=["OPENAI_API_KEY", "GOOGLE_CLIENT_SECRETS", "FLASK_SECRET", "HUGGING_FACE_API_KEY"],
)
def api(req: https_fn.Request) -> https_fn.Response:
    environ = dict(req.environ)
    path = environ.get("PATH_INFO", "") or ""
    if path == "/api":
        environ["PATH_INFO"] = "/"
    elif path.startswith("/api/"):
        environ["PATH_INFO"] = path[4:] or "/"
    with flask_app.request_context(environ):
        return flask_app.full_dispatch_request()


@scheduler_fn.on_schedule(
    schedule="every 1 minutes",
    region="us-central1",
    memory=options.MemoryOption.MB_512,
    timeout_sec=540,
    secrets=["OPENAI_API_KEY", "GOOGLE_CLIENT_SECRETS", "HUGGING_FACE_API_KEY"],
)
def worker(event: scheduler_fn.ScheduledEvent) -> None:
    users = _get_db().collection("users").where("active", "==", True).stream()
    for doc in users:
        uid = doc.id
        user_data = doc.to_dict()
        if user_data.get("drive_connected"):
            try:
                _sweep_user(uid, user_data)
            except Exception as exc:
                print(f"Sweep error [{uid}]: {exc}")


@scheduler_fn.on_schedule(
    schedule="every 15 minutes",
    region="us-central1",
    memory=options.MemoryOption.MB_512,
    timeout_sec=540,
    secrets=["OPENAI_API_KEY", "GOOGLE_CLIENT_SECRETS", "HUGGING_FACE_API_KEY"],
)
def daily_feed_worker(event: scheduler_fn.ScheduledEvent) -> None:
    now_utc = datetime.now(timezone.utc)
    users = _get_db().collection("users").where("daily_feed_enabled", "==", True).stream()
    for doc in users:
        uid = doc.id
        user_data = _ensure_daily_feed_config(uid, doc.to_dict() or {})
        try:
            local_now = _daily_feed_local_now(user_data, now_utc)
            publish_hour = _daily_feed_publish_hour(user_data)
            if local_now.hour < publish_hour:
                continue

            date_key = _daily_feed_date_key(user_data, now_utc)
            if _safe_string(user_data.get("daily_feed_last_generated_for")) == date_key:
                continue

            _get_db().collection("users").document(uid).set({
                "daily_feed_last_attempted_at": firestore.SERVER_TIMESTAMP,
            }, merge=True)
            _build_daily_feed_episode(uid, user_data, now_utc=now_utc)
        except Exception as exc:
            print(f"Daily feed error [{uid}]: {exc}")
            _get_db().collection("users").document(uid).set({
                "daily_feed_last_error": str(exc)[:500],
                "daily_feed_last_error_at": firestore.SERVER_TIMESTAMP,
            }, merge=True)
