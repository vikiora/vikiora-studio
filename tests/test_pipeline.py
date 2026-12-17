"""Offline tests: fake NotebookLM + fake YouTube, real SQLite and real FFmpeg."""
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import states as S  # noqa: E402
from app.config import Settings  # noqa: E402
from app.db import DB  # noqa: E402
from app.notebooklm import NLMLimitReached, NLMNeedsLogin, NLMUnknownOutcome  # noqa: E402
from app.scheduler import Worker  # noqa: E402
from app.youtube import YouTubeError, build_body  # noqa: E402

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")


def make_video(path: Path, w=1080, h=1920, secs=6):
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["ffmpeg", "-y", "-f", "lavfi", "-i", f"testsrc2=size={w}x{h}:rate=24",
                    "-f", "lavfi", "-i", "sine=frequency=440", "-t", str(secs), "-c:v", "libx264",
                    "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path)],
                   check=True, capture_output=True)


def make_logo(path: Path):
    subprocess.run(["ffmpeg", "-y", "-f", "lavfi", "-i", "color=c=red:s=200x100", "-frames:v", "1",
                    str(path)], check=True, capture_output=True)


class FakeNLM:
    def __init__(self, source_video: Path):
        self.src = source_video
        self.calls = []
        self.fail_next = {}        # method -> exception to raise once
        self.poll_script = ["running", "completed"]

    def _maybe_fail(self, name):
        exc = self.fail_next.pop(name, None)
        if exc:
            raise exc

    def create_notebook(self, profile, title):
        self.calls.append(("create", profile)); self._maybe_fail("create")
        return f"nb-{len([c for c in self.calls if c[0] == 'create'])}"

    def add_text_source(self, profile, nb, path, title):
        self.calls.append(("source", profile, nb)); self._maybe_fail("source")
        assert Path(path).read_text(encoding="utf-8")

    def start_generation(self, profile, nb, fmt, prompt_file, language):
        self.calls.append(("generate", profile, fmt)); self._maybe_fail("generate")
        return "task-1"

    def poll(self, profile, nb, task):
        self.calls.append(("poll", profile)); self._maybe_fail("poll")
        return self.poll_script.pop(0) if len(self.poll_script) > 1 else self.poll_script[0]

    def download_video(self, profile, nb, task, out):
        self.calls.append(("download", profile)); self._maybe_fail("download")
        shutil.copy(self.src, out)
        return out

    def check_login(self, profile):
        self.calls.append(("check_login", profile)); self._maybe_fail("check_login")

    def login_interactive(self, profile):
        self.calls.append(("login", profile))
        return 0


class FakeYT:
    def __init__(self):
        self.uploads, self.thumbs, self.playlists = [], [], []
        self.fail_upload = None
        self.existing = None

    def upload(self, *, video_path, job, progress=None):
        if self.fail_upload:
            exc, self.fail_upload = self.fail_upload, None
            raise exc
        body = build_body(job, shorts_hashtag=True)
        assert body["status"]["privacyStatus"] == "private"
        self.uploads.append((video_path, body))
        return "VID123"

    def set_thumbnail(self, vid, path): self.thumbs.append((vid, path))
    def add_to_playlist(self, vid, pl): self.playlists.append((vid, pl))
    def find_existing_upload(self, title): return self.existing


@pytest.fixture
def env(tmp_path):
    video = tmp_path / "fake_nlm.mp4"
    make_video(video)
    logo = tmp_path / "logo.png"
    make_logo(logo)
    s = Settings.from_env({
        "DATA_DIR": str(tmp_path / "data"), "LOGO_PATH": str(logo), "TRIM_END_SECONDS": "1",
        "ACCOUNT_1_NAME": "short", "ACCOUNT_1_PROFILE": "p_short", "ACCOUNT_1_FORMATS": "short",
        "ACCOUNT_1_DAILY_LIMIT": "2", "ACCOUNT_2_NAME": "video", "ACCOUNT_2_PROFILE": "p_video",
        "ACCOUNT_2_FORMATS": "explainer,cinematic", "ACCOUNT_2_DAILY_LIMIT": "2",
        "DAILY_TARGET": "3", "GENERATION_CHECK_INTERVAL_SECONDS": "10", "MAX_ATTEMPTS": "2",
    })
    s.ensure_dirs()
    db = DB(s.db_path)
    db.init(s)
    nlm = FakeNLM(video)
    yt = FakeYT()
    w = Worker(s, db, nlm, lambda ch: yt)
    return s, db, nlm, yt, w


