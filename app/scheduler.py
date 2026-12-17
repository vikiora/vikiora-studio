"""The worker: picks jobs, drives each one step by step, and never repeats a step
that may already have succeeded.

Safety rules used everywhere in this file
-----------------------------------------
1. Every step that is NOT safe to repeat (create notebook, add source, start
   generation, upload video) first writes `inflight=<step>` to the database and
   writes the resulting id back the moment it exists.
2. If the app dies while `inflight` is set, the job is moved to NEEDS_ATTENTION
   on restart instead of blindly repeating the step.
3. Problems that need a human (login, CAPTCHA, unclear outcome) pause only that
   job. Other jobs keep going.
"""
from __future__ import annotations

import logging
import re
import shutil
import threading
from datetime import datetime, timedelta
from pathlib import Path

from . import cloud_sync
from . import processing
from . import states as S
from .config import Settings
from .db import DB, now, now_iso, tomorrow_iso, worker_owner_id
from .notebooklm import (NLMError, NLMLimitReached, NLMNeedsLogin, NLMUnknownOutcome)
from .youtube import YouTubeAuthNeeded, YouTubeError, YouTubeQuotaExceeded

log = logging.getLogger("vikiora.worker")


def _slug(text: str, n: int = 40) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-")[:n] or "video"


def _backoff_seconds(attempts: int) -> int:
    return min(60 * (2 ** max(0, attempts - 1)), 3600)


def _due(job) -> bool:
    nxt = job["next_check_at"]
    return not nxt or datetime.fromisoformat(nxt) <= now()


