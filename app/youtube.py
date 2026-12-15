"""YouTube Data API v3 upload. Uploads are ALWAYS private - fixed here, not configurable."""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Callable

from .config import Settings

SCOPES = ["https://www.googleapis.com/auth/youtube"]  # covers upload, thumbnails, playlists
PRIVACY = "private"  # never changed by settings, env or dashboard


class YouTubeError(Exception):
    pass


class YouTubeAuthNeeded(YouTubeError):
    """No valid token. Run: python run.py youtube-auth"""


class YouTubeQuotaExceeded(YouTubeError):
    """Daily API quota used up. Try again after the quota resets."""


def _client_config(settings: Settings) -> dict:
    if not settings.youtube_client_id or not settings.youtube_client_secret:
        raise YouTubeAuthNeeded("YOUTUBE_CLIENT_ID / YOUTUBE_CLIENT_SECRET are empty in .env")
    return {"installed": {
        "client_id": settings.youtube_client_id,
        "client_secret": settings.youtube_client_secret,
        "auth_uri": "https://accounts.google.com/o/oauth2/auth",
        "token_uri": "https://oauth2.googleapis.com/token",
        "redirect_uris": ["http://localhost"],
    }}


def build_body(job: dict[str, Any], *, shorts_hashtag: bool) -> dict:
    """Build the videos.insert request body from a job row (as dict)."""
    tags = job["tags"] if isinstance(job["tags"], list) else json.loads(job["tags"] or "[]")
    # YouTube limits: title 100 chars, description 5000 bytes, tags 500 chars total
    title = job["title"].strip()[:100]
    description = (job["description"] or "").strip()
    if job["format"] == "short" and shorts_hashtag and "#shorts" not in description.lower():
        description = (description + "\n\n#Shorts").strip()
    description = description[:4900]
    clean_tags: list[str] = []
    total = 0
    for t in tags:
        t = str(t).strip().replace("<", "").replace(">", "")
        if not t or total + len(t) + 1 > 480:
            continue
        clean_tags.append(t)
        total += len(t) + 1
    snippet: dict[str, Any] = {
        "title": title, "description": description,
        "categoryId": str(job["category_id"] or "22"),
    }
    if clean_tags:  # the API rejects an empty tags value
        snippet["tags"] = clean_tags
    if job.get("language"):
        snippet["defaultLanguage"] = job["language"]
        snippet["defaultAudioLanguage"] = job["language"]
    return {
        "snippet": snippet,
        "status": {
            "privacyStatus": PRIVACY,
            "selfDeclaredMadeForKids": bool(job["made_for_kids"]),
            "embeddable": True,
        },
    }


class YouTubeUploader:
    def __init__(self, settings: Settings, channel_token_file: str):
        self.settings = settings
        self.token_path = settings.tokens_dir / channel_token_file

    # ------------------------------------------------------------------ auth
    def authorize_interactive(self) -> None:
        """One-time browser sign-in as the YouTube channel owner."""
        from google_auth_oauthlib.flow import InstalledAppFlow
        flow = InstalledAppFlow.from_client_config(_client_config(self.settings), SCOPES)
        creds = flow.run_local_server(port=0, prompt="consent",
                                      authorization_prompt_message="Opening browser for YouTube sign-in...")
        self.token_path.parent.mkdir(parents=True, exist_ok=True)
        self.token_path.write_text(creds.to_json(), encoding="utf-8")

    def _service(self):
        from google.auth.exceptions import RefreshError
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build
        if not self.token_path.exists():
            raise YouTubeAuthNeeded("YouTube is not authorised yet. Run: python run.py youtube-auth")
        creds = Credentials.from_authorized_user_file(str(self.token_path), SCOPES)
        if not creds.valid:
            try:
                creds.refresh(Request())
            except RefreshError as e:
                raise YouTubeAuthNeeded(
                    "YouTube authorisation expired or was revoked. Run: python run.py youtube-auth") from e
            self.token_path.write_text(creds.to_json(), encoding="utf-8")
        return build("youtube", "v3", credentials=creds, cache_discovery=False)

    # --------------------------------------------------------------- helpers
    @staticmethod
    def _reason(err) -> str:
        try:
            return json.loads(err.content.decode("utf-8"))["error"]["errors"][0]["reason"]
        except Exception:
            return ""

    def find_existing_upload(self, title: str, limit: int = 15) -> dict | None:
        """Look at the channel's most recent uploads (cheap, 1-2 quota units) to avoid
        uploading the same video twice after an interrupted upload."""
        from googleapiclient.errors import HttpError
        yt = self._service()
        try:
            ch = yt.channels().list(part="contentDetails", mine=True).execute()
            uploads = ch["items"][0]["contentDetails"]["relatedPlaylists"]["uploads"]
            items = yt.playlistItems().list(part="snippet", playlistId=uploads,
                                            maxResults=limit).execute().get("items", [])
        except HttpError as e:
            raise YouTubeError(f"could not list recent uploads: {e}") from e
        for it in items:
            if it["snippet"]["title"].strip() == title.strip()[:100]:
                return {"id": it["snippet"]["resourceId"]["videoId"]}
        return None

    # ---------------------------------------------------------------- upload
    def upload(self, *, video_path: Path, job: dict[str, Any],
               progress: Callable[[int], None] | None = None) -> str:
        from googleapiclient.errors import HttpError
        from googleapiclient.http import MediaFileUpload
        yt = self._service()
        body = build_body(job, shorts_hashtag=self.settings.shorts_hashtag)
        assert body["status"]["privacyStatus"] == "private"
        media = MediaFileUpload(str(video_path), chunksize=8 * 1024 * 1024, resumable=True,
                                mimetype="video/mp4")
        request = yt.videos().insert(part="snippet,status", body=body, media_body=media)
        response = None
        retries = 0
        while response is None:
            try:
                status, response = request.next_chunk()
                if status and progress:
                    progress(int(status.progress() * 100))
                retries = 0
            except HttpError as e:
                reason = self._reason(e)
                if reason in ("quotaExceeded", "dailyLimitExceeded", "rateLimitExceeded"):
                    raise YouTubeQuotaExceeded(f"YouTube API quota exceeded ({reason})") from e
                if e.resp.status in (500, 502, 503, 504) and retries < 5:
                    retries += 1
                    time.sleep(2 ** retries)
                    continue
                if e.resp.status in (401, 403) and reason in ("authError", "forbidden",
                                                              "insufficientPermissions"):
                    raise YouTubeAuthNeeded(f"YouTube rejected the credentials ({reason})") from e
                raise YouTubeError(f"upload failed: {e}") from e
            except (ConnectionError, TimeoutError, OSError) as e:
                if retries < 5:
                    retries += 1
                    time.sleep(2 ** retries)
                    continue
                raise YouTubeError(f"network error during upload: {e}") from e
        video_id = response.get("id")
        if not video_id:
            raise YouTubeError(f"upload finished but no video id returned: {response}")
        return video_id

    def set_thumbnail(self, video_id: str, thumb_path: Path) -> None:
        from googleapiclient.http import MediaFileUpload
        yt = self._service()
        yt.thumbnails().set(videoId=video_id,
                            media_body=MediaFileUpload(str(thumb_path), mimetype="image/jpeg")).execute()

    def add_to_playlist(self, video_id: str, playlist_id: str) -> None:
        yt = self._service()
        yt.playlistItems().insert(part="snippet", body={"snippet": {
            "playlistId": playlist_id,
            "resourceId": {"kind": "youtube#video", "videoId": video_id},
        }}).execute()
