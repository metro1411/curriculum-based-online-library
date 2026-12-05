"""Biblion AI engine: the single entry point routes use (``ask``) plus the
helpers they and the tests import as ``ai_engine.<name>``.

Focused modules do the work:
    retrieval.py   BM25 over lecturer material, module-code lookup, token budget
    prompts.py     the institution-aware system prompt, modes and context block
    rendering.py   sanitised Markdown/maths, answer keys, flashcards, follow-ups
    curriculum_context.py  curriculum records, prospectus and scope labels

Guarantees: never invents curriculum facts (the prompt forbids it and every
source shown is a real record), never raises to the caller (failures come
back as ``{"ok": False, "error": <clear message>}``) and never holds a worker
longer than ``AI_REQUEST_TIMEOUT`` seconds.
"""

from __future__ import annotations

import json
import logging
import re
import time

from flask import current_app, url_for

from biblion.ai import privacy, prompts
from biblion.ai.prompts import (  # noqa: F401 - public names used by routes and tests
    ALL_MODE_LABELS, DEFAULT_LECTURER_MODE, DEFAULT_MODE, LECTURER_MODE_LABELS, MODE_INSTRUCTIONS, MODE_LABELS,
    STYLE_INSTRUCTIONS, build_system_prompt, default_mode_for, modes_for, suggested_followups,
)
from biblion.ai.prompts import FOLLOWUP_MARKER
from biblion.ai.rendering import (  # noqa: F401
    _math_html, _replace_math, render_ai_answer, render_markdown, split_followups, strip_filler,
)
from biblion.ai.retrieval import (  # noqa: F401
    _resource_metadata_text, collect_candidates, detect_module_codes, modules_by_code, normalise_code, rank_chunks,
    tokenize as _tokenize, unique_sources,
)

logger = logging.getLogger("biblion.ai_engine")

RESPONSE_STYLES = ("guided", "simple", "detailed", "exam")
DEFAULT_TIMEOUT_SECONDS = 55       # Gunicorn kills a worker at 120 s.
DEFAULT_CONTEXT_TOKENS = 7000
MAX_ATTEMPTS = 3
_sleep = time.sleep                # patched in tests

UNAVAILABLE_MESSAGE = "Biblion AI isn't connected on this server yet. An administrator needs to add a Gemini API key."
GENERIC_ERROR_MESSAGE = "Biblion AI couldn't answer just now. Please try again in a moment."
TIMEOUT_MESSAGE = "Biblion AI took too long to answer. Please try again, or ask a shorter question."
EMPTY_MESSAGE = "Biblion AI couldn't produce an answer to that. Try rephrasing the question."

# ---------------------------------------------------------------------------
# Availability
# ---------------------------------------------------------------------------

_client_cache = {}


def is_available():
    """True only if the google-genai package imports AND an API key is set."""
    try:
        import google.genai  # noqa: F401
    except ImportError:
        return False
    return bool((current_app.config.get("GEMINI_API_KEY") or "").strip())


def _get_client():
    api_key = (current_app.config.get("GEMINI_API_KEY") or "").strip()
    if not api_key:
        return None
    if api_key in _client_cache:
        return _client_cache[api_key]
    try:
        from google import genai
        from google.genai import types
        client = genai.Client(api_key=api_key,
                              http_options=types.HttpOptions(timeout=int(_timeout_seconds() * 1000)))
        _client_cache[api_key] = client
        return client
    except Exception:
        logger.exception("Could not initialise the Gemini client.")
        return None


def _timeout_seconds():
    try:
        value = float(current_app.config.get("AI_REQUEST_TIMEOUT", DEFAULT_TIMEOUT_SECONDS))
    except (TypeError, ValueError):
        value = DEFAULT_TIMEOUT_SECONDS
    return max(10.0, min(value, 90.0))


# ---------------------------------------------------------------------------
# Retrieval
# ---------------------------------------------------------------------------