JOB = dict(title="Test Short", format="short", source_text="research text", video_prompt="make it cinematic",
           description="desc", tags=["a", "b"], category_id="27", playlist_id="PL1")


def make_due(db, jid):
    db.update_job(jid, next_check_at=None)


def test_full_happy_path_private_upload(env):
    s, db, nlm, yt, w = env
    jid = db.create_job("vikiora", JOB, s, start_now=True)
    w.tick()                                   # QUEUED -> STARTING -> GENERATING
    j = db.get_job(jid)
    assert j["state"] == S.GENERATING and j["task_id"] == "task-1" and j["notebook_id"] == "nb-1"
    assert db.get_account(j["account_id"])["name"] == "short"
    make_due(db, jid); w.tick()                # poll: running
    assert db.get_job(jid)["state"] == S.GENERATING
    make_due(db, jid); w.tick()                # poll: completed -> DOWNLOADING
    assert db.get_job(jid)["state"] == S.DOWNLOADING
    w.tick()                                   # download -> PROCESSING (same tick order: download then?)
    for _ in range(3):
        if db.get_job(jid)["state"] == S.REVIEW:
            break
        w.tick()
    j = db.get_job(jid)
    assert j["state"] == S.REVIEW, j["error"]
    info = json.loads(j["video_info"])
    assert (info["width"], info["height"]) == (1080, 1920)           # aspect preserved
    assert 4.5 < info["duration"] < 5.6                                # 6s minus 1s trim
    assert j["thumbnail_path"] is None                                 # shorts skip thumbnails
    assert Path(j["raw_path"]).is_file() and j["raw_path"] != j["processed_path"]  # original kept
    w.tick()                                   # nothing happens without approval
    assert db.get_job(jid)["state"] == S.REVIEW
    assert w.apply_action(jid, "approve_upload") == "ok"
    w.tick()
    j = db.get_job(jid)
    assert j["state"] == S.UPLOADED and j["youtube_video_id"] == "VID123"
    assert len(yt.uploads) == 1 and not yt.thumbs and yt.playlists == [("VID123", "PL1")]
    body = yt.uploads[0][1]
    assert body["status"]["privacyStatus"] == "private"
    assert body["snippet"]["title"] == "Test Short" and body["snippet"]["categoryId"] == "27"
    assert body["snippet"]["tags"] == ["a", "b"] and "#Shorts" in body["snippet"]["description"]


def test_format_routing_and_daily_limit(env):
    s, db, nlm, yt, w = env
    a = db.create_job("vikiora", dict(JOB, format="explainer"), s, start_now=True)
    w.tick()
    assert db.get_account(db.get_job(a)["account_id"])["name"] == "video"
    # short account has daily limit 2; the 3rd short must wait
    ids = [db.create_job("vikiora", dict(JOB, title=f"S{i}"), s, start_now=True) for i in range(3)]
    for _ in range(4):
        w.tick()
    states = [db.get_job(i)["state"] for i in ids]
    assert states.count(S.QUEUED) >= 1


def test_busy_account_not_double_booked(env):
    s, db, nlm, yt, w = env
    j1 = db.create_job("vikiora", JOB, s, start_now=True)
    j2 = db.create_job("vikiora", dict(JOB, title="Second"), s, start_now=True)
    w.tick()
    assert db.get_job(j1)["state"] == S.GENERATING
    assert db.get_job(j2)["state"] == S.QUEUED     # same account still busy (max 1 concurrent)


def test_crash_during_create_does_not_duplicate(env):
    s, db, nlm, yt, w = env
    jid = db.create_job("vikiora", JOB, s, start_now=True)
    db.set_state(jid, S.STARTING, "x", account_id=1, inflight="create_notebook")  # simulate crash
    w.tick()
    j = db.get_job(jid)
    assert j["state"] == S.NEEDS_ATTENTION and j["resume_state"] == S.STARTING
    assert not [c for c in nlm.calls if c[0] == "create"]          # nothing was repeated
    assert w.apply_action(jid, "retry", notebook_id="nb-found", source_added=True) == "ok"
    w.tick()
    j = db.get_job(jid)
    assert j["notebook_id"] == "nb-found" and j["state"] == S.GENERATING
    assert not [c for c in nlm.calls if c[0] in ("create", "source")]


