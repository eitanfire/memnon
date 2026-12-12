"""One chat-completions client with provider fallback.

Every chat call goes through chat(). Providers are tried in order
(MEMNON_AI_PROVIDERS, default "openai,huggingface"); a provider that is out
of credit, rate-limited, down or slow hands the call to the next one. A 400
means our request is wrong, so it is raised rather than retried elsewhere.

Hugging Face calls go through the OpenAI-compatible router with a pinned
provider suffix, never ":auto": the pinned provider must keep no prompts or
outputs (DeepInfra's standard inference API stores neither).

The same file lives in functions/ and src/, which are packaged separately;
tests/test_ai_chat.py keeps the two copies identical.
"""
from __future__ import annotations

import json
import os
import re
import socket
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Sequence

OPENAI_URL = "https://api.openai.com/v1/chat/completions"
HF_URL = "https://router.huggingface.co/v1/chat/completions"
DEFAULT_PROVIDERS = ("openai", "huggingface")
DEFAULT_OPENAI_MODEL = "gpt-4o-mini"
DEFAULT_HF_MODEL = "Qwen/Qwen3-235B-A22B-Instruct-2507:deepinfra"

# Statuses that say "this provider can't serve you now", not "your request is wrong".
FALLBACK_STATUSES = {401, 402, 403, 408, 409, 429}
# After a quota or auth failure, skip that provider for a while instead of
# paying a failed round trip on every call.
COOLDOWN_SECONDS = 600
_cooldown_until: Dict[str, float] = {}

Post = Callable[[str, dict, dict], dict]


class ChatResult(NamedTuple):
    text: str
    provider: str
    model: str
    finish_reason: str = ""


class ProviderUnavailable(RuntimeError):
    """One provider could not serve the call; the next one may."""


class AllProvidersFailed(RuntimeError):
    """No configured provider could serve the call. Safe to retry later."""


def _http_post_json(url: str, payload: dict, headers: dict, timeout: float = 60) -> dict:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", **headers},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read())


def provider_order(providers: Optional[Sequence[str]] = None) -> List[str]:
    if providers is None:
        raw = os.environ.get("MEMNON_AI_PROVIDERS", "")
        providers = [p for p in raw.split(",")] if raw.strip() else list(DEFAULT_PROVIDERS)
    return [p.strip().lower() for p in providers if p and p.strip()]


def default_keys() -> Dict[str, str]:
    return {
        "openai": os.environ.get("OPENAI_API_KEY", ""),
        "huggingface": os.environ.get("HUGGING_FACE_API_KEY", "") or os.environ.get("HF_TOKEN", ""),
    }


def any_provider_configured(keys: Optional[Dict[str, str]] = None, providers: Optional[Sequence[str]] = None) -> bool:
    keys = keys if keys is not None else default_keys()
    return any(keys.get(p) for p in provider_order(providers))


def _model_for(provider: str, models: Dict[str, str]) -> str:
    if provider == "openai":
        return models.get("openai") or DEFAULT_OPENAI_MODEL
    return models.get("huggingface") or os.environ.get("MEMNON_HF_CHAT_MODEL", "") or DEFAULT_HF_MODEL


def _hf_json_mode_supported() -> bool:
    return os.environ.get("MEMNON_HF_JSON_MODE", "1").strip().lower() not in {"0", "false", "no"}


def _error_text(exc: urllib.error.HTTPError) -> str:
    try:
        return exc.read().decode("utf-8", "replace")[:500]
    except Exception:
        return ""


def _is_quota_or_auth(status: int, body: str) -> bool:
    return status in {401, 402, 403} or "insufficient_quota" in body or "credit_balance" in body


