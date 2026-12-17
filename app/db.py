"""SQLite storage: channels, accounts, jobs, events, generation log, worker lock."""
from __future__ import annotations

import contextlib
import json
import os
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterator

from . import states as S
from .config import Settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS channels (
    id INTEGER PRIMARY KEY,
    key TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    token_file TEXT NOT NULL,
    logo_path TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    profile TEXT NOT NULL,
    formats TEXT NOT NULL,
    daily_limit INTEGER NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    login_status TEXT NOT NULL DEFAULT 'unknown',   -- unknown | ok | login_required
    cooldown_until TEXT,                            -- set when a limit was hit
    last_success_at TEXT,
    last_error TEXT,
    last_error_at TEXT,
    notes TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY,
    channel_id INTEGER NOT NULL REFERENCES channels(id),
    state TEXT NOT NULL,
    resume_state TEXT,                 -- where to continue after NEEDS_ATTENTION
    priority INTEGER NOT NULL DEFAULT 0,

    -- what to make
    topic TEXT NOT NULL,
    format TEXT NOT NULL,              -- short | explainer | brief | cinematic
    language TEXT NOT NULL DEFAULT 'en',
    source_text TEXT NOT NULL,         -- research document -> NotebookLM source
    video_prompt TEXT NOT NULL,        -- NotebookLM video instructions
    branding INTEGER NOT NULL DEFAULT 1,

    -- YouTube metadata
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    tags TEXT NOT NULL DEFAULT '[]',   -- JSON list
    category_id TEXT NOT NULL DEFAULT '22',
    playlist_id TEXT NOT NULL DEFAULT '',
    made_for_kids INTEGER NOT NULL DEFAULT 0,

    -- NotebookLM checkpoints (saved the moment each step succeeds)
    account_id INTEGER REFERENCES accounts(id),
    notebook_id TEXT,
    source_added INTEGER NOT NULL DEFAULT 0,
    task_id TEXT,
    generation_started_at TEXT,

    -- files
    raw_path TEXT,
    processed_path TEXT,
    thumbnail_path TEXT,
    video_info TEXT,                   -- JSON from ffprobe

    -- YouTube result
    youtube_video_id TEXT,
    youtube_url TEXT,
    thumbnail_uploaded INTEGER NOT NULL DEFAULT 0,
    playlist_added INTEGER NOT NULL DEFAULT 0,
    check_existing_upload INTEGER NOT NULL DEFAULT 0,  -- look on YouTube before re-uploading

    -- safety / retry bookkeeping
    inflight TEXT,                     -- non-NULL while a non-repeatable step is running
    attempts INTEGER NOT NULL DEFAULT 0,
    next_check_at TEXT,
    error TEXT,
    cloud_job_id INTEGER,

    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_jobs_state ON jobs(state);

CREATE TABLE IF NOT EXISTS job_events (
    id INTEGER PRIMARY KEY,
    job_id INTEGER NOT NULL REFERENCES jobs(id),
    ts TEXT NOT NULL,
    from_state TEXT,
    to_state TEXT,
    message TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_job ON job_events(job_id);

-- one row per generation we START (used for daily limits and the daily target)
CREATE TABLE IF NOT EXISTS generations (
    id INTEGER PRIMARY KEY,
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    job_id INTEGER NOT NULL REFERENCES jobs(id),
    day TEXT NOT NULL,
    started_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_gen_day ON generations(day, account_id);

CREATE TABLE IF NOT EXISTS worker_lock (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    owner TEXT NOT NULL,
    heartbeat TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS auto_runs (
    slot_key TEXT PRIMARY KEY,
    job_id INTEGER,
    ran_at TEXT NOT NULL
);
"""

JOB_FIELDS = {
    "channel_id", "state", "resume_state", "priority", "topic", "format", "language",
    "source_text", "video_prompt", "branding", "title", "description", "tags",
    "category_id", "playlist_id", "made_for_kids", "account_id", "notebook_id",
    "source_added", "task_id", "generation_started_at", "raw_path", "processed_path",
    "thumbnail_path", "video_info", "youtube_video_id", "youtube_url",
    "thumbnail_uploaded", "playlist_added", "check_existing_upload", "inflight", "attempts", "next_check_at", "error", "cloud_job_id",
}


def now() -> datetime:
    return datetime.now().astimezone()


def now_iso() -> str:
    return now().isoformat(timespec="seconds")


def today() -> str:
    return datetime.now().date().isoformat()


class DB:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    @contextlib.contextmanager
    def conn(self) -> Iterator[sqlite3.Connection]:
        c = sqlite3.connect(self.path, timeout=30)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA foreign_keys = ON")
        c.execute("PRAGMA journal_mode = WAL")
        c.execute("PRAGMA busy_timeout = 30000")
        try:
            yield c
            c.commit()
        except Exception:
            c.rollback()
            raise
        finally:
            c.close()

    # ------------------------------------------------------------------ setup
    def init(self, settings: Settings) -> None:
        with self.conn() as c:
            c.executescript(SCHEMA)
            cols = {r[1] for r in c.execute("PRAGMA table_info(jobs)").fetchall()}
            if "cloud_job_id" not in cols:
                c.execute("ALTER TABLE jobs ADD COLUMN cloud_job_id INTEGER")
            acols = {r[1] for r in c.execute("PRAGMA table_info(accounts)").fetchall()}
            if "email" not in acols:
                c.execute("ALTER TABLE accounts ADD COLUMN email TEXT DEFAULT ''")
            c.execute(
                "INSERT INTO channels(key,name,token_file,logo_path,created_at) VALUES(?,?,?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET name=excluded.name, logo_path=excluded.logo_path",
                (settings.channel_key, settings.channel_name,
                 f"youtube_{settings.channel_key}.json", settings.logo_path, now_iso()),
            )
            for a in settings.accounts:
                c.execute(
                    "INSERT INTO accounts(name,profile,formats,daily_limit,active,email) VALUES(?,?,?,?,?,?) "
                    "ON CONFLICT(name) DO UPDATE SET profile=excluded.profile, "
                    "formats=excluded.formats, daily_limit=excluded.daily_limit, active=excluded.active, "
                    "email=excluded.email",
                    (a.name, a.profile, ",".join(a.formats), a.daily_limit, int(a.active), a.email),
                )

    # ---------------------------------------------------------------- channels
    def get_channel(self, key: str) -> sqlite3.Row:
        with self.conn() as c:
            row = c.execute("SELECT * FROM channels WHERE key=?", (key,)).fetchone()
        if row is None:
            raise KeyError(f"Unknown channel '{key}'. Run: python run.py init")
        return row

    # ------------------------------------------------------------------ jobs
    def create_job(self, channel_key: str, data: dict[str, Any], settings: Settings,
                   start_now: bool = False) -> int:
        channel = self.get_channel(channel_key)
        fmt = str(data.get("format", "short")).lower()
        from .config import VALID_FORMATS
        if fmt not in VALID_FORMATS:
            raise ValueError(f"format must be one of {VALID_FORMATS}")
        for req in ("title", "source_text", "video_prompt"):
            if not str(data.get(req, "")).strip():
                raise ValueError(f"'{req}' is required")
        tags = data.get("tags", [])
        if isinstance(tags, str):
            tags = [t.strip() for t in tags.split(",") if t.strip()]
        ts = now_iso()
        state = S.QUEUED if start_now else S.DRAFT
        with self.conn() as c:
            cur = c.execute(
                """INSERT INTO jobs(channel_id,state,priority,topic,format,language,source_text,
                   video_prompt,branding,title,description,tags,category_id,playlist_id,
                   made_for_kids,cloud_job_id,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (channel["id"], state, int(data.get("priority", 0)),
                 str(data.get("topic") or data["title"]).strip(), fmt,
                 str(data.get("language") or settings.default_language),
                 str(data["source_text"]), str(data["video_prompt"]),
                 int(bool(data.get("branding", True))),
                 str(data["title"]).strip(), str(data.get("description", "")),
                 json.dumps(tags, ensure_ascii=False),
                 str(data.get("category_id") or settings.default_category_id),
                 str(data.get("playlist_id", "")),
                 int(bool(data.get("made_for_kids", False))),
                 data.get("cloud_job_id"), ts, ts),
            )
            job_id = cur.lastrowid
            c.execute(
                "INSERT INTO job_events(job_id,ts,from_state,to_state,message) VALUES(?,?,?,?,?)",
                (job_id, ts, None, state, "job created"),
            )
        return job_id

    def get_job(self, job_id: int) -> sqlite3.Row:
        with self.conn() as c:
            row = c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row is None:
            raise KeyError(f"job {job_id} not found")
        return row

    def get_job_by_cloud_id(self, cloud_job_id: int) -> sqlite3.Row | None:
        with self.conn() as c:
            return c.execute("SELECT * FROM jobs WHERE cloud_job_id=?", (cloud_job_id,)).fetchone()

    def list_jobs(self, states: tuple[str, ...] | list[str] | None = None,
                  order: str = "priority DESC, id ASC") -> list[sqlite3.Row]:
        sql = "SELECT * FROM jobs"
        args: list[Any] = []
        if states:
            sql += " WHERE state IN (%s)" % ",".join("?" * len(states))
            args = list(states)
        sql += f" ORDER BY {order}"
        with self.conn() as c:
            return c.execute(sql, args).fetchall()

    def update_job(self, job_id: int, **fields: Any) -> None:
        if not fields:
            return
        bad = set(fields) - JOB_FIELDS
        if bad:
            raise ValueError(f"unknown job fields {bad}")
        fields["updated_at"] = now_iso()
        sets = ",".join(f"{k}=?" for k in fields)
        with self.conn() as c:
            c.execute(f"UPDATE jobs SET {sets} WHERE id=?", (*fields.values(), job_id))

    def set_state(self, job_id: int, new_state: str, message: str = "", **fields: Any) -> None:
        """Change state and write a history row in one transaction."""
        fields["state"] = new_state
        fields["updated_at"] = now_iso()
        bad = set(fields) - JOB_FIELDS - {"updated_at"}
        if bad:
            raise ValueError(f"unknown job fields {bad}")
        sets = ",".join(f"{k}=?" for k in fields)
        with self.conn() as c:
            old = c.execute("SELECT state FROM jobs WHERE id=?", (job_id,)).fetchone()
            c.execute(f"UPDATE jobs SET {sets} WHERE id=?", (*fields.values(), job_id))
            c.execute(
                "INSERT INTO job_events(job_id,ts,from_state,to_state,message) VALUES(?,?,?,?,?)",
                (job_id, now_iso(), old["state"] if old else None, new_state, message[:2000]),
            )

    def add_event(self, job_id: int, message: str) -> None:
        with self.conn() as c:
            st = c.execute("SELECT state FROM jobs WHERE id=?", (job_id,)).fetchone()
            c.execute(
                "INSERT INTO job_events(job_id,ts,from_state,to_state,message) VALUES(?,?,?,?,?)",
                (job_id, now_iso(), st["state"] if st else None, st["state"] if st else None,
                 message[:2000]),
            )

    def events(self, job_id: int) -> list[sqlite3.Row]:
        with self.conn() as c:
            return c.execute("SELECT * FROM job_events WHERE job_id=? ORDER BY id DESC",
                             (job_id,)).fetchall()

    def counts_by_state(self) -> dict[str, int]:
        with self.conn() as c:
            rows = c.execute("SELECT state, COUNT(*) n FROM jobs GROUP BY state").fetchall()
        return {r["state"]: r["n"] for r in rows}

    # -------------------------------------------------------------- accounts
    def accounts(self) -> list[sqlite3.Row]:
        with self.conn() as c:
            return c.execute("SELECT * FROM accounts ORDER BY id").fetchall()

    def get_account(self, account_id: int) -> sqlite3.Row:
        with self.conn() as c:
            return c.execute("SELECT * FROM accounts WHERE id=?", (account_id,)).fetchone()

    def update_account(self, account_id: int, **fields: Any) -> None:
        allowed = {"login_status", "cooldown_until", "last_success_at", "last_error",
                   "last_error_at", "notes", "active"}
        bad = set(fields) - allowed
        if bad:
            raise ValueError(f"unknown account fields {bad}")
        sets = ",".join(f"{k}=?" for k in fields)
        with self.conn() as c:
            c.execute(f"UPDATE accounts SET {sets} WHERE id=?", (*fields.values(), account_id))

    def usage_today(self, account_id: int) -> int:
        with self.conn() as c:
            return c.execute("SELECT COUNT(*) FROM generations WHERE account_id=? AND day=?",
                             (account_id, today())).fetchone()[0]

    def started_today(self) -> int:
        with self.conn() as c:
            return c.execute("SELECT COUNT(*) FROM generations WHERE day=?",
                             (today(),)).fetchone()[0]

    def record_generation(self, account_id: int, job_id: int) -> None:
        with self.conn() as c:
            c.execute("INSERT INTO generations(account_id,job_id,day,started_at) VALUES(?,?,?,?)",
                      (account_id, job_id, today(), now_iso()))

    def busy_count(self, account_id: int) -> int:
        marks = ",".join("?" * len(S.ACCOUNT_BUSY_STATES))
        with self.conn() as c:
            return c.execute(
                f"SELECT COUNT(*) FROM jobs WHERE account_id=? AND state IN ({marks})",
                (account_id, *S.ACCOUNT_BUSY_STATES)).fetchone()[0]

    # ----------------------------------------------------------- worker lock
    def acquire_worker_lock(self, owner: str, stale_seconds: int) -> bool:
        """Only one worker may run. A lock with an old heartbeat is taken over."""
        with self.conn() as c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute("SELECT * FROM worker_lock WHERE id=1").fetchone()
            ts = now()
            if row is not None and row["owner"] != owner:
                age = (ts - datetime.fromisoformat(row["heartbeat"])).total_seconds()
                if age < stale_seconds:
                    return False
            c.execute(
                "INSERT INTO worker_lock(id,owner,heartbeat) VALUES(1,?,?) "
                "ON CONFLICT(id) DO UPDATE SET owner=excluded.owner, heartbeat=excluded.heartbeat",
                (owner, ts.isoformat(timespec="seconds")))
            return True

    def release_worker_lock(self, owner: str) -> None:
        with self.conn() as c:
            c.execute("DELETE FROM worker_lock WHERE id=1 AND owner=?", (owner,))

    # --------------------------------------------------------- auto schedule
    def has_auto_run(self, slot_key: str) -> bool:
        with self.conn() as c:
            return c.execute("SELECT 1 FROM auto_runs WHERE slot_key=?",
                             (slot_key,)).fetchone() is not None

    def record_auto_run(self, slot_key: str, job_id: int | None) -> None:
        with self.conn() as c:
            c.execute(
                "INSERT OR REPLACE INTO auto_runs(slot_key,job_id,ran_at) VALUES(?,?,?)",
                (slot_key, job_id, now_iso()),
            )

    def past_titles(self, limit: int = 50) -> list[str]:
        with self.conn() as c:
            rows = c.execute(
                "SELECT title FROM jobs ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
            return [r["title"] for r in rows]

    def get_job_by_media_path(self, path: str):
        with self.conn() as c:
            return c.execute(
                "SELECT * FROM jobs WHERE raw_path=? OR processed_path=? LIMIT 1",
                (path, path),
            ).fetchone()


def worker_owner_id() -> str:
    return f"{os.uname().nodename if hasattr(os, 'uname') else os.environ.get('COMPUTERNAME', 'pc')}:{os.getpid()}"


def tomorrow_iso() -> str:
    t = now() + timedelta(days=1)
    return t.replace(hour=0, minute=5, second=0, microsecond=0).isoformat(timespec="seconds")