def retrieve_context(module=None, query="", resource=None, extra_resources=None, top_k=4, context=None,
                     allowed_module_ids=None, owner_id=None):
    """Search lecturer material, module records (exact codes first) and the live prospectus.

    Returns ``{"chunks", "has_good_match", "code_matches", "curriculum_matches",
    "prospectus_matches", "programme_matches", "retrieval_error"}``. A failure
    returns empty results with ``retrieval_error`` set: the chat still answers,
    labelled as general guidance.
    """
    try:
        result = _retrieve_resources(module, query, resource, extra_resources, top_k, context,
                                     allowed_module_ids=allowed_module_ids, owner_id=owner_id)
        from biblion.ai import curriculum_context
        code_matches = [
            {"kind": "module_code", "module": m, "text": curriculum_context.module_profile_text(m),
             "score": 99.0, "terms": 9}
            for m in modules_by_code(query)
        ]
        result["code_matches"] = code_matches
        if context is not None:
            tokens = _tokenize(query)
            curriculum = curriculum_context.retrieve_curriculum(tokens, context, _tokenize)
            result["curriculum_matches"] = _dedupe_modules(code_matches + curriculum)
            result["prospectus_matches"] = _strong_passages(
                curriculum_context.retrieve_prospectus(tokens, context, _tokenize))
            result["programme_matches"] = curriculum_context.retrieve_programmes(tokens, _tokenize)
        else:
            result["curriculum_matches"] = list(code_matches)
        return result
    except Exception:
        logger.exception("Curriculum retrieval failed")
        return {"chunks": [], "has_good_match": False, "code_matches": [], "curriculum_matches": [],
                "prospectus_matches": [], "programme_matches": [], "retrieval_error": True}


def _dedupe_modules(matches):
    """One record per module code (the same module is often listed in several programmes)."""
    seen, out = set(), []
    for item in matches:
        module = item["module"]
        key = normalise_code(module.code) or f"id:{module.id}"
        if key in seen or f"id:{module.id}" in seen:
            continue
        seen.update({key, f"id:{module.id}"})
        out.append(item)
    return out


def _strong_passages(matches, limit=3):
    """Prospectus passages close to the best match; weak coincidental hits add noise."""
    if not matches:
        return []
    top = matches[0]["score"]
    kept, texts = [], set()
    for item in matches:
        if item["score"] < 0.45 * top:
            continue
        key = item["text"].strip()[:200]
        if key in texts:
            continue
        texts.add(key)
        kept.append(item)
    return kept[:limit]


def _retrieve_resources(module, query, resource, extra_resources, top_k, context, allowed_module_ids=None,
                        owner_id=None):
    candidates, weights = collect_candidates(module=module, resource=resource, extra_resources=extra_resources,
                                             context=context, allowed=allowed_module_ids, owner_id=owner_id)
    chunks, has_good_match = rank_chunks(query, candidates, weights, resource=resource, top_k=top_k)
    return {"chunks": chunks, "has_good_match": has_good_match, "code_matches": [], "curriculum_matches": [],
            "prospectus_matches": [], "programme_matches": [], "retrieval_error": False}


def _audience(user):
    return "lecturer" if getattr(user, "is_lecturer", False) else "student"


def _build_current_turn(mode, student, module, resource, retrieved, question, response_style="guided",
                        context=None, scope=None, audience=None, answer_format=None, extra_lines=None):
    return prompts.build_current_turn(
        mode, student, module, resource, retrieved, question, response_style=response_style,
        context=context, scope=scope, audience=audience or _audience(student), answer_format=answer_format,
        extra_lines=extra_lines,
        budget_tokens=int(current_app.config.get("AI_CONTEXT_TOKENS", DEFAULT_CONTEXT_TOKENS)),
    )


# ---------------------------------------------------------------------------
# Provider calls
# ---------------------------------------------------------------------------

_TRANSIENT_CODES = {408, 429, 500, 502, 503, 504}
_TRANSIENT_WORDS = ("timed out", "timeout", "deadline", "unavailable", "overloaded", "connection reset",
                    "connecterror", "remoteprotocolerror", "temporarily", "try again")


def _status_code(error):
    for name in ("code", "status_code"):
        value = getattr(error, name, None)
        if isinstance(value, int):
            return value
    match = re.match(r"\s*(\d{3})\b", str(error))
    return int(match.group(1)) if match else None


def _is_transient(error):
    code = _status_code(error)
    if code is not None:
        return code in _TRANSIENT_CODES
    name = type(error).__name__.lower()
    detail = str(error).lower()
    return "timeout" in name or "connect" in name or any(word in detail for word in _TRANSIENT_WORDS)


def _is_timeout(error):
    return "timeout" in type(error).__name__.lower() or "timed out" in str(error).lower() \
        or _status_code(error) in (408, 504)