def test_login_needed_pauses_only_that_job(env):
    s, db, nlm, yt, w = env
    nlm.fail_next["create"] = NLMNeedsLogin("not logged in")
    nlm.fail_next["check_login"] = NLMNeedsLogin("not logged in")
    j1 = db.create_job("vikiora", JOB, s, start_now=True)
    j2 = db.create_job("vikiora", dict(JOB, title="Explainer", format="explainer"), s, start_now=True)
    w.tick()
    assert db.get_job(j1)["state"] == S.NEEDS_ATTENTION
    assert "nlm-login short" in db.get_job(j1)["error"]
    assert db.get_job(j2)["state"] == S.GENERATING                 # other account unaffected
    # after the human fixes login, Retry resumes from the failed step
    assert w.apply_action(j1, "retry") == "ok"
    w.tick()
    assert db.get_job(j1)["state"] == S.GENERATING


def test_limit_reached_moves_job_to_other_eligible_account(env):
    s, db, nlm, yt, w = env
    # both accounts can do 'explainer' in this test
    db.init(Settings.from_env({**{k: v for k, v in {}.items()},
        "DATA_DIR": str(s.data_dir), "ACCOUNT_1_NAME": "short", "ACCOUNT_1_PROFILE": "p_short",
        "ACCOUNT_1_FORMATS": "short,explainer", "ACCOUNT_1_DAILY_LIMIT": "2",
        "ACCOUNT_2_NAME": "video", "ACCOUNT_2_PROFILE": "p_video",
        "ACCOUNT_2_FORMATS": "explainer", "ACCOUNT_2_DAILY_LIMIT": "2"}))
    nlm.fail_next["generate"] = NLMLimitReached("daily limit reached")
    jid = db.create_job("vikiora", dict(JOB, format="explainer"), s, start_now=True)
    w.tick()
    assert db.get_job(jid)["state"] == S.QUEUED
    w.tick()
    j = db.get_job(jid)
    assert j["state"] == S.GENERATING
    assert db.get_account(j["account_id"])["name"] == "video"


def test_unknown_outcome_never_retries_blindly(env):
    s, db, nlm, yt, w = env
    nlm.fail_next["generate"] = NLMUnknownOutcome("timed out")
    jid = db.create_job("vikiora", JOB, s, start_now=True)
    w.tick()
    assert db.get_job(jid)["state"] == S.NEEDS_ATTENTION
    gens = len([c for c in nlm.calls if c[0] == "generate"])
    for _ in range(3):
        w.tick()
    assert len([c for c in nlm.calls if c[0] == "generate"]) == gens


def test_failed_generation_restarts_then_gives_up(env):
    s, db, nlm, yt, w = env
    nlm.poll_script = ["failed"]
    jid = db.create_job("vikiora", JOB, s, start_now=True)
    w.tick()
    for _ in range(8):
        make_due(db, jid); w.tick()
        if db.get_job(jid)["state"] == S.NEEDS_ATTENTION:
            break
    assert db.get_job(jid)["state"] == S.NEEDS_ATTENTION
    assert len([c for c in nlm.calls if c[0] == "generate"]) == 2   # MAX_ATTEMPTS=2


def test_upload_crash_checks_youtube_before_reuploading(env):
    s, db, nlm, yt, w = env
    jid = db.create_job("vikiora", JOB, s, start_now=True)
    proc = s.processed_dir / "x.mp4"; make_video(proc, secs=2)
    db.set_state(jid, S.UPLOADING, "x", processed_path=str(proc), inflight="upload")  # crash mid-upload
    w.tick()
    assert db.get_job(jid)["state"] == S.NEEDS_ATTENTION
    yt.existing = {"id": "ALREADY99"}
    w.apply_action(jid, "retry"); w.tick()
    j = db.get_job(jid)
    assert j["state"] == S.UPLOADED and j["youtube_video_id"] == "ALREADY99"
    assert yt.uploads == []                                         # not uploaded twice


def test_upload_error_is_retried_then_succeeds(env):
    s, db, nlm, yt, w = env
    jid = db.create_job("vikiora", JOB, s, start_now=True)
    proc = s.processed_dir / "y.mp4"; make_video(proc, secs=2)
    db.set_state(jid, S.UPLOAD_QUEUED, "x", processed_path=str(proc))
    yt.fail_upload = YouTubeError("network blip")
    w.tick()
    assert db.get_job(jid)["state"] == S.UPLOAD_QUEUED
    make_due(db, jid); w.tick()
    assert db.get_job(jid)["state"] == S.UPLOADED