def strip_code_fence(text: str) -> str:
    match = re.match(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", text or "", re.DOTALL)
    return match.group(1) if match else (text or "")


def _call_provider(
    provider: str,
    messages: List[dict],
    *,
    api_key: str,
    model: str,
    json_mode: bool,
    max_tokens: Optional[int],
    temperature: float,
    timeout: float,
    post: Optional[Post],
) -> ChatResult:
    url = OPENAI_URL if provider == "openai" else HF_URL
    body: Dict[str, Any] = {"model": model, "messages": messages, "temperature": temperature}
    if max_tokens is not None:
        body["max_tokens"] = max(64, int(max_tokens))
    if json_mode:
        if provider == "openai" or _hf_json_mode_supported():
            body["response_format"] = {"type": "json_object"}
        else:
            body["messages"] = [
                {"role": "system", "content": "Respond with one valid JSON object and nothing else."},
                *messages,
            ]
    headers = {"Authorization": f"Bearer {api_key}"}
    try:
        if post is not None:
            response = post(url, body, headers)
        else:
            response = _http_post_json(url, body, headers, timeout=timeout)
    except urllib.error.HTTPError as exc:
        detail = _error_text(exc)
        if exc.code in FALLBACK_STATUSES or exc.code >= 500:
            if _is_quota_or_auth(exc.code, detail):
                _cooldown_until[provider] = time.time() + COOLDOWN_SECONDS
            raise ProviderUnavailable(f"{provider} HTTP {exc.code}") from exc
        raise RuntimeError(f"{provider} API error {exc.code}: {detail}") from exc
    except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError) as exc:
        raise ProviderUnavailable(f"{provider} unreachable: {type(exc).__name__}") from exc

    choice = (response.get("choices") or [{}])[0]
    text = (choice.get("message") or {}).get("content") or ""
    if json_mode:
        text = strip_code_fence(text)
    return ChatResult(text, provider, model, choice.get("finish_reason") or "")


def chat(
    messages: List[dict],
    *,
    json_mode: bool = False,
    max_tokens: Optional[int] = None,
    temperature: float = 0.2,
    purpose: str = "chat",
    timeout: float = 60,
    keys: Optional[Dict[str, str]] = None,
    models: Optional[Dict[str, str]] = None,
    providers: Optional[Sequence[str]] = None,
    post: Optional[Post] = None,
) -> ChatResult:
    """Send one chat call to the first provider that can answer it.

    keys and models are keyed by provider ("openai", "huggingface"); missing
    keys come from the environment. Logs one line naming the provider that
    answered, never the prompt.
    """
    keys = {**default_keys(), **{k: v for k, v in (keys or {}).items() if v}}
    models = models or {}
    order = provider_order(providers)
    failures: List[str] = []
    now = time.time()
    # A cooled-down provider is still tried last rather than not at all.
    ready = [p for p in order if _cooldown_until.get(p, 0) <= now]
    order = ready + [p for p in order if p not in ready]
    for provider in order:
        if provider not in ("openai", "huggingface"):
            failures.append(f"{provider} unknown")
            continue
        api_key = keys.get(provider) or ""
        if not api_key:
            failures.append(f"{provider} no key")
            continue
        model = _model_for(provider, models)
        try:
            result = _call_provider(
                provider, messages, api_key=api_key, model=model, json_mode=json_mode,
                max_tokens=max_tokens, temperature=temperature, timeout=timeout, post=post,
            )
        except ProviderUnavailable as exc:
            failures.append(str(exc))
            print(f"[ai_chat] {purpose}: {exc}; trying next provider")
            continue
        _cooldown_until.pop(provider, None)
        print(f"[ai_chat] {purpose}: answered by {provider} ({model})")
        return result
    raise AllProvidersFailed(f"{purpose}: no provider answered ({'; '.join(failures) or 'none configured'})")


def chat_json(messages: List[dict], **kwargs: Any) -> tuple[dict, ChatResult]:
    """chat() in JSON mode, parsed. One retry when the reply isn't valid JSON."""
    kwargs["json_mode"] = True
    purpose = kwargs.get("purpose", "chat")
    result = chat(messages, **kwargs)
    try:
        return json.loads(result.text), result
    except json.JSONDecodeError as exc:
        print(f"[ai_chat] {purpose}: unparseable JSON from {result.provider} "
              f"(chars={len(result.text)}, error={exc.msg}); retrying once")
    result = chat(messages, **kwargs)
    return json.loads(result.text), result