def _provider_error_message(error):
    """A safe, actionable message without exposing provider internals."""
    detail = str(error).lower()
    code = _status_code(error)
    if code in (401, 403) or any(token in detail for token in (
        "api key", "api_key", "unauthenticated", "authentication", "invalid credentials",
        "access_token_type_unsupported", "permission denied",
    )):
        return ("Gemini rejected the API credentials. An administrator needs to replace GEMINI_API_KEY "
                "and restart the app.")
    if code == 429 or any(token in detail for token in ("quota", "rate limit", "resource exhausted")):
        return "Biblion AI is busy (the provider's rate limit was reached). Please try again in a minute."
    if code == 404 or "model" in detail and "not found" in detail:
        return "The configured Gemini model is unavailable. An administrator needs to check GEMINI_MODEL."
    if _is_timeout(error):
        return TIMEOUT_MESSAGE
    if any(token in detail for token in ("connecterror", "connection", "network", "10013")):
        return "Biblion AI couldn't reach the provider. Check the server's internet connection and try again."
    return GENERIC_ERROR_MESSAGE


class _EmptyAnswer(Exception):
    pass


def _response_text(response):
    try:
        return (getattr(response, "text", None) or "").strip()
    except Exception:  # noqa: BLE001 - the SDK raises on some blocked responses
        return ""


def _call_model(client, model_name, contents, config_kwargs, deadline):
    """generate_content with per-attempt timeouts and backoff on transient errors."""
    from google.genai import types

    attempt = 0
    while True:
        attempt += 1
        remaining = deadline - time.monotonic()
        if remaining < 3:
            raise TimeoutError("AI request deadline reached")
        config = types.GenerateContentConfig(
            **config_kwargs, http_options=types.HttpOptions(timeout=int(remaining * 1000)))
        try:
            response = client.models.generate_content(model=model_name, contents=contents, config=config)
            text = _response_text(response)
            if not text:
                raise _EmptyAnswer("Empty response from Gemini")
            return response, text
        except _EmptyAnswer:
            raise
        except Exception as error:
            remaining = deadline - time.monotonic()
            backoff = 1.5 * (2 ** (attempt - 1))
            if attempt >= MAX_ATTEMPTS or not _is_transient(error) or remaining < backoff + 5:
                raise
            logger.warning("Transient AI provider error (%s); retrying in %.1fs.", type(error).__name__, backoff)
            _sleep(backoff)


def _web_grounding_allowed(retrieved, module, attachment):
    return bool(
        module is not None
        and attachment is None
        and not retrieved.get("has_good_match")
        and current_app.config.get("GEMINI_ENABLE_WEB_GROUNDING", True)
        and not current_app.extensions.get("gemini_web_grounding_unavailable")
    )


def _remember_web_grounding_capability_error(error):
    """Stop trying Google Search grounding for this process after a credential/permission failure."""
    detail = str(error).lower()
    if _status_code(error) in (401, 403) or "access_token_type_unsupported" in detail \
            or "invalid authentication credentials" in detail:
        current_app.extensions["gemini_web_grounding_unavailable"] = True
        logger.warning("Google Search grounding is unavailable for this key; using archive-first answers.")


def _field(value, *names):
    if value is None:
        return None
    for name in names:
        if isinstance(value, dict) and name in value:
            return value[name]
        result = getattr(value, name, None)
        if result is not None:
            return result
    return None


def _web_sources_from_response(response):
    """Public citations from Gemini Google Search grounding metadata."""
    candidates = _field(response, "candidates") or []
    candidate = candidates[0] if candidates else None
    metadata = _field(candidate, "grounding_metadata", "groundingMetadata")
    chunks = _field(metadata, "grounding_chunks", "groundingChunks") or []
    sources, seen_urls = [], set()
    for chunk in chunks:
        web = _field(chunk, "web")
        url = _field(web, "uri", "url")
        title = _field(web, "title")
        if not isinstance(url, str) or not url.startswith(("https://", "http://")) or url in seen_urls:
            continue
        seen_urls.add(url)
        sources.append({"title": (title or "Web source")[:220], "url": url})
        if len(sources) >= 5:
            break
    return sources


# ---------------------------------------------------------------------------
# Attachments
# ---------------------------------------------------------------------------

ATTACHMENT_TYPES = {
    "image/png": b"\x89PNG\r\n\x1a\n",
    "image/jpeg": b"\xff\xd8\xff",
    "image/webp": b"RIFF",
    "application/pdf": b"%PDF",
}
# Voice questions recorded in the browser (MediaRecorder gives webm/ogg in
# Chrome/Firefox and mp4 in Safari). Sent to Gemini inline, never stored.
AUDIO_TYPES = ("audio/webm", "audio/ogg", "audio/mp4", "audio/mpeg", "audio/wav")
_AUDIO_ALIASES = {
    "audio/x-wav": "audio/wav", "audio/wave": "audio/wav", "audio/vnd.wave": "audio/wav",
    "audio/mp3": "audio/mpeg", "audio/x-m4a": "audio/mp4", "audio/m4a": "audio/mp4", "audio/aac": "audio/mp4",
    "audio/opus": "audio/ogg",
}
# Names Gemini documents for inline audio.
GEMINI_AUDIO_TYPES = {"audio/mp4": "audio/m4a", "audio/mpeg": "audio/mp3"}
MAX_ATTACHMENT_BYTES = 8 * 1024 * 1024


