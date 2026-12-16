"""Sync jobs between the Cloudflare Control Plane (studio.vikiora.com) and the local worker."""
from __future__ import annotations

import base64
import json
import logging
from typing import Any

import httpx

from . import states as S

log = logging.getLogger("vikiora.cloud_sync")

CLOUD_STATE_MAP = {
    S.DRAFT: "QUEUED",
    S.QUEUED: "QUEUED",
    S.STARTING: "GENERATING",
    S.GENERATING: "GENERATING",
    S.DOWNLOADING: "GENERATING",
    S.PROCESSING: "PROCESSING",
    S.REVIEW: "REVIEW",
    S.UPLOAD_QUEUED: "PROCESSING",
    S.UPLOADING: "PROCESSING",
    S.UPLOADED: "UPLOADED",
    S.NEEDS_ATTENTION: "NEEDS_ATTENTION",
    S.FAILED: "FAILED",
    S.REJECTED: "FAILED",
}


def auth_headers(sync_token: str = "", dashboard_password: str = "") -> dict[str, str]:
    if sync_token:
        return {"Authorization": f"Bearer {sync_token}"}
    if dashboard_password:
        raw = base64.b64encode(f"admin:{dashboard_password}".encode("utf-8")).decode("ascii")
        return {"Authorization": f"Basic {raw}"}
    return {}


def fetch_next_job(
    cloud_url: str,
    sync_token: str = "",
    dashboard_password: str = "",
    timeout: float = 15.0,
) -> dict[str, Any] | None:
    if not cloud_url:
        return None
    url = f"{cloud_url.rstrip('/')}/api/jobs/next"
    try:
        resp = httpx.get(url, headers=auth_headers(sync_token, dashboard_password), timeout=timeout)
        resp.raise_for_status()
        data = resp.json()
        return data.get("job")
    except Exception as e:
        log.warning("Cloud sync fetch failed (%s): %s", url, e)
        return None


def push_status(
    cloud_url: str,
    cloud_job_id: int,
    local_state: str,
    youtube_url: str | None = None,
    error: str | None = None,
    sync_token: str = "",
    dashboard_password: str = "",
    timeout: float = 15.0,
    cloud_state_override: str | None = None,
) -> bool:
    if not cloud_url or not cloud_job_id:
        return False
    url = f"{cloud_url.rstrip('/')}/api/jobs/{cloud_job_id}/status"
    cloud_state = cloud_state_override or CLOUD_STATE_MAP.get(local_state, "QUEUED")
    payload: dict[str, Any] = {
        "state": cloud_state,
        "youtube_url": youtube_url,
        "error": error[:1000] if error else None,
    }
    try:
        resp = httpx.post(
            url,
            headers={**auth_headers(sync_token, dashboard_password), "Content-Type": "application/json"},
            json=payload,
            timeout=timeout,
        )
        resp.raise_for_status()
        return True
    except Exception as e:
        log.warning("Cloud sync status update failed for cloud job #%s: %s", cloud_job_id, e)
        return False


def cloud_job_to_local_payload(job: dict[str, Any]) -> dict[str, Any]:
    tags = job.get("tags", "[]")
    if isinstance(tags, str):
        try:
            tags = json.loads(tags)
        except ValueError:
            tags = [t.strip() for t in tags.split(",") if t.strip()]
    return {
        "topic": job.get("topic") or job.get("title") or "Untitled",
        "title": job.get("title") or "Untitled",
        "format": job.get("format") or "short",
        "language": job.get("language") or "en",
        "source_text": job.get("source_text") or "",
        "video_prompt": job.get("video_prompt") or "",
        "description": job.get("description") or "",
        "tags": tags,
        "category_id": str(job.get("category_id") or "27"),
        "cloud_job_id": int(job["id"]),
    }