def test_daily_target_respected(env):
    s, db, nlm, yt, w = env
    for i in range(5):
        db.create_job("vikiora", dict(JOB, title=f"J{i}", format="explainer"), s, start_now=True)
    for _ in range(3):
        w.tick()
    assert db.started_today() <= 3


def test_only_one_worker_lock(env):
    s, db, *_ = env
    assert db.acquire_worker_lock("A", 120)
    assert not db.acquire_worker_lock("B", 120)
    db.release_worker_lock("A")
    assert db.acquire_worker_lock("B", 120)


def test_dashboard_smoke(env):
    from fastapi.testclient import TestClient
    from app.web import create_app
    s, db, nlm, yt, w = env
    c = TestClient(create_app(s, db, w))
    assert c.get("/").status_code == 200
    assert c.get("/jobs").status_code == 200
    assert c.get("/accounts/1").status_code == 200
    assert c.get("/accounts/2").status_code == 200
    assert c.get("/upload").status_code == 200
    r = c.post("/jobs", data=dict(title="Via web", format="short", source_text="s", video_prompt="p",
                                  tags="x, y", start_now=""), follow_redirects=False)
    assert r.status_code == 303
    jid = int(r.headers["location"].rsplit("/", 1)[1])
    assert db.get_job(jid)["state"] == S.DRAFT
    assert c.post(f"/jobs/{jid}/action", data={"action": "approve_draft"}).status_code in (200, 303)
    assert db.get_job(jid)["state"] == S.QUEUED
    assert c.get(f"/jobs/{jid}").status_code == 200
    assert c.get("/jobs/new").status_code == 200


def test_dashboard_password(env, tmp_path):
    from fastapi.testclient import TestClient
    from app.web import create_app
    s, db, nlm, yt, w = env
    s2 = Settings.from_env({"DATA_DIR": str(s.data_dir), "DASHBOARD_PASSWORD": "pw",
                            "ACCOUNT_1_PROFILE": "p"})
    c = TestClient(create_app(s2, db, w))
    assert c.get("/").status_code == 401
    assert c.get("/", auth=("admin", "pw")).status_code == 200


def test_cloud_sync_imports_and_auto_uploads(env, monkeypatch):
    from dataclasses import replace
    from app import cloud_sync

    s, db, nlm, yt, w = env
    w.s = replace(s, cloud_url="https://studio.vikiora.com", auto_upload_private=True)

    remote_queue = [{
        "id": 42,
        "topic": "Cloud Topic",
        "title": "Cloud Short",
        "format": "short",
        "language": "en",
        "source_text": "Research facts",
        "video_prompt": "3D cinematic prompt",
        "description": "Desc #Shorts",
        "tags": '["science", "shorts"]',
        "category_id": "27",
    }]
    pushed = []

    def fake_fetch(cloud_url, sync_token="", dashboard_password="", timeout=15.0):
        return remote_queue.pop(0) if remote_queue else None

    def fake_push(cloud_url, cloud_job_id, local_state, youtube_url=None, error=None,
                  sync_token="", dashboard_password="", timeout=15.0, cloud_state_override=None):
        pushed.append((cloud_job_id, cloud_state_override or cloud_sync.CLOUD_STATE_MAP.get(local_state), youtube_url))
        return True

    monkeypatch.setattr(cloud_sync, "fetch_next_job", fake_fetch)
    monkeypatch.setattr(cloud_sync, "push_status", fake_push)

    for _ in range(8):
        j = db.get_job_by_cloud_id(42)
        if j is not None:
            make_due(db, j["id"])
        w.tick()
        j = db.get_job_by_cloud_id(42)
        if j is not None and j["state"] == S.UPLOADED:
            break

    j = db.get_job_by_cloud_id(42)
    assert j is not None
    assert j["state"] == S.UPLOADED
    assert len(yt.uploads) == 1
    assert any(c_id == 42 and st == "UPLOADED" and url for c_id, st, url in pushed)


def test_remove_watermark_preserves_resolution(tmp_path):
    from app.processing import process_video

    for w, h in ((1080, 1920), (1920, 1080)):
        src = tmp_path / f"src_{w}x{h}.mp4"
        dst = tmp_path / f"dst_{w}x{h}.mp4"
        make_video(src, w=w, h=h, secs=2)
        info = process_video(ffmpeg="ffmpeg", ffprobe="ffprobe", src=src, dst=dst,
                             remove_watermark=True)
        assert (info["width"], info["height"]) == (w, h)