def _audio_matches(mime, data):
    if mime == "audio/webm":
        return data.startswith(b"\x1a\x45\xdf\xa3")
    if mime == "audio/ogg":
        return data.startswith(b"OggS")
    if mime == "audio/wav":
        return data.startswith(b"RIFF") and data[8:12] == b"WAVE"
    if mime == "audio/mp4":
        return data[4:8] == b"ftyp"
    if mime == "audio/mpeg":
        return data.startswith(b"ID3") or (len(data) > 1 and data[0] == 0xFF and data[1] & 0xE0 == 0xE0)
    return False


def read_attachment(payload):
    """Validate a base64 attachment from the chat. Returns (bytes, mime, name) or raises ValueError."""
    import base64
    import binascii

    if not isinstance(payload, dict):
        raise ValueError("The attachment could not be read.")
    mime = str(payload.get("mime") or "").lower().split(";", 1)[0].strip()
    mime = _AUDIO_ALIASES.get(mime, mime)
    is_audio = mime in AUDIO_TYPES
    if mime not in ATTACHMENT_TYPES and not is_audio:
        if mime.startswith("audio/"):
            raise ValueError("That recording format isn't supported. Try again in Chrome, Edge, Firefox or Safari.")
        raise ValueError("Attach a PNG, JPEG or WebP image, a PDF, or a voice recording.")
    limit_message = ("Voice questions must be 8 MB or smaller (about 2 minutes)." if is_audio
                     else "Attachments must be 8 MB or smaller.")
    raw = payload.get("data") or ""
    if not isinstance(raw, str) or len(raw) > MAX_ATTACHMENT_BYTES * 4 // 3 + 8:
        raise ValueError(limit_message)
    try:
        data = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("The attachment could not be read.") from None
    if not data:
        raise ValueError("The recording is empty." if is_audio else "The attachment is empty.")
    if len(data) > MAX_ATTACHMENT_BYTES:
        raise ValueError(limit_message)
    if is_audio:
        if not _audio_matches(mime, data):
            raise ValueError("The file contents do not match its type.")
    elif not data.startswith(ATTACHMENT_TYPES[mime]) or (mime == "image/webp" and data[8:12] != b"WEBP"):
        raise ValueError("The file contents do not match its type.")
    default_name = "Voice question" if is_audio else "attachment"
    name = " ".join(str(payload.get("name") or default_name).split())[:120]
    return data, mime, name


def is_audio_attachment(attachment):
    return attachment is not None and attachment[1] in AUDIO_TYPES


# ---------------------------------------------------------------------------
# Main entry points
# ---------------------------------------------------------------------------

def _failure(message):
    return {"ok": False, "error": message, "answer_text": "", "answer_html": "", "sources": [],
            "web_sources": [], "general_guidance": True, "web_grounded": False, "followups": []}


def _history_contents(history, budget_tokens=6000, user=None):
    """The most recent turns that fit the budget, oldest first, with personal identifiers removed."""
    contents, spent = [], 0
    for turn in reversed((history or [])[-12:]):
        content = privacy.redact((turn.get("content") or "").strip()[:6000], user)
        if not content:
            continue
        cost = len(content) // 4 + 1
        if spent + cost > budget_tokens:
            break
        spent += cost
        role = "model" if turn.get("role") == "assistant" else "user"
        contents.append({"role": role, "parts": [{"text": content}]})
    contents.reverse()
    return contents


def ask(*, mode, question, module=None, resource=None, history=None, student=None,
        extra_resources=None, response_style="guided", attachment=None, resource_url=None):
    """Ask Biblion AI. ``student`` is the signed-in user (student or lecturer).

    ``attachment`` is an optional (bytes, mime, name) from read_attachment (an
    image, PDF or voice recording); it is sent to the model once and never
    stored. ``resource_url(resource_id)`` builds citation links. Never raises.
    """
    if not is_available():
        return _failure(UNAVAILABLE_MESSAGE)
    try:
        prep, failure = _prepare(mode=mode, question=question, module=module, resource=resource, history=history,
                                 user=student, extra_resources=extra_resources, response_style=response_style,
                                 attachment=attachment, resource_url=resource_url)
        if failure:
            return failure
        return _ask_blocking(prep)
    except Exception:
        logger.exception("Biblion AI request failed unexpectedly")
        return _failure(GENERIC_ERROR_MESSAGE)


