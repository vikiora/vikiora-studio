"""Settings loaded from environment variables (.env)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping

VALID_FORMATS = ("short", "explainer", "brief", "cinematic")
BASE_DIR = Path(__file__).resolve().parent.parent


def _int(env: Mapping[str, str], key: str, default: int) -> int:
    raw = (env.get(key) or "").strip()
    return int(raw) if raw else default


def _float(env: Mapping[str, str], key: str, default: float) -> float:
    raw = (env.get(key) or "").strip()
    return float(raw) if raw else default


def _bool(env: Mapping[str, str], key: str, default: bool) -> bool:
    raw = (env.get(key) or "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


def _str(env: Mapping[str, str], key: str, default: str = "") -> str:
    raw = env.get(key)
    return raw.strip() if raw is not None and raw.strip() else default


@dataclass(frozen=True)
class AccountCfg:
    name: str
    profile: str
    formats: tuple[str, ...]
    daily_limit: int
    active: bool
    email: str = ""


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    ffmpeg: str
    ffprobe: str
    notebooklm_bin: str
    accounts: tuple[AccountCfg, ...]
    max_concurrent_per_account: int
    daily_target: int
    poll_interval: int
    generation_check_interval: int
    generation_alert_hours: float
    max_attempts: int
    trim_end_seconds: float
    remove_watermark: bool
    logo_path: str
    logo_position: str
    logo_width_fraction: float
    logo_opacity: float
    logo_margin_fraction: float
    channel_key: str
    channel_name: str
    shorts_hashtag: bool
    default_category_id: str
    default_language: str
    youtube_client_id: str
    youtube_client_secret: str
    dashboard_host: str
    dashboard_port: int
    dashboard_password: str
    auto_enabled: bool = False
    auto_schedule_times: tuple[str, ...] = ("08:00", "20:00")
    auto_format: str = "short"
    ai_provider: str = "gemini"
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash-lite"
    openai_api_key: str = ""
    openai_model: str = "gpt-4o-mini"
    cloud_url: str = ""
    cloud_sync_token: str = ""
    auto_upload_private: bool = False
    shorts_dir: Path | None = None
    secrets: tuple[str, ...] = field(default=(), repr=False)

    # ---- derived paths ----
    @property
    def db_path(self) -> Path:
        return self.data_dir / "vikiora.db"

    @property
    def incoming_dir(self) -> Path:
        return self.data_dir / "incoming"

    @property
    def processed_dir(self) -> Path:
        return self.data_dir / "processed"

    @property
    def thumbs_dir(self) -> Path:
        return self.data_dir / "thumbnails"

    @property
    def work_dir(self) -> Path:
        return self.data_dir / "work"

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def tokens_dir(self) -> Path:
        return self.data_dir / "tokens"

    @property
    def shorts_raw_dir(self) -> Path | None:
        return self.shorts_dir / "raw" if self.shorts_dir else None

    @property
    def shorts_direct_dir(self) -> Path | None:
        return self.shorts_dir / "direct" if self.shorts_dir else None

    @property
    def shorts_ready_dir(self) -> Path | None:
        return self.shorts_dir / "ready-to-upload" if self.shorts_dir else None

    @property
    def shorts_uploaded_dir(self) -> Path | None:
        return self.shorts_dir / "uploaded" if self.shorts_dir else None

    def ensure_dirs(self) -> None:
        for d in (self.data_dir, self.incoming_dir, self.processed_dir,
                  self.thumbs_dir, self.work_dir, self.logs_dir, self.tokens_dir):
            d.mkdir(parents=True, exist_ok=True)
        for d in (self.shorts_raw_dir, self.shorts_direct_dir,
                  self.shorts_ready_dir, self.shorts_uploaded_dir):
            if d is not None:
                d.mkdir(parents=True, exist_ok=True)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Settings":
        env = os.environ if env is None else env

        data_dir = Path(_str(env, "DATA_DIR", "./storage"))
        if not data_dir.is_absolute():
            data_dir = (BASE_DIR / data_dir).resolve()

        logo_raw = _str(env, "LOGO_PATH")
        if logo_raw and not Path(logo_raw).is_absolute():
            logo_raw = str((BASE_DIR / logo_raw).resolve())

        shorts_raw = _str(env, "SHORTS_DIR", "../vikiora-shorts")
        if shorts_raw.lower() in ("none", "off", "false", "-"):
            shorts_dir = None
        else:
            shorts_dir = Path(shorts_raw)
            if not shorts_dir.is_absolute():
                shorts_dir = (BASE_DIR / shorts_dir).resolve()

        accounts: list[AccountCfg] = []
        for i in range(1, 10):
            profile = _str(env, f"ACCOUNT_{i}_PROFILE")
            if not profile:
                continue
            formats = tuple(
                f.strip().lower()
                for f in _str(env, f"ACCOUNT_{i}_FORMATS", "short").split(",")
                if f.strip()
            )
            bad = [f for f in formats if f not in VALID_FORMATS]
            if bad:
                raise ValueError(
                    f"ACCOUNT_{i}_FORMATS has unknown format(s) {bad}; "
                    f"valid: {', '.join(VALID_FORMATS)}"
                )
            accounts.append(AccountCfg(
                name=_str(env, f"ACCOUNT_{i}_NAME", f"account{i}"),
                profile=profile,
                formats=formats,
                daily_limit=_int(env, f"ACCOUNT_{i}_DAILY_LIMIT", 3),
                active=_bool(env, f"ACCOUNT_{i}_ACTIVE", True),
                email=_str(env, f"ACCOUNT_{i}_EMAIL"),
            ))

        secrets = tuple(
            s for s in (
                _str(env, "YOUTUBE_CLIENT_SECRET"),
                _str(env, "DASHBOARD_PASSWORD"),
                _str(env, "GEMINI_API_KEY"),
                _str(env, "OPENAI_API_KEY"),
                _str(env, "CLOUD_SYNC_TOKEN"),
            ) if s
        )
        auto_times = tuple(
            t.strip() for t in _str(env, "AUTO_SCHEDULE_TIMES", "08:00,20:00").split(",")
            if t.strip()
        )
        auto_format = _str(env, "AUTO_FORMAT", "short").lower()
        if auto_format not in VALID_FORMATS:
            auto_format = "short"

        return cls(
            data_dir=data_dir,
            ffmpeg=_str(env, "FFMPEG_PATH", "ffmpeg"),
            ffprobe=_str(env, "FFPROBE_PATH", "ffprobe"),
            notebooklm_bin=_str(env, "NOTEBOOKLM_BIN", "notebooklm"),
            accounts=tuple(accounts),
            max_concurrent_per_account=max(1, _int(env, "MAX_CONCURRENT_PER_ACCOUNT", 1)),
            daily_target=_int(env, "DAILY_TARGET", 2),
            poll_interval=max(5, _int(env, "POLL_INTERVAL_SECONDS", 60)),
            generation_check_interval=max(10, _int(env, "GENERATION_CHECK_INTERVAL_SECONDS", 300)),
            generation_alert_hours=_float(env, "GENERATION_ALERT_HOURS", 3.0),
            max_attempts=max(1, _int(env, "MAX_ATTEMPTS", 3)),
            trim_end_seconds=max(0.0, _float(env, "TRIM_END_SECONDS", 0.0)),
            remove_watermark=_bool(env, "REMOVE_WATERMARK", True),
            logo_path=logo_raw,
            logo_position=_str(env, "LOGO_POSITION", "top-left").lower(),
            logo_width_fraction=_float(env, "LOGO_WIDTH_FRACTION", 0.12),
            logo_opacity=_float(env, "LOGO_OPACITY", 0.9),
            logo_margin_fraction=_float(env, "LOGO_MARGIN_FRACTION", 0.04),
            channel_key=_str(env, "CHANNEL_KEY", "vikiora").lower(),
            channel_name=_str(env, "CHANNEL_NAME", "VIKIORA"),
            shorts_hashtag=_bool(env, "SHORTS_HASHTAG", True),
            default_category_id=_str(env, "DEFAULT_CATEGORY_ID", "22"),
            default_language=_str(env, "DEFAULT_LANGUAGE", "en"),
            youtube_client_id=_str(env, "YOUTUBE_CLIENT_ID"),
            youtube_client_secret=_str(env, "YOUTUBE_CLIENT_SECRET"),
            dashboard_host=_str(env, "DASHBOARD_HOST", "127.0.0.1"),
            dashboard_port=_int(env, "DASHBOARD_PORT", 8000),
            dashboard_password=_str(env, "DASHBOARD_PASSWORD"),
            auto_enabled=_bool(env, "AUTO_ENABLED", False),
            auto_schedule_times=auto_times,
            auto_format=auto_format,
            ai_provider=_str(env, "AI_PROVIDER", "gemini").lower(),
            gemini_api_key=_str(env, "GEMINI_API_KEY"),
            gemini_model=_str(env, "GEMINI_MODEL", "gemini-3.5-flash-lite"),
            openai_api_key=_str(env, "OPENAI_API_KEY"),
            openai_model=_str(env, "OPENAI_MODEL", "gpt-4o-mini"),
            cloud_url=_str(env, "CLOUD_URL").rstrip("/"),
            cloud_sync_token=_str(env, "CLOUD_SYNC_TOKEN"),
            auto_upload_private=_bool(env, "AUTO_UPLOAD_PRIVATE", False),
            shorts_dir=shorts_dir,
            secrets=secrets,
        )
