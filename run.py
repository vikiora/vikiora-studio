#!/usr/bin/env python
"""Vikiora Video Studio - command line entry point.

    python run.py init                 create folders + database from .env
    python run.py doctor               check ffmpeg, notebooklm, YouTube keys
    python run.py nlm-login short      sign in to a NotebookLM account (once)
    python run.py nlm-check short      verify that account's saved login works
    python run.py youtube-auth         authorise YouTube (once)
    python run.py add-job job.json     add a job from a JSON file
    python run.py list                 show jobs
    python run.py start                run worker + dashboard together
    python run.py worker | web | tick  run only one part
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import threading
from pathlib import Path

from dotenv import load_dotenv

BASE = Path(__file__).resolve().parent
load_dotenv(BASE / ".env")

from app.config import Settings  # noqa: E402
from app.db import DB  # noqa: E402
from app.logging_setup import setup_logging  # noqa: E402
from app.notebooklm import NotebookLMCLI, NLMError  # noqa: E402
from app.scheduler import Worker  # noqa: E402
from app.youtube import YouTubeError, YouTubeUploader  # noqa: E402


def context():
    settings = Settings.from_env()
    settings.ensure_dirs()
    setup_logging(settings)
    db = DB(settings.db_path)
    db.init(settings)
    nlm = NotebookLMCLI(settings.notebooklm_bin)
    worker = Worker(settings, db, nlm,
                    lambda ch: YouTubeUploader(settings, ch["token_file"]))
    return settings, db, nlm, worker


def find_account(db: DB, name: str):
    for a in db.accounts():
        if a["name"] == name:
            return a
    names = ", ".join(a["name"] for a in db.accounts())
    sys.exit(f"No account named '{name}'. Accounts in .env: {names}")


def cmd_init(a):
    s, db, *_ = context()
    print(f"Database ready: {s.db_path}")
    print("Accounts:", ", ".join(f"{x.name}({'/'.join(x.formats)})" for x in s.accounts) or "NONE - add ACCOUNT_1_* to .env")


def cmd_doctor(a):
    s, db, nlm, _ = context()
    ok = True

    def line(good, text):
        nonlocal ok
        ok = ok and good
        print(("[ OK ] " if good else "[FAIL] ") + text)

    line(shutil.which(s.ffmpeg) is not None or Path(s.ffmpeg).is_file(), f"ffmpeg ({s.ffmpeg})")
    line(shutil.which(s.ffprobe) is not None or Path(s.ffprobe).is_file(), f"ffprobe ({s.ffprobe})")
    line(shutil.which(s.notebooklm_bin) is not None, f"notebooklm CLI ({s.notebooklm_bin})")
    line(bool(s.accounts), f"{len(s.accounts)} NotebookLM account(s) configured")
    line(bool(s.youtube_client_id and s.youtube_client_secret), "YOUTUBE_CLIENT_ID / SECRET set")
    tok = s.tokens_dir / db.get_channel(s.channel_key)["token_file"]
    line(tok.exists(), "YouTube authorised (run: python run.py youtube-auth)")
    if s.logo_path:
        line(Path(s.logo_path).is_file(), f"logo file ({s.logo_path})")
    print("\nAll good." if ok else "\nFix the [FAIL] lines above, then run doctor again.")


def cmd_nlm_login(a):
    s, db, nlm, worker = context()
    acct = find_account(db, a.account)
    print(f"A browser window will open. Sign in with the Google account for '{acct['name']}'.")
    code = nlm.login_interactive(acct["profile"])
    if code == 0:
        try:
            nlm.check_login(acct["profile"])
            resumed = worker.mark_account_logged_in(acct["id"])
            print(f"Login verified. Resumed {resumed} paused job(s).")
        except NLMError as e:
            print(f"Warning: login check failed: {e}")
    sys.exit(code)


def cmd_nlm_check(a):
    s, db, nlm, _ = context()
    acct = find_account(db, a.account)
    try:
        nlm.check_login(acct["profile"])
    except NLMError as e:
        db.update_account(acct["id"], login_status="login_required")
        sys.exit(f"Not working: {e}\nTry: python run.py nlm-login {acct['name']}")
    db.update_account(acct["id"], login_status="ok")
    print(f"Account '{acct['name']}' is logged in and NotebookLM answered.")


def cmd_youtube_auth(a):
    s, db, *_ = context()
    up = YouTubeUploader(s, db.get_channel(s.channel_key)["token_file"])
    try:
        up.authorize_interactive()
    except YouTubeError as e:
        sys.exit(str(e))
    print("YouTube authorised. Token saved in", up.token_path)


def cmd_add_job(a):
    s, db, *_ = context()
    data = json.loads(Path(a.file).read_text(encoding="utf-8"))
    jobs = data if isinstance(data, list) else [data]
    for d in jobs:
        jid = db.create_job(s.channel_key, d, s, start_now=a.start)
        print(f"created job #{jid} ({'queued' if a.start else 'draft - approve it in the dashboard'})")


def cmd_auto_now(a):
    s, db, nlm, worker = context()
    jid = worker.create_auto_job(hint=a.hint or "")
    job = db.get_job(jid)
    print(f"created auto job #{jid} (queued): {job['title']}")
    print(f"video_prompt ({len(job['video_prompt'])} chars): {job['video_prompt']}")


def cmd_list(a):
    s, db, *_ = context()
    for j in db.list_jobs(order="id"):
        print(f"#{j['id']:<4} {j['state']:<16} {j['format']:<9} {j['title'][:60]}")


def cmd_tick(a):
    *_, worker = context()
    worker.tick()


def cmd_worker(a):
    *_, worker = context()
    try:
        worker.run_forever()
    except KeyboardInterrupt:
        pass


def _serve(s, db, worker):
    import uvicorn
    from app.web import create_app
    uvicorn.run(create_app(s, db, worker), host=s.dashboard_host, port=s.dashboard_port,
                log_level="warning")


def cmd_web(a):
    s, db, nlm, worker = context()
    print(f"Dashboard: http://{s.dashboard_host}:{s.dashboard_port}")
    _serve(s, db, worker)


def cmd_start(a):
    s, db, nlm, worker = context()
    stop = threading.Event()
    t = threading.Thread(target=worker.run_forever, args=(stop,), daemon=True, name="worker")
    t.start()
    print(f"Dashboard: http://{s.dashboard_host}:{s.dashboard_port}   (Ctrl+C to stop)")
    try:
        _serve(s, db, worker)
    finally:
        stop.set()
        t.join(timeout=10)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    for name, fn in (("init", cmd_init), ("doctor", cmd_doctor), ("youtube-auth", cmd_youtube_auth),
                     ("list", cmd_list), ("tick", cmd_tick), ("worker", cmd_worker),
                     ("web", cmd_web), ("start", cmd_start)):
        sub.add_parser(name).set_defaults(fn=fn)
    for name, fn in (("nlm-login", cmd_nlm_login), ("nlm-check", cmd_nlm_check)):
        sp = sub.add_parser(name)
        sp.add_argument("account", help="account NAME from .env, e.g. short")
        sp.set_defaults(fn=fn)
    sp = sub.add_parser("add-job")
    sp.add_argument("file")
    sp.add_argument("--start", action="store_true", help="approve immediately")
    sp.set_defaults(fn=cmd_add_job)
    sp = sub.add_parser("auto-now", help="generate & queue one AI-picked Short right now")
    sp.add_argument("--hint", default="", help="optional topic direction")
    sp.set_defaults(fn=cmd_auto_now)
    args = p.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