def test_reprocess_clears_youtube_and_reuploads(env):
    s, db, nlm, yt, w = env
    jid = db.create_job("vikiora", JOB, s, start_now=True)
    raw = s.incoming_dir / "raw_reproc.mp4"
    make_video(raw, secs=3)
    db.set_state(jid, S.UPLOADED, "uploaded", raw_path=str(raw), processed_path=str(raw),
                 youtube_video_id="OLD_VID", youtube_url="https://www.youtube.com/watch?v=OLD_VID")
    assert w.apply_action(jid, "reprocess") == "ok"
    j = db.get_job(jid)
    assert j["state"] == S.PROCESSING
    assert j["youtube_video_id"] is None and j["youtube_url"] is None
    w.tick()  # processes -> REVIEW
    assert db.get_job(jid)["state"] == S.REVIEW
    assert w.apply_action(jid, "approve_upload") == "ok"
    w.tick()  # uploads new video
    assert db.get_job(jid)["state"] == S.UPLOADED
    assert db.get_job(jid)["youtube_video_id"] == "VID123"


def test_login_recovery_and_transient_check(env):
    from fastapi.testclient import TestClient
    from app.web import create_app

    s, db, nlm, yt, w = env
    jid = db.create_job("vikiora", JOB, s, start_now=True)
    # 1. Transient NLMNeedsLogin when check_login succeeds -> retries, does NOT lock out account
    nlm.fail_next["create"] = NLMNeedsLogin("cookies hiccup")
    w.tick()
    assert db.get_job(jid)["state"] == S.STARTING
    assert db.get_account(db.get_job(jid)["account_id"])["login_status"] != "login_required"

    # 2. Genuine NLMNeedsLogin when check_login also fails -> pauses job & locks out account
    make_due(db, jid)
    nlm.fail_next["create"] = NLMNeedsLogin("not logged in")
    nlm.fail_next["check_login"] = NLMNeedsLogin("not logged in")
    w.tick()
    j = db.get_job(jid)
    assert j["state"] == S.NEEDS_ATTENTION
    assert db.get_account(j["account_id"])["login_status"] == "login_required"

    # 3. mark_account_logged_in restores account and resumes paused job
    assert w.mark_account_logged_in(j["account_id"]) == 1
    assert db.get_account(j["account_id"])["login_status"] == "ok"
    assert db.get_job(jid)["state"] == S.STARTING

    # 4. Dashboard Re-login endpoint redirects cleanly
    c = TestClient(create_app(s, db, w))
    r = c.post(f"/accounts/{j['account_id']}/login", data={"next": "/"}, follow_redirects=False)
    assert r.status_code == 303
    assert "login_started=short" in r.headers["location"]


def test_vikiora_shorts_folders_raw_direct_and_ready(tmp_path):
    from dataclasses import replace

    shorts_dir = tmp_path / "vikiora-shorts"
    s = Settings.from_env({
        "DATA_DIR": str(tmp_path / "data"),
        "SHORTS_DIR": str(shorts_dir),
        "TRIM_END_SECONDS": "1",
        "AUTO_UPLOAD_PRIVATE": "true",
        "ACCOUNT_1_NAME": "short", "ACCOUNT_1_PROFILE": "p_short", "ACCOUNT_1_FORMATS": "short",
    })
    s.ensure_dirs()
    assert s.shorts_raw_dir.is_dir() and s.shorts_direct_dir.is_dir()
    assert s.shorts_ready_dir.is_dir() and s.shorts_uploaded_dir.is_dir()

    db = DB(s.db_path)
    db.init(s)
    yt = FakeYT()
    w = Worker(s, db, FakeNLM(tmp_path / "unused.mp4"), lambda ch: yt)

    # Drop one video in raw/, one in direct/, one in ready-to-upload/
    make_video(s.shorts_raw_dir / "Raw-Jellyfish.mp4", secs=3)
    make_video(s.shorts_direct_dir / "Direct-Swift.mp4", secs=2)
    make_video(s.shorts_ready_dir / "Ready-Octopus.mp4", secs=2)

    for _ in range(4):
        w.tick()

    uploaded_files = {p.name for p in s.shorts_uploaded_dir.iterdir()}
    assert len(yt.uploads) == 3
    assert "Direct-Swift.mp4" in uploaded_files
    assert "Ready-Octopus.mp4" in uploaded_files
    assert any("Raw-Jellyfish" in n for n in uploaded_files)
    assert list(s.shorts_raw_dir.iterdir()) == []
    assert list(s.shorts_direct_dir.iterdir()) == []
    assert list(s.shorts_ready_dir.iterdir()) == []