def ask_stream(*, mode, question, module=None, resource=None, history=None, student=None,
               extra_resources=None, response_style="guided", attachment=None, resource_url=None):
    """Like :func:`ask`, but yields events as the model writes.

    Events: ``{"type": "delta", "text": str}`` (display text to append, with the
    follow-up marker and filler already held back), then exactly one of
    ``{"type": "done", "result": <ask() result>}`` or ``{"type": "error", "error": str}``.
    Never raises.
    """
    if not is_available():
        yield {"type": "error", "error": UNAVAILABLE_MESSAGE}
        return
    try:
        prep, failure = _prepare(mode=mode, question=question, module=module, resource=resource, history=history,
                                 user=student, extra_resources=extra_resources, response_style=response_style,
                                 attachment=attachment, resource_url=resource_url)
        if failure:
            yield {"type": "error", "error": failure["error"]}
            return
        yield from _ask_streaming(prep)
    except GeneratorExit:
        raise
    except Exception:
        logger.exception("Biblion AI stream failed unexpectedly")
        yield {"type": "error", "error": GENERIC_ERROR_MESSAGE}


def _default_resource_url(audience):
    def build(resource_id):
        try:
            if audience == "lecturer":
                return url_for("lecturer.manage_resources")
            return url_for("student.resource_view", resource_id=resource_id)
        except Exception:  # noqa: BLE001 - no request context (scripts, some tests)
            return None
    return build


def _needs_not_in_materials(audience, scope, question, attachment, answer_format):
    if audience != "student" or attachment is not None or answer_format is not None:
        return False
    if scope == "general_academic":
        return len((question or "").strip()) >= 8
    if scope == "outside_curriculum":
        from biblion.learning.activity import is_academic_question
        return is_academic_question(question)
    return False


def _prepare(*, mode, question, module, resource, history, user, extra_resources, response_style, attachment,
             resource_url):
    """Everything up to the provider call. Returns (prep, None) or (None, failure)."""
    from biblion.ai import curriculum_context

    audience = _audience(user)
    if mode not in modes_for(audience):
        mode = default_mode_for(audience)
    if response_style not in RESPONSE_STYLES:
        response_style = "guided"

    allowed = owner_id = None
    if audience == "lecturer":
        context = curriculum_context.build_lecturer_context(user, module)
        allowed = {m.id for m in context.modules}
        owner_id = user.id
        # Teaching context never reaches beyond the lecturer's approved modules.
        if module is not None and module.id not in allowed:
            module = None
        if resource is not None and resource.module_id not in allowed:
            resource = None
        context.selected_module = module
    else:
        context = curriculum_context.build_context(student=user, module=module)

    retrieved = retrieve_context(module=module, query=question, resource=resource, extra_resources=extra_resources,
                                 context=context, allowed_module_ids=allowed, owner_id=owner_id)
    scope = curriculum_context.classify(_tokenize(question), context, retrieved, _tokenize)
    general_guidance = scope != "lecturer_content"
    answer_format = "programme" if prompts.programme_format(question, retrieved, mode) else None
    if general_guidance and resource is not None:
        sources = [item["resource"] for item in retrieved["chunks"] if item["resource"].id == resource.id][:1]
    else:
        sources = [] if general_guidance else unique_sources(retrieved["chunks"])

    client = _get_client()
    if client is None:
        return None, _failure(UNAVAILABLE_MESSAGE)

    is_audio = attachment is not None and attachment[1].startswith("audio/")
    extra_lines = []
    if audience == "student":
        extra_lines.append(prompts.tutor_line(mode, question, history, has_attachment=attachment is not None
                                              and not is_audio))
    extra_lines.append(prompts.confidence_line(retrieved))
    turn_text = _build_current_turn(mode, user, module, resource, retrieved, privacy.redact(question, user),
                                    response_style=response_style, context=context, scope=scope,
                                    audience=audience, answer_format=answer_format, extra_lines=extra_lines)
    contents = _history_contents(history, user=user)
    parts = [{"text": turn_text}]
    if attachment is not None:
        data, mime, name = attachment
        if is_audio:
            parts[0]["text"] += (
                "\n\nVOICE QUESTION: the question is in the attached recording (Swahili or English). Start your "
                f"reply with one line `{HEARD_PREFIX} <what they said, word for word>`, then answer it in the "
                "language they spoke.")
        else:
            parts[0]["text"] += f"\n\nATTACHED FILE: {privacy.redact(name, user)} ({mime}). Read it carefully and answer about it."
        parts.append({"inline_data": {"mime_type": GEMINI_AUDIO_TYPES.get(mime, mime), "data": data}})
    contents.append({"role": "user", "parts": parts})

    from google.genai import types
    model_name = current_app.config.get("GEMINI_MODEL", "gemini-3.5-flash")
    deep = mode in ("solve", "assessment", "lesson_plan") or response_style in ("detailed", "exam")
    base = {
        "system_instruction": build_system_prompt(audience),
        "max_output_tokens": current_app.config.get("GEMINI_MAX_OUTPUT_TOKENS", 4096),
        "thinking_config": types.ThinkingConfig(thinking_level="high" if deep else "low"),
    }
    variants = []
    if _web_grounding_allowed(retrieved, module, attachment):
        variants.append(("web", {**base, "tools": [types.Tool(google_search=types.GoogleSearch())]}))
    variants.append(("plain", base))

    url_for_resource = resource_url or _default_resource_url(audience)
    citations = {}
    for i, item in enumerate(retrieved.get("chunks") or [], start=1):
        r = item["resource"]
        citations[str(i)] = {"title": r.title, "url": url_for_resource(r.id)}
    prospectus_labels = prospectus_source_labels(retrieved.get("prospectus_matches") or [])
    for i, item in enumerate(prospectus_labels, start=1):
        citations[f"P{i}"] = {"title": f"Prospectus: {item['title']}"}

    return {
        "client": client, "model_name": model_name, "contents": contents, "variants": variants,
        "mode": mode, "question": question, "module": module, "audience": audience, "scope": scope,
        "context": context, "retrieved": retrieved, "sources": sources, "general_guidance": general_guidance,
        "answer_format": answer_format, "attachment": attachment, "is_audio": is_audio,
        "citations": citations, "prospectus_labels": prospectus_labels,
        "not_in_materials": _needs_not_in_materials(audience, scope, question, attachment, answer_format),
    }, None


