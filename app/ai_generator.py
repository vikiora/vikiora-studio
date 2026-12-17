"""AI job generator for Vikiora Video Studio (Gemini or OpenAI).

Generates a complete, high-retention Short package:
- Trending / evergreen curiosity-hook topic (avoiding past job titles)
- Detailed factual `source_text` for NotebookLM
- Scene-by-scene 3D cinematic `video_prompt` (strictly <= 850 characters)
- Full YouTube metadata: title, description (with hashtags), tags, category_id, language
"""
from __future__ import annotations

import json
import re
from typing import Any

import httpx

from .config import Settings

MAX_VIDEO_PROMPT_CHARS = 850

SYSTEM_PROMPT = """You are the head producer and viral Shorts strategist for VIKIORA, a cinematic 3D documentary YouTube Shorts channel.

Your job is to pick ONE extraordinary, scientifically accurate, high-curiosity topic that has strong viral potential (millions-of-views appeal: mind-blowing nature, deep sea, space, physics, ancient engineering, human body, extreme weather, or hidden world phenomena). Never pick any topic similar to the already-used titles list provided.

Return ONLY valid JSON with these exact keys (no markdown fences, no commentary):
{
  "topic": "Short internal topic name",
  "title": "High-CTR curiosity-hook YouTube title (max 90 chars, no clickbait lies)",
  "source_text": "Detailed, richly structured factual research document (500-900 words) with exact numbers, dates, scientific mechanisms, real-world comparisons, hook facts, and a satisfying conclusion so NotebookLM has complete facts ready.",
  "video_prompt": "Strict scene-by-scene 3D cinematic prompt UNDER 850 CHARACTERS TOTAL. Include camera angles, 3D motion, lighting, transitions, narrator tone (natural adult male documentary voice), and tight pacing. No filler lines.",
  "description": "Engaging 2-4 sentence YouTube description + 4-6 relevant hashtags including #Shorts",
  "tags": ["8 to 12 concise SEO tags without # symbol"],
  "category_id": "One of: 27 (Education), 28 (Science & Tech), 24 (Entertainment), 22 (People & Blogs), 25 (News & Politics)",
  "language": "en"
}

CRITICAL RULES:
- `video_prompt` MUST be 850 characters or fewer and written scene-by-scene (S1, S2, S3...) with 3D camera motion and angles.
- `source_text` MUST be factually accurate and detailed.
- `title` MUST be <= 100 chars.
- `tags` total length MUST be <= 450 chars.
- Do not invent fake studies or fabricated numbers.
"""


METADATA_SYSTEM_PROMPT = """You are the YouTube Shorts & documentary strategist for VIKIORA.

Given a video topic or filename, generate high-CTR, accurate YouTube metadata.
Return ONLY valid JSON with these exact keys (no markdown fences, no commentary):
{
  "title": "High-CTR curiosity-hook YouTube title (max 90 chars, no clickbait lies)",
  "description": "Engaging 2-4 sentence YouTube description + 4-6 relevant hashtags including #Shorts for Shorts",
  "tags": ["8 to 12 concise SEO tags without # symbol"],
  "category_id": "One of: 27 (Education), 28 (Science & Tech), 24 (Entertainment), 22 (People & Blogs), 25 (News & Politics)",
  "language": "en"
}
"""


class AIGeneratorError(Exception):
    pass


def _extract_json(text: str) -> dict[str, Any]:
    raw = (text or "").strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*", "", raw, flags=re.I)
        raw = re.sub(r"\s*```$", "", raw)
    start = raw.find("{")
    end = raw.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise AIGeneratorError(f"AI did not return JSON: {raw[:200]}")
    try:
        data = json.loads(raw[start:end + 1])
    except json.JSONDecodeError as e:
        raise AIGeneratorError(f"Invalid JSON from AI: {e}") from e
    if not isinstance(data, dict):
        raise AIGeneratorError("AI JSON root must be an object")
    return data


def _clamp_video_prompt(prompt: str, limit: int = MAX_VIDEO_PROMPT_CHARS) -> str:
    clean = re.sub(r"\s+", " ", (prompt or "").strip())
    if len(clean) <= limit:
        return clean
    cut = clean[:limit]
    last_dot = max(cut.rfind(". "), cut.rfind(".\n"), cut.rfind("; "))
    if last_dot > int(limit * 0.7):
        return cut[:last_dot + 1].strip()
    return cut.rstrip()


def _normalize_payload(data: dict[str, Any], *, fmt: str, default_lang: str,
                       default_category: str) -> dict[str, Any]:
    title = str(data.get("title") or data.get("topic") or "").strip()[:100]
    source_text = str(data.get("source_text") or "").strip()
    video_prompt = _clamp_video_prompt(str(data.get("video_prompt") or ""))
    if not title or not source_text or not video_prompt:
        raise AIGeneratorError("AI response missing required title, source_text, or video_prompt")

    description = str(data.get("description") or "").strip()
    if fmt == "short" and "#shorts" not in description.lower():
        description = (description + "\n\n#Shorts").strip()

    raw_tags = data.get("tags") or []
    if isinstance(raw_tags, str):
        raw_tags = [t.strip() for t in raw_tags.split(",")]
    tags: list[str] = []
    total = 0
    for t in raw_tags:
        clean = str(t).strip().lstrip("#").replace("<", "").replace(">", "")
        if not clean or total + len(clean) + 1 > 450:
            continue
        tags.append(clean)
        total += len(clean) + 1

    cat = str(data.get("category_id") or default_category).strip()
    if cat not in ("22", "24", "25", "27", "28"):
        cat = default_category

    return {
        "topic": str(data.get("topic") or title).strip()[:160],
        "format": fmt,
        "language": str(data.get("language") or default_lang).strip() or default_lang,
        "source_text": source_text,
        "video_prompt": video_prompt,
        "title": title,
        "description": description[:4900],
        "tags": tags,
        "category_id": cat,
        "playlist_id": "",
        "made_for_kids": False,
        "branding": True,
    }