class Worker:
    def __init__(self, settings: Settings, db: DB, nlm, youtube_factory):
        """youtube_factory(channel_row) -> object with upload / set_thumbnail /
        add_to_playlist / find_existing_upload (see app/youtube.py)."""
        self.s = settings
        self.db = db
        self.nlm = nlm
        self.youtube_factory = youtube_factory
        self.owner = worker_owner_id()
        self._login_lock = threading.Lock()
        self._login_running: set[int] = set()

    # ================================================================== loop
    def run_forever(self, stop: threading.Event | None = None) -> None:
        stop = stop or threading.Event()
        stale = self.s.poll_interval * 3 + 30
        if not self.db.acquire_worker_lock(self.owner, stale):
            log.error("Another worker is already running. Exiting.")
            return
        log.info("Worker started (%s). Daily target=%s", self.owner, self.s.daily_target)
        try:
            while not stop.is_set():
                self.db.acquire_worker_lock(self.owner, stale)  # heartbeat
                try:
                    self.tick()
                except Exception:  # never let one bad tick kill the worker
                    log.exception("tick failed")
                stop.wait(self.s.poll_interval)
        finally:
            self.db.release_worker_lock(self.owner)
            log.info("Worker stopped")

    def tick(self) -> None:
        self.recover_inflight()
        self.maybe_run_auto_schedule()
        self.sync_from_cloud()
        self.scan_shorts_folders()
        order = [
            (S.UPLOAD_QUEUED, self.handle_upload),
            (S.PROCESSING, self.handle_processing),
            (S.DOWNLOADING, self.handle_downloading),
            (S.GENERATING, self.handle_generating),
            (S.STARTING, self.handle_starting),
            (S.QUEUED, self.handle_queued),
        ]
        for state, handler in order:
            for job in self.db.list_jobs([state]):
                job = self.db.get_job(job["id"])  # fresh copy
                if job["state"] != state or not _due(job):
                    continue
                try:
                    handler(job)
                except Exception as e:
                    log.exception("job %s: unexpected error in %s", job["id"], state)
                    self._attention(job["id"], self._resume_for(state),
                                    f"Unexpected error: {type(e).__name__}: {e}")
                updated = self.db.get_job(job["id"])
                if updated["cloud_job_id"] and (
                    updated["state"] != state or updated["error"] != job["error"]
                ):
                    self._sync_cloud_job(updated)

    # ============================================================= cloud sync
    def sync_from_cloud(self, max_pull: int = 10) -> int:
        if not self.s.cloud_url:
            return 0
        pulled = 0
        for _ in range(max_pull):
            remote = cloud_sync.fetch_next_job(
                self.s.cloud_url,
                sync_token=self.s.cloud_sync_token,
                dashboard_password=self.s.dashboard_password,
            )
            if not remote:
                break
            cloud_id = int(remote["id"])
            existing = self.db.get_job_by_cloud_id(cloud_id)
            if existing is None:
                payload = cloud_sync.cloud_job_to_local_payload(remote)
                jid = self.db.create_job(self.s.channel_key, payload, self.s, start_now=True)
                log.info("Cloud sync imported cloud job #%s as local job #%s", cloud_id, jid)
                pulled += 1
            else:
                jid = existing["id"]
            # Mark GENERATING on cloud immediately so /api/jobs/next advances past this job
            cloud_sync.push_status(
                self.s.cloud_url,
                cloud_id,
                S.STARTING,
                sync_token=self.s.cloud_sync_token,
                dashboard_password=self.s.dashboard_password,
                cloud_state_override="GENERATING",
            )
            if existing is not None:
                break
        return pulled

    def _sync_cloud_job(self, job) -> None:
        if not self.s.cloud_url or not job["cloud_job_id"]:
            return
        cloud_sync.push_status(
            self.s.cloud_url,
            int(job["cloud_job_id"]),
            job["state"],
            youtube_url=job["youtube_url"],
            error=job["error"],
            sync_token=self.s.cloud_sync_token,
            dashboard_password=self.s.dashboard_password,
        )

    # ========================================================== auto schedule
    def maybe_run_auto_schedule(self) -> int | None:
        if not self.s.auto_enabled:
            return None
        current = now()
        for hhmm in self.s.auto_schedule_times:
            try:
                hh, mm = (int(x) for x in hhmm.split(":", 1))
                slot_dt = current.replace(hour=hh, minute=mm, second=0, microsecond=0)
            except ValueError:
                log.warning("Invalid AUTO_SCHEDULE_TIMES entry: %r", hhmm)
                continue
            delta = (current - slot_dt).total_seconds()
            if not (0 <= delta < 900):  # 15-minute trigger window
                continue
            slot_key = f"{current.date().isoformat()} {hh:02d}:{mm:02d}"
            if self.db.has_auto_run(slot_key):
                continue
            try:
                jid = self.create_auto_job()
                self.db.record_auto_run(slot_key, jid)
                log.info("Auto-schedule slot %s created job #%s (queued)", slot_key, jid)
                return jid
            except Exception:
                log.exception("Auto-schedule slot %s failed", slot_key)
                self.db.record_auto_run(slot_key, None)
                return None
        return None

    def create_auto_job(self, hint: str = "") -> int:
        from .ai_generator import generate_short_job
        payload = generate_short_job(
            self.s,
            past_titles=self.db.past_titles(limit=50),
            hint=hint,
        )
        return self.db.create_job(self.s.channel_key, payload, self.s, start_now=True)

    # ============================================================== recovery
    def recover_inflight(self) -> None:
        for job in self.db.list_jobs(S.WORKER_STATES):
            if not job["inflight"]:
                continue
            step = job["inflight"]
            extra = {}
            if step == "upload":
                extra["check_existing_upload"] = 1
            hints = {
                "create_notebook": "The app stopped while creating the notebook. A notebook titled "
                                   f"'{job['title']}' may exist in NotebookLM. Delete it or paste its "
                                   "id below, then press Retry.",
                "add_source": "The app stopped while adding the research source. Check the notebook; "
                              "if the source is there, tick 'source already added' and press Retry.",
                "start_generation": "The app stopped while starting video generation. Open the notebook "
                                    "in NotebookLM and check whether a video is generating. If it is, "
                                    "paste its task id below; otherwise press Retry.",
                "upload": "The app stopped during the YouTube upload. On Retry it will first look for "
                          "this video among your recent uploads before uploading again.",
            }
            self._attention(job["id"], self._resume_for(job["state"]),
                            hints.get(step, f"Interrupted during '{step}'."), inflight=None, **extra)

    @staticmethod
    def _resume_for(state: str) -> str:
        return {S.UPLOADING: S.UPLOAD_QUEUED}.get(state, state)

    def _attention(self, job_id: int, resume_state: str, message: str, **fields) -> None:
        log.warning("job %s needs attention: %s", job_id, message)
        self.db.set_state(job_id, S.NEEDS_ATTENTION, message, resume_state=resume_state,
                          error=message[:1500], **fields)

    def _retry_later_or_attention(self, job, state: str, message: str) -> None:
        attempts = job["attempts"] + 1
        if attempts >= self.s.max_attempts:
            self._attention(job["id"], state,
                            f"{message} (failed {attempts} times - please check)", attempts=0,
                            next_check_at=None, inflight=None)
            return
        delay = _backoff_seconds(attempts)
        self.db.update_job(job["id"], attempts=attempts, inflight=None, error=message[:1500],
                           next_check_at=(now() + timedelta(seconds=delay)).isoformat(timespec="seconds"))
        self.db.add_event(job["id"], f"temporary problem, retry {attempts}/{self.s.max_attempts} "
                                     f"in {delay}s: {message[:300]}")

    # ============================================================ account pick
    def choose_account(self, fmt: str):
        best = None
        for a in self.db.accounts():
            if not a["active"] or fmt not in a["formats"].split(","):
                continue
            if a["login_status"] == "login_required":
                continue
            if a["cooldown_until"] and datetime.fromisoformat(a["cooldown_until"]) > now():
                continue
            used = self.db.usage_today(a["id"])
            if used >= a["daily_limit"]:
                continue
            if self.db.busy_count(a["id"]) >= self.s.max_concurrent_per_account:
                continue
            key = (used, a["id"])
            if best is None or key < best[0]:
                best = (key, a)
        return best[1] if best else None

    # ======================================================= local shorts dir
    def _metadata_for_file(self, stem: str, fmt: str = "short") -> dict:
        clean_title = re.sub(r"[-_]+", " ", stem).strip()[:100] or "VIKIORA Short"
        has_ai = bool(self.s.gemini_api_key or self.s.openai_api_key)
        if has_ai:
            try:
                from . import ai_generator
                return ai_generator.generate_video_metadata(self.s, clean_title, fmt=fmt)
            except Exception as e:
                log.warning("AI metadata failed for '%s', using filename: %s", stem, e)
        return {
            "topic": clean_title,
            "format": fmt,
            "language": self.s.default_language,
            "source_text": clean_title,
            "video_prompt": clean_title,
            "title": clean_title,
            "description": "#Shorts" if fmt == "short" and self.s.shorts_hashtag else "",
            "tags": [],
            "category_id": self.s.default_category_id,
            "playlist_id": "",
            "made_for_kids": False,
            "branding": True,
        }

    def scan_shorts_folders(self) -> int:
        if not self.s.shorts_dir:
            return 0
        self.s.ensure_dirs()
        import json as _json
        imported = 0
        folders = (
            (self.s.shorts_raw_dir, "raw"),
            (self.s.shorts_direct_dir, "direct"),
            (self.s.shorts_ready_dir, "ready"),
        )
        for folder, mode in folders:
            if not folder or not folder.is_dir():
                continue
            for p in sorted(folder.iterdir()):
                if not p.is_file() or p.name.startswith(".") or p.suffix.lower() != ".mp4":
                    continue
                if self.db.get_job_by_media_path(str(p)) is not None:
                    continue
                try:
                    info = processing.probe(self.s.ffprobe, p)
                except processing.ProcessingError:
                    continue  # file may still be copying
                meta = self._metadata_for_file(p.stem, fmt="short")
                jid = self.db.create_job(self.s.channel_key, meta, self.s, start_now=False)
                if mode == "raw":
                    self.db.set_state(
                        jid, S.PROCESSING, f"imported from {folder.name}/{p.name}",
                        raw_path=str(p), video_info=_json.dumps(info),
                        attempts=0, next_check_at=None, error=None,
                    )
                else:
                    next_st = S.UPLOAD_QUEUED if self.s.auto_upload_private else S.REVIEW
                    self.db.set_state(
                        jid, next_st, f"imported from {folder.name}/{p.name}",
                        processed_path=str(p), video_info=_json.dumps(info),
                        attempts=0, next_check_at=None, error=None,
                    )
                imported += 1
                log.info("Shorts folder (%s): queued %s as job #%s", mode, p.name, jid)
        return imported

    # ================================================================= QUEUED
    def handle_queued(self, job) -> None:
        if self.s.daily_target and self.db.started_today() >= self.s.daily_target:
            return  # daily target reached; wait for tomorrow
        capable = [a for a in self.db.accounts()
                   if a["active"] and job["format"] in a["formats"].split(",")]
        if not capable:
            self._attention(job["id"], S.QUEUED,
                            f"No active NotebookLM account is set up for the '{job['format']}' format. "
                            "Check ACCOUNT_n_FORMATS in .env.")
            return
        acct = self.choose_account(job["format"])
        if acct is None:
            return  # all eligible accounts busy / at limit / need login - wait
        self.db.set_state(job["id"], S.STARTING, f"assigned to account '{acct['name']}'",
                          account_id=acct["id"], attempts=0, next_check_at=None, error=None)
        self.handle_starting(self.db.get_job(job["id"]))

    # ============================================================== STARTING
    def handle_starting(self, job) -> None:
        jid = job["id"]
        acct = self.db.get_account(job["account_id"])
        profile = acct["profile"]
        try:
            if not job["notebook_id"]:
                self.db.update_job(jid, inflight="create_notebook")
                nb = self.nlm.create_notebook(profile, job["title"][:100])
                self.db.update_job(jid, notebook_id=nb, inflight=None)
                self.db.add_event(jid, f"notebook created ({nb})")
                job = self.db.get_job(jid)

            if not job["source_added"]:
                src = self.s.work_dir / f"job{jid}_source.txt"
                src.parent.mkdir(parents=True, exist_ok=True)
                src.write_text(job["source_text"], encoding="utf-8")
                self.db.update_job(jid, inflight="add_source")
                self.nlm.add_text_source(profile, job["notebook_id"], src, f"{job['title'][:60]} - research")
                self.db.update_job(jid, source_added=1, inflight=None)
                self.db.add_event(jid, "research source added and processed")
                job = self.db.get_job(jid)

            if not job["task_id"]:
                prompt = self.s.work_dir / f"job{jid}_prompt.txt"
                prompt.write_text(job["video_prompt"], encoding="utf-8")
                self.db.update_job(jid, inflight="start_generation")
                task = self.nlm.start_generation(profile, job["notebook_id"], job["format"],
                                                 prompt, job["language"])
                self.db.record_generation(acct["id"], jid)
                self.db.update_account(acct["id"], login_status="ok", last_success_at=now_iso())
                self.db.set_state(
                    jid, S.GENERATING, f"generation started (task {task})",
                    task_id=task, inflight=None, attempts=0, error=None,
                    generation_started_at=now_iso(),
                    next_check_at=(now() + timedelta(seconds=self.s.generation_check_interval)
                                   ).isoformat(timespec="seconds"))
        except NLMNeedsLogin as e:
            self._handle_login_error(
                self.db.get_job(jid), acct, S.STARTING,
                f"Google login needed for account '{acct['name']}'. Click Re-login or run: "
                f"python run.py nlm-login {acct['name']}  then press Retry.", e, inflight=None)
        except NLMLimitReached as e:
            until = tomorrow_iso()
            self.db.update_account(acct["id"], cooldown_until=until, last_error=str(e)[:500],
                                   last_error_at=now_iso())
            job = self.db.get_job(jid)
            if job["task_id"]:
                self._attention(jid, S.STARTING, f"Limit reached: {e}", inflight=None)
            else:  # nothing started yet -> give the job to another account
                note = f" (left over notebook {job['notebook_id']} on '{acct['name']}')" \
                    if job["notebook_id"] else ""
                self.db.set_state(jid, S.QUEUED,
                                  f"account '{acct['name']}' hit its limit; re-queued{note}",
                                  account_id=None, notebook_id=None, source_added=0,
                                  inflight=None, next_check_at=None)
        except NLMUnknownOutcome as e:
            self._attention(jid, S.STARTING,
                            f"Could not confirm the result of '{self.db.get_job(jid)['inflight']}': {e}. "
                            "Check NotebookLM before pressing Retry so nothing is created twice.",
                            inflight=None)
        except NLMError as e:
            self._retry_later_or_attention(self.db.get_job(jid), S.STARTING, str(e))

    # ============================================================ GENERATING
    def handle_generating(self, job) -> None:
        jid = job["id"]
        acct = self.db.get_account(job["account_id"])
        started = datetime.fromisoformat(job["generation_started_at"]) if job["generation_started_at"] else now()
        if (now() - started).total_seconds() > self.s.generation_alert_hours * 3600:
            self._attention(jid, S.GENERATING,
                            f"Generation has been running over {self.s.generation_alert_hours:g} hours. "
                            "Open the notebook in NotebookLM to check. Retry keeps waiting.")
            return
        try:
            status = self.nlm.poll(acct["profile"], job["notebook_id"], job["task_id"])
        except NLMNeedsLogin as e:
            self._handle_login_error(
                job, acct, S.GENERATING,
                f"Google login expired for '{acct['name']}' (generation continues on "
                f"Google's side). Click Re-login or run: python run.py nlm-login {acct['name']} then Retry.", e)
            return
        except NLMError as e:
            self._retry_later_or_attention(job, S.GENERATING, str(e))
            return
        nxt = (now() + timedelta(seconds=self.s.generation_check_interval)).isoformat(timespec="seconds")
        if status == "running":
            self.db.update_job(jid, next_check_at=nxt, attempts=0)
        elif status == "completed":
            self.db.update_account(acct["id"], login_status="ok", last_success_at=now_iso())
            self.db.set_state(jid, S.DOWNLOADING, "generation finished", attempts=0,
                              next_check_at=None, error=None)
        else:  # failed
            fails = sum(1 for e in self.db.events(jid) if (e["message"] or "").startswith("generation failed"))
            self.db.update_account(acct["id"], last_error="generation failed", last_error_at=now_iso())
            if fails + 1 >= self.s.max_attempts:
                self._attention(jid, S.STARTING, f"NotebookLM generation failed {fails + 1} times.",
                                task_id=None)
            else:
                self.db.set_state(jid, S.STARTING,
                                  f"generation failed ({fails + 1}/{self.s.max_attempts}); starting again "
                                  "in the same notebook", task_id=None, next_check_at=None)

    # =========================================================== DOWNLOADING
    def handle_downloading(self, job) -> None:
        jid = job["id"]
        acct = self.db.get_account(job["account_id"])
        dest = self.s.incoming_dir / f"job{jid}_{_slug(job['title'])}.mp4"
        try:
            if dest.exists():  # duplicate prevention: reuse a valid earlier download
                try:
                    info = processing.probe(self.s.ffprobe, dest)
                except processing.ProcessingError:
                    dest.unlink(missing_ok=True)
                    info = None
            else:
                info = None
            if info is None:
                self.nlm.download_video(acct["profile"], job["notebook_id"], job["task_id"], dest)
                info = processing.probe(self.s.ffprobe, dest)
        except NLMNeedsLogin as e:
            self._handle_login_error(
                job, acct, S.DOWNLOADING,
                f"Google login needed for '{acct['name']}' to download. Click Re-login or run: "
                f"python run.py nlm-login {acct['name']} then Retry.", e)
            return
        except (NLMError, processing.ProcessingError) as e:
            dest.unlink(missing_ok=True) if isinstance(e, processing.ProcessingError) else None
            self._retry_later_or_attention(job, S.DOWNLOADING, str(e))
            return
        import json as _json
        self.db.set_state(jid, S.PROCESSING, f"downloaded {info['width']}x{info['height']} "
                          f"{info['duration']:.1f}s", raw_path=str(dest), video_info=_json.dumps(info),
                          attempts=0, next_check_at=None, error=None)

    # ============================================================ PROCESSING
    def handle_processing(self, job) -> None:
        jid = job["id"]
        raw = Path(job["raw_path"])
        from_shorts_raw = bool(
            self.s.shorts_raw_dir and raw.parent.resolve() == self.s.shorts_raw_dir.resolve()
        )
        out_dir = self.s.shorts_ready_dir if from_shorts_raw and self.s.shorts_ready_dir else self.s.processed_dir
        out = out_dir / f"job{jid}_{_slug(job['title'])}.mp4"
        try:
            info = processing.process_video(
                ffmpeg=self.s.ffmpeg, ffprobe=self.s.ffprobe, src=raw, dst=out,
                trim_end_seconds=self.s.trim_end_seconds,
                remove_watermark=self.s.remove_watermark,
                logo_path=self.s.logo_path if job["branding"] else "",
                logo_position=self.s.logo_position,
                logo_width_fraction=self.s.logo_width_fraction,
                logo_opacity=self.s.logo_opacity,
                logo_margin_fraction=self.s.logo_margin_fraction)
            if job["format"] == "short":
                thumb = None
            else:
                thumb, _ = processing.make_thumbnail(ffmpeg=self.s.ffmpeg, video=out,
                                                     duration=info["duration"],
                                                     out_dir=self.s.thumbs_dir, stem=f"job{jid}")
        except processing.ProcessingError as e:
            self._retry_later_or_attention(job, S.PROCESSING, str(e))
            return
        if from_shorts_raw:
            archived_raw = self.s.incoming_dir / f"job{jid}_{raw.name}"
            self.s.incoming_dir.mkdir(parents=True, exist_ok=True)
            shutil.move(str(raw), str(archived_raw))
            raw = archived_raw
        import json as _json
        next_state = S.UPLOAD_QUEUED if self.s.auto_upload_private else S.REVIEW
        msg = ("processed - auto-queued for private upload"
               if self.s.auto_upload_private else "processed - waiting for your review")
        self.db.set_state(jid, next_state, msg,
                          raw_path=str(raw), processed_path=str(out),
                          thumbnail_path=str(thumb) if thumb else None,
                          video_info=_json.dumps(info), attempts=0, next_check_at=None, error=None)

    # ================================================================ UPLOAD
    def handle_upload(self, job) -> None:
        jid = job["id"]
        channel = None
        with self.db.conn() as c:
            channel = c.execute("SELECT * FROM channels WHERE id=?", (job["channel_id"],)).fetchone()
        yt = self.youtube_factory(channel)
        try:
            if not job["youtube_video_id"]:
                if job["check_existing_upload"]:
                    found = yt.find_existing_upload(job["title"])
                    if found:
                        self.db.update_job(jid, youtube_video_id=found["id"],
                                           youtube_url=f"https://www.youtube.com/watch?v={found['id']}",
                                           check_existing_upload=0)
                        self.db.add_event(jid, f"found this video already on YouTube ({found['id']}); "
                                               "not uploading again")
                        job = self.db.get_job(jid)
            if not job["youtube_video_id"]:
                self.db.set_state(jid, S.UPLOADING, "uploading as PRIVATE", inflight="upload")
                vid = yt.upload(video_path=Path(job["processed_path"]), job=dict(self.db.get_job(jid)))
                self.db.update_job(jid, youtube_video_id=vid, inflight=None, check_existing_upload=0,
                                   youtube_url=f"https://www.youtube.com/watch?v={vid}")
                job = self.db.get_job(jid)
            # ---- extras: never fail the whole job, the video is already uploaded
            vid = job["youtube_video_id"]
            if not job["thumbnail_uploaded"] and job["thumbnail_path"]:
                try:
                    yt.set_thumbnail(vid, Path(job["thumbnail_path"]))
                    self.db.update_job(jid, thumbnail_uploaded=1)
                except Exception as e:
                    self.db.add_event(jid, f"thumbnail not set (set it in YouTube Studio): {str(e)[:300]}")
            if job["playlist_id"] and not job["playlist_added"]:
                try:
                    yt.add_to_playlist(vid, job["playlist_id"])
                    self.db.update_job(jid, playlist_added=1)
                except Exception as e:
                    self.db.add_event(jid, f"not added to playlist: {str(e)[:300]}")
            self.db.set_state(jid, S.UPLOADED, f"uploaded privately: {job['youtube_url']}",
                              attempts=0, next_check_at=None, error=None, inflight=None)
            proc = Path(job["processed_path"])
            if self.s.shorts_uploaded_dir and proc.is_file() and proc.parent.resolve() in {
                d.resolve() for d in (self.s.shorts_ready_dir, self.s.shorts_direct_dir) if d
            }:
                self.s.shorts_uploaded_dir.mkdir(parents=True, exist_ok=True)
                dest = self.s.shorts_uploaded_dir / proc.name
                if dest.exists():
                    dest = self.s.shorts_uploaded_dir / f"job{jid}_{proc.name}"
                shutil.move(str(proc), str(dest))
                self.db.update_job(jid, processed_path=str(dest))
        except YouTubeAuthNeeded as e:
            self._attention(jid, S.UPLOAD_QUEUED, f"{e}. Then press Retry.",
                            inflight=None, check_existing_upload=1)
        except YouTubeQuotaExceeded as e:
            self.db.set_state(jid, S.UPLOAD_QUEUED, f"{e}; will try again tomorrow",
                              inflight=None, check_existing_upload=1, next_check_at=tomorrow_iso())
        except YouTubeError as e:
            self.db.update_job(jid, check_existing_upload=1)
            self.db.set_state(jid, S.UPLOAD_QUEUED, "upload problem", inflight=None)
            self._retry_later_or_attention(self.db.get_job(jid), S.UPLOAD_QUEUED, str(e))

    # ============================================================ user actions
    def apply_action(self, job_id: int, action: str, **kw) -> str:
        """Called by the dashboard / CLI. Returns a short message."""
        job = self.db.get_job(job_id)
        st = job["state"]
        if action == "approve_draft" and st == S.DRAFT:
            self.db.set_state(job_id, S.QUEUED, "approved by you")
        elif action == "approve_upload" and st == S.REVIEW:
            self.db.set_state(job_id, S.UPLOAD_QUEUED, "approved for private upload by you",
                              attempts=0, next_check_at=None)
        elif action == "reject" and st in (S.REVIEW, S.DRAFT, S.NEEDS_ATTENTION, S.QUEUED):
            self.db.set_state(job_id, S.REJECTED, "rejected by you")
        elif action == "retry" and st == S.NEEDS_ATTENTION:
            resume = job["resume_state"] or S.QUEUED
            fields = dict(attempts=0, error=None, next_check_at=None, inflight=None)
            if resume == S.GENERATING:
                fields["generation_started_at"] = now_iso()
            if kw.get("notebook_id"):
                fields["notebook_id"] = kw["notebook_id"].strip()
            if kw.get("source_added"):
                fields["source_added"] = 1
            if kw.get("task_id"):
                fields["task_id"] = kw["task_id"].strip()
                resume = S.GENERATING
                fields["generation_started_at"] = now_iso()
            if resume == S.STARTING and job["account_id"]:
                self.db.update_account(job["account_id"], login_status="unknown")
            self.db.set_state(job_id, resume, "resumed by you", **fields)
        elif action == "requeue" and st in (S.NEEDS_ATTENTION, S.FAILED):
            self.db.set_state(job_id, S.QUEUED, "restarted from the beginning by you",
                              account_id=None, notebook_id=None, source_added=0, task_id=None,
                              attempts=0, error=None, inflight=None, next_check_at=None)
        elif action == "reprocess" and st in (S.REVIEW, S.UPLOAD_QUEUED, S.UPLOADED):
            if not job["raw_path"] or not Path(job["raw_path"]).is_file():
                return "raw video file is missing; cannot re-process"
            self.db.set_state(job_id, S.PROCESSING, "re-processing requested by you",
                              youtube_video_id=None, youtube_url=None,
                              thumbnail_uploaded=0, playlist_added=0, check_existing_upload=0,
                              attempts=0, error=None, inflight=None, next_check_at=None)
        else:
            return f"'{action}' is not possible while the job is {st}"
        self._sync_cloud_job(self.db.get_job(job_id))
        return "ok"

    def _handle_login_error(self, job, acct, resume_state: str, message: str,
                            exc: NLMNeedsLogin, **extra_fields) -> None:
        """Verify with check_login before locking out the account on a transient hiccup."""
        try:
            self.nlm.check_login(acct["profile"])
        except NLMError:
            self.db.update_account(acct["id"], login_status="login_required",
                                   last_error=str(exc)[:500], last_error_at=now_iso())
            self._attention(job["id"], resume_state, message, **extra_fields)
            return
        log.info("job %s: check_login succeeded for '%s'; treating as transient error",
                 job["id"], acct["name"])
        if extra_fields:
            self.db.update_job(job["id"], **extra_fields)
        self._retry_later_or_attention(self.db.get_job(job["id"]), resume_state,
                                       f"Transient NotebookLM error: {exc}")

    def mark_account_logged_in(self, account_id: int) -> int:
        """Mark account ok and auto-resume any jobs paused for Google login."""
        resumed = 0
        for j in self.db.list_jobs([S.NEEDS_ATTENTION]):
            if j["account_id"] == account_id and "login" in (j["error"] or "").lower():
                if self.apply_action(j["id"], "retry") == "ok":
                    resumed += 1
        self.db.update_account(account_id, login_status="ok", last_error=None,
                               last_success_at=now_iso())
        return resumed

    def is_login_running(self, account_id: int) -> bool:
        with self._login_lock:
            return account_id in self._login_running

    def start_interactive_login(self, account_id: int) -> str:
        """Launch interactive NotebookLM browser login in the background and auto-resume on success."""
        acct = self.db.get_account(account_id)
        with self._login_lock:
            if account_id in self._login_running:
                return "already_running"
            self._login_running.add(account_id)

        def _worker():
            try:
                self.nlm.login_interactive(acct["profile"])
                self.nlm.check_login(acct["profile"])
                resumed = self.mark_account_logged_in(account_id)
                log.info("Interactive login succeeded for '%s' (resumed %d job(s))",
                         acct["name"], resumed)
            except Exception as e:
                log.warning("Interactive login did not complete for '%s': %s", acct["name"], e)
                self.db.update_account(account_id, last_error=f"Login check failed: {str(e)[:400]}",
                                       last_error_at=now_iso())
            finally:
                with self._login_lock:
                    self._login_running.discard(account_id)

        threading.Thread(target=_worker, name=f"nlm-login-{acct['name']}", daemon=True).start()
        return "started"