def _ask_blocking(prep):
    deadline = time.monotonic() + _timeout_seconds()
    client, model_name, contents = prep["client"], prep["model_name"], prep["contents"]
    response = raw_text = None
    used_web = False
    last_error = None
    for name, config_kwargs in prep["variants"]:
        try:
            response, raw_text = _call_model(client, model_name, contents, config_kwargs, deadline)
            used_web = name == "web"
            break
        except _EmptyAnswer as error:
            last_error = error
            if name == "web":
                continue
        except Exception as error:  # noqa: BLE001 - every provider failure becomes a message
            last_error = error
            if name == "web" and not _is_timeout(error):
                # Search grounding can be unavailable for a key, model or region;
                # a normal curriculum-grounded answer is still better than none.
                _remember_web_grounding_capability_error(error)
                logger.warning("Web grounding failed; retrying without web search.")
                continue
            if "thinking" in str(error).lower() and "thinking_config" in config_kwargs:
                try:
                    trimmed = {k: v for k, v in config_kwargs.items() if k != "thinking_config"}
                    response, raw_text = _call_model(client, model_name, contents, trimmed, deadline)
                    break
                except Exception as retry_error:  # noqa: BLE001
                    last_error = retry_error
            break

    if raw_text is None:
        if isinstance(last_error, _EmptyAnswer):
            return _failure(EMPTY_MESSAGE)
        logger.warning("Gemini call failed: %s", type(last_error).__name__ if last_error else "unknown")
        return _failure(_provider_error_message(last_error) if last_error else GENERIC_ERROR_MESSAGE)
    web_sources = _web_sources_from_response(response) if used_web else []
    return _finish(prep, raw_text, web_sources)


def _chunk_text(chunk):
    try:
        return getattr(chunk, "text", None) or ""
    except Exception:  # noqa: BLE001 - the SDK raises on some blocked chunks
        return ""


def _stream_model(client, model_name, contents, config_kwargs, deadline):
    """generate_content_stream with backoff on transient errors before the first chunk."""
    from google.genai import types

    attempt = 0
    while True:
        attempt += 1
        remaining = deadline - time.monotonic()
        if remaining < 3:
            raise TimeoutError("AI request deadline reached")
        config = types.GenerateContentConfig(
            **config_kwargs, http_options=types.HttpOptions(timeout=int(remaining * 1000)))
        started = False
        try:
            for chunk in client.models.generate_content_stream(model=model_name, contents=contents, config=config):
                started = True
                if time.monotonic() > deadline:
                    raise TimeoutError("AI request deadline reached")
                yield chunk
            return
        except Exception as error:
            remaining = deadline - time.monotonic()
            backoff = 1.5 * (2 ** (attempt - 1))
            if started or attempt >= MAX_ATTEMPTS or not _is_transient(error) or remaining < backoff + 5:
                raise
            logger.warning("Transient AI provider error (%s); retrying in %.1fs.", type(error).__name__, backoff)
            _sleep(backoff)