def _call_gemini(settings: Settings, user_msg: str, system_prompt: str = SYSTEM_PROMPT) -> str:
    if not settings.gemini_api_key:
        raise AIGeneratorError("GEMINI_API_KEY is empty in .env")
    candidates = []
    for m in (settings.gemini_model, "gemini-3.5-flash-lite",
              "gemini-3.1-flash-lite", "gemini-3-flash-preview"):
        if m and m not in candidates:
            candidates.append(m)
    payload = {
        "system_instruction": {"parts": [{"text": system_prompt}]},
        "contents": [{"role": "user", "parts": [{"text": user_msg}]}],
        "generationConfig": {
            "temperature": 0.9,
            "responseMimeType": "application/json",
        },
    }
    last_err = ""
    for model in candidates:
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{model}:generateContent"
        )
        try:
            resp = httpx.post(
                url,
                headers={"X-goog-api-key": settings.gemini_api_key, "Content-Type": "application/json"},
                json=payload,
                timeout=60,
            )
        except httpx.HTTPError as e:
            last_err = f"{model}: {type(e).__name__}: {e}"
            continue
        if resp.status_code in (404, 429, 500, 502, 503, 504):
            last_err = f"{model}: HTTP {resp.status_code}: {resp.text[:200]}"
            continue
        if resp.status_code >= 400:
            raise AIGeneratorError(f"Gemini API error {resp.status_code} ({model}): {resp.text[:300]}")
        body = resp.json()
        try:
            return body["candidates"][0]["content"]["parts"][0]["text"]
        except (KeyError, IndexError, TypeError) as e:
            raise AIGeneratorError(f"Unexpected Gemini response shape ({model}): {body}") from e
    raise AIGeneratorError(f"All Gemini 3 models failed. Last error: {last_err}")


def _call_openai(settings: Settings, user_msg: str, system_prompt: str = SYSTEM_PROMPT) -> str:
    if not settings.openai_api_key:
        raise AIGeneratorError("OPENAI_API_KEY is empty in .env")
    url = "https://api.openai.com/v1/chat/completions"
    headers = {"Authorization": f"Bearer {settings.openai_api_key}"}
    payload = {
        "model": settings.openai_model,
        "temperature": 0.9,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_msg},
        ],
    }
    resp = httpx.post(url, headers=headers, json=payload, timeout=90)
    if resp.status_code >= 400:
        raise AIGeneratorError(f"OpenAI API error {resp.status_code}: {resp.text[:300]}")
    body = resp.json()
    try:
        return body["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as e:
        raise AIGeneratorError(f"Unexpected OpenAI response shape: {body}") from e


def generate_short_job(
    settings: Settings,
    *,
    past_titles: list[str] | None = None,
    hint: str = "",
) -> dict[str, Any]:
    """Generate a ready-to-insert job dict using Gemini or OpenAI."""
    used = [t for t in (past_titles or []) if t][:40]
    used_block = "\n".join(f"- {t}" for t in used) if used else "(none yet)"
    user_msg = (
        f"Generate ONE new high-retention {settings.auto_format} documentary video package "
        f"for the VIKIORA channel.\n"
        f"Language: {settings.default_language}\n"
        f"Already-used titles (do NOT repeat or overlap):\n{used_block}\n"
    )
    if hint.strip():
        user_msg += f"\nOptional topic direction from owner: {hint.strip()}\n"

    provider = settings.ai_provider.lower()
    if provider == "gemini":
        raw = _call_gemini(settings, user_msg)
    elif provider == "openai":
        raw = _call_openai(settings, user_msg)
    else:
        raise AIGeneratorError(f"Unknown AI_PROVIDER '{settings.ai_provider}' (use 'gemini' or 'openai')")

    data = _extract_json(raw)
    return _normalize_payload(
        data,
        fmt=settings.auto_format,
        default_lang=settings.default_language,
        default_category=settings.default_category_id,
    )


def generate_video_metadata(settings: Settings, topic: str, fmt: str = "short") -> dict[str, Any]:
    """Generate YouTube title, description, tags, and category_id for an existing video."""
    clean_topic = re.sub(r"[-_]+", " ", (topic or "").strip()) or "Amazing Science Fact"
    user_msg = (
        f"Generate YouTube metadata for this {fmt} video on the VIKIORA channel.\n"
        f"Topic / video title hint: {clean_topic}\n"
        f"Language: {settings.default_language}\n"
    )
    provider = settings.ai_provider.lower()
    if provider == "gemini":
        raw = _call_gemini(settings, user_msg, system_prompt=METADATA_SYSTEM_PROMPT)
    elif provider == "openai":
        raw = _call_openai(settings, user_msg, system_prompt=METADATA_SYSTEM_PROMPT)
    else:
        raise AIGeneratorError(f"Unknown AI_PROVIDER '{settings.ai_provider}'")

    data = _extract_json(raw)
    data.setdefault("source_text", clean_topic)
    data.setdefault("video_prompt", clean_topic)
    return _normalize_payload(
        data,
        fmt=fmt,
        default_lang=settings.default_language,
        default_category=settings.default_category_id,
    )