def _ask_streaming(prep):
    deadline = time.monotonic() + _timeout_seconds()
    client, model_name, contents = prep["client"], prep["model_name"], prep["contents"]
    last_error = None
    for name, config_kwargs in prep["variants"]:
        attempts = [config_kwargs]
        while attempts:
            kwargs = attempts.pop(0)
            raw, sent, web_sources = "", "", []
            try:
                for chunk in _stream_model(client, model_name, contents, kwargs, deadline):
                    if name == "web":
                        for source in _web_sources_from_response(chunk):
                            if source not in web_sources:
                                web_sources.append(source)
                    piece = _chunk_text(chunk)
                    if not piece:
                        continue
                    raw += piece
                    visible = stream_display(raw, prep)
                    if visible.startswith(sent) and len(visible) > len(sent):
                        yield {"type": "delta", "text": visible[len(sent):]}
                        sent = visible
                if not raw.strip():
                    raise _EmptyAnswer("Empty response from Gemini")
                visible = stream_display(raw, prep, final=True)
                if visible.startswith(sent) and len(visible) > len(sent):
                    yield {"type": "delta", "text": visible[len(sent):]}
            except _EmptyAnswer as error:
                last_error = error
                break
            except Exception as error:  # noqa: BLE001
                last_error = error
                if raw:
                    logger.warning("Gemini stream broke off: %s", type(error).__name__)
                    yield {"type": "error", "error": _provider_error_message(error)}
                    return
                if name == "web" and not _is_timeout(error):
                    _remember_web_grounding_capability_error(error)
                    break
                if "thinking" in str(error).lower() and "thinking_config" in kwargs:
                    attempts.append({k: v for k, v in kwargs.items() if k != "thinking_config"})
                    continue
                yield {"type": "error", "error": _provider_error_message(error)}
                return
            yield {"type": "done", "result": _finish(prep, raw, web_sources[:5] if name == "web" else [])}
            return
    if isinstance(last_error, _EmptyAnswer) or last_error is None:
        yield {"type": "error", "error": EMPTY_MESSAGE}
    else:
        yield {"type": "error", "error": _provider_error_message(last_error)}


HEARD_PREFIX = "HEARD:"


def _split_heard(text):
    """(transcript, rest) when the answer opens with the voice transcript line."""
    stripped = (text or "").lstrip()
    match = re.match(r"`?\**HEARD:\**\s*(.*?)`?\s*(?:\n|$)", stripped, flags=re.I)
    if not match:
        return "", text or ""
    transcript = match.group(1).strip().strip('"“”').strip()
    return transcript[:1000], stripped[match.end():]


def stream_display(raw, prep, final=False):
    """What the reader should see so far: transcript line, filler and follow-ups held back.

    ``final`` is the last call, when nothing more is coming and nothing is held.
    Trailing offers are removed only from the final answer HTML.
    """
    text = raw or ""
    if prep.get("is_audio"):
        if "\n" not in text.lstrip() and not final and len(text) < 600:
            return ""
        _, text = _split_heard(text)
    if FOLLOWUP_MARKER in text:
        text = text.split(FOLLOWUP_MARKER, 1)[0]
    elif not final:
        # Hold back a possible partial marker at the end.
        for size in range(len(FOLLOWUP_MARKER), 0, -1):
            if text.endswith(FOLLOWUP_MARKER[:size]):
                text = text[:-size]
                break
    body = text.lstrip()
    if not final and "\n" not in body and len(body) < 240:
        return ""      # wait for the first line so a praise opener can be dropped
    body = _strip_opener(body)
    if prep.get("not_in_materials") and not body.startswith(prompts.NOT_IN_MATERIALS):
        body = f"{prompts.NOT_IN_MATERIALS}\n\n{body}"
    return body


def _strip_opener(text):
    """The opening half of strip_filler, safe to apply to a partial answer."""
    from biblion.ai.rendering import _HERE_IS_LINE, _PRAISE_OPENER
    value = text
    for _ in range(2):
        updated = _HERE_IS_LINE.sub("", _PRAISE_OPENER.sub("", value, count=1), count=1).lstrip()
        if updated == value:
            break
        value = updated
    if value[:1].islower():
        value = value[0].upper() + value[1:]
    return value


def _source_note(sources, prospectus_sources, curriculum_sources, prep):
    count = len(sources)
    if count:
        return f"{count} lecturer file{'' if count == 1 else 's'}"
    if prospectus_sources:
        return "prospectus"
    if curriculum_sources:
        return "module record"
    if prep.get("is_audio"):
        return "voice question"
    if prep.get("attachment") is not None:
        return "your attachment"
    return "general knowledge"


def _finish(prep, raw_text, web_sources):
    from biblion.ai import curriculum_context

    transcript = ""
    if prep.get("is_audio"):
        transcript, raw_text = _split_heard(raw_text)
    answer_text, followups = split_followups(raw_text)
    answer_text = strip_filler(answer_text)
    if not answer_text:
        return _failure(EMPTY_MESSAGE)
    if prep.get("not_in_materials") and not answer_text.startswith(prompts.NOT_IN_MATERIALS):
        answer_text = f"{prompts.NOT_IN_MATERIALS}\n\n{answer_text}"
    mode, answer_format, retrieved = prep["mode"], prep["answer_format"], prep["retrieved"]
    format_label = prompts.PROGRAMME_FORMAT_LABEL if answer_format == "programme" else None

    curriculum_sources, seen = [], set()
    for item in retrieved.get("curriculum_matches") or []:
        m = item["module"]
        if m.id not in seen:
            seen.add(m.id)
            curriculum_sources.append({"module_id": m.id, "name": m.name, "code": m.code})
    prospectus_sources = prep["prospectus_labels"]
    source_note = _source_note(prep["sources"], prospectus_sources, curriculum_sources, prep)

    return {
        "ok": True,
        "error": None,
        "mode": mode,
        "answer_format": answer_format,
        "answer_text": answer_text,
        "answer_html": render_ai_answer(answer_text, mode, format_label, source_note, prep["citations"]),
        "sources": prep["sources"],
        "web_sources": web_sources,
        "general_guidance": prep["general_guidance"],
        "web_grounded": bool(web_sources),
        "followups": followups or suggested_followups(prep["question"], mode, prep["module"]),
        "context_label": prep["scope"],
        "context_label_text": curriculum_context.CONTEXT_LABELS[prep["scope"]],
        "curriculum_context": prep["context"].summary(),
        "curriculum_sources": curriculum_sources[:3],
        "prospectus_sources": prospectus_sources,
        "retrieval_error": retrieved.get("retrieval_error", False),
        "source_note": source_note,
        "transcript": transcript,
    }


# ---------------------------------------------------------------------------
# Stored sources
# ---------------------------------------------------------------------------

def prospectus_source_labels(matches):
    """Where each prospectus passage sits, e.g. "Examination Regulations › 9.0 Absence from Examination"."""
    labels = []
    for item in matches:
        heading = item["text"].split("\n", 1)[0]
        place = heading[1:-1] if heading.startswith("[") and heading.endswith("]") else ""
        place = re.sub(r"^Chapter [A-Za-z]+:\s*", "", place)
        label = {"title": place or item["title"]}
        if label not in labels:
            labels.append(label)
    return labels


def sources_to_json(sources, web_sources=None, prospectus_sources=None, curriculum_sources=None):
    archive_sources = [
        {"kind": "archive", "id": r.id, "title": r.title, "type": r.type_label, "verified": r.is_verified}
        for r in sources
    ]
    supplementary = [
        {"kind": "web", "title": item["title"], "url": item["url"], "type": "Web source"}
        for item in (web_sources or []) if item.get("title") and item.get("url")
    ]
    prospectus = [{"kind": "prospectus", "title": item["title"]} for item in (prospectus_sources or [])]
    curriculum = [
        {"kind": "curriculum", "module_id": item.get("module_id"), "title": item.get("name"), "code": item.get("code")}
        for item in (curriculum_sources or []) if item.get("name")
    ]
    return json.dumps(archive_sources + supplementary + prospectus + curriculum)


def sources_from_json(raw):
    if not raw:
        return []
    try:
        value = json.loads(raw)
    except Exception:  # noqa: BLE001
        return []
    return value if isinstance(value, list) else []


def prospectus_sources_from_json(raw):
    return [item for item in sources_from_json(raw) if isinstance(item, dict) and item.get("kind") == "prospectus"]


def curriculum_sources_from_json(raw):
    return [item for item in sources_from_json(raw) if isinstance(item, dict) and item.get("kind") == "curriculum"]


def split_sources(raw):
    archive_sources, web_sources = [], []
    for item in sources_from_json(raw):
        if not isinstance(item, dict):
            continue
        if item.get("kind") == "web":
            if item.get("url"):
                web_sources.append(item)
        elif item.get("kind") in (None, "archive") and item.get("id"):
            archive_sources.append(item)
    return archive_sources, web_sources
