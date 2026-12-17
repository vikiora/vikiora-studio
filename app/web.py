"""Local dashboard (FastAPI). Runs on 127.0.0.1 only by default."""
from __future__ import annotations

import html
import json
import re
import secrets
from pathlib import Path

from fastapi import Depends, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials

from . import states as S
from .config import VALID_FORMATS, Settings
from .db import DB
from .scheduler import Worker

CSS = """
body{font-family:system-ui,Segoe UI,Arial,sans-serif;margin:0;background:#f5f6f8;color:#1c1e21}
header{background:#14171f;color:#fff;padding:14px 24px;display:flex;gap:24px;align-items:center}
header a{color:#cfd6e4;text-decoration:none} header b{font-size:18px}
main{max-width:1150px;margin:20px auto;padding:0 16px}
.card{background:#fff;border-radius:10px;padding:16px 18px;margin-bottom:16px;box-shadow:0 1px 3px #0001}
h2{margin:0 0 10px;font-size:16px}
table{width:100%;border-collapse:collapse;font-size:14px}
th,td{text-align:left;padding:7px 8px;border-bottom:1px solid #eceef2;vertical-align:top}
.pill{display:inline-block;padding:2px 9px;border-radius:99px;font-size:12px;background:#e8ebf1}
.NEEDS_ATTENTION,.FAILED{background:#fde2e2;color:#8a1c1c}.REVIEW{background:#fff3cd;color:#7a5b00}
.UPLOADED{background:#d9f2e0;color:#17612d}.GENERATING,.STARTING,.DOWNLOADING,.PROCESSING,.UPLOADING{background:#dbe8ff;color:#1b4aa0}
.stats{display:flex;flex-wrap:wrap;gap:10px}.stat{background:#fff;border-radius:10px;padding:10px 16px;min-width:110px;box-shadow:0 1px 3px #0001}
.stat b{font-size:22px;display:block}
input,textarea,select{width:100%;padding:7px;border:1px solid #cfd4dc;border-radius:6px;font:inherit;box-sizing:border-box}
textarea{min-height:110px} label{display:block;margin:10px 0 3px;font-weight:600;font-size:13px}
button{background:#2457d6;color:#fff;border:0;padding:8px 16px;border-radius:6px;cursor:pointer;font:inherit}
button.red{background:#c0392b}button.grey{background:#6b7280}.row{display:flex;gap:12px}.row>*{flex:1}
a.btn{display:inline-block;background:#2457d6;color:#fff;padding:7px 14px;border-radius:6px;text-decoration:none;font-size:14px}
a.btn.grey{background:#6b7280}
.cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(310px,1fr));gap:14px}
.acct-card{background:#fff;border-radius:10px;padding:16px 18px;box-shadow:0 1px 3px #0001;border:1px solid #e7eaf0;display:flex;flex-direction:column;justify-content:space-between;gap:10px}
.acct-card h3{margin:0;font-size:17px;display:flex;justify-content:space-between;align-items:center}
.acct-card .meta{font-size:13px;color:#556;line-height:1.5}
.ok{background:#d9f2e0;color:#17612d}.login_required{background:#fde2e2;color:#8a1c1c}
.warn{background:#fff3cd;border-left:4px solid #e0a800;padding:10px 14px;border-radius:6px;margin-bottom:12px}
.err{background:#fde2e2;border-left:4px solid #c0392b;padding:10px 14px;border-radius:6px;margin-bottom:12px}
video{max-width:100%;max-height:520px;border-radius:8px;background:#000}img.th{max-width:240px;border-radius:6px}
small{color:#667}
"""


def esc(x) -> str:
    return html.escape("" if x is None else str(x))


def page(title: str, body: str, refresh: bool = False) -> HTMLResponse:
    meta = '<meta http-equiv="refresh" content="30">' if refresh else ""
    return HTMLResponse(f"""<!doctype html><html><head><meta charset="utf-8">{meta}
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{esc(title)}</title>
<style>{CSS}</style></head><body>
<header><b>VIKIORA Studio</b><a href="/">Accounts</a><a href="/jobs">All Jobs</a><a href="/jobs/new">+ New job</a><a href="/upload">Upload Video</a></header>
<main>{body}</main></body></html>""")


def create_app(settings: Settings, db: DB, worker: Worker) -> FastAPI:
    app = FastAPI(title="Vikiora Studio", docs_url=None, redoc_url=None, openapi_url=None)
    security = HTTPBasic(auto_error=False)

    def auth(creds: HTTPBasicCredentials | None = Depends(security)):
        if not settings.dashboard_password:
            return
        ok = creds is not None and creds.username == "admin" and \
            secrets.compare_digest(creds.password, settings.dashboard_password)
        if not ok:
            raise HTTPException(401, "Login required", headers={"WWW-Authenticate": "Basic"})

    dep = [Depends(auth)]

    # ------------------------------------------------------------- dashboard (account cards)
    @app.get("/", dependencies=dep, response_class=HTMLResponse)
    def home(login_started: str = ""):
        accounts = db.accounts()
        all_jobs = db.list_jobs(order="id DESC")
        cards_html = ""
        for a in accounts:
            ajobs = [j for j in all_jobs if j["account_id"] == a["id"]]
            att_cnt = sum(1 for j in ajobs if j["state"] == S.NEEDS_ATTENTION)
            rev_cnt = sum(1 for j in ajobs if j["state"] == S.REVIEW)
            act_cnt = sum(1 for j in ajobs if j["state"] in (S.STARTING, S.GENERATING, S.DOWNLOADING, S.PROCESSING, S.UPLOADING, S.UPLOAD_QUEUED))
            up_cnt = sum(1 for j in ajobs if j["state"] == S.UPLOADED)
            email_line = f'<div><b>Email:</b> {esc(a["email"])}</div>' if a["email"] else ""
            st_cls = "login_required" if a["login_status"] == "login_required" else ("ok" if a["login_status"] == "ok" else "")
            cards_html += (
                f'<div class="acct-card"><div>'
                f'<h3><span>{esc(a["name"])}</span><span class="pill {st_cls}">{esc(a["login_status"])}</span></h3>'
                f'<div class="meta">{email_line}'
                f'<div><b>Formats:</b> {esc(a["formats"])} &middot; <b>Profile:</b> {esc(a["profile"])}</div>'
                f'<div><b>Today:</b> {db.usage_today(a["id"])} / {a["daily_limit"]} &middot; '
                f'<b>Jobs:</b> {act_cnt} active, {rev_cnt} review, {att_cnt} attention, {up_cnt} uploaded</div>'
                f'</div></div>'
                f'<div><a class="btn" href="/accounts/{a["id"]}">Open {esc(a["name"])} &rarr;</a></div>'
                f'</div>')

        unassigned_cnt = sum(1 for j in all_jobs if j["account_id"] is None)
        cards_html += (
            f'<div class="acct-card"><div>'
            f'<h3><span>All Jobs</span><span class="pill">{len(all_jobs)}</span></h3>'
            f'<div class="meta"><div>View all Shorts &amp; Long Videos across every account.</div>'
            f'<div><b>Unassigned / Queued:</b> {unassigned_cnt}</div></div></div>'
            f'<div><a class="btn grey" href="/jobs">Open All Jobs &rarr;</a></div></div>'
        )
        banner = (f'<div class="warn">Browser login window opened for <b>{esc(login_started)}</b>. '
                  'Complete Google sign-in in that window — paused jobs will resume automatically.</div>'
                  if login_started else "")
        body = f'{banner}<div class="cards">{cards_html}</div>'
        return page("Accounts", body, refresh=True)

    # --------------------------------------------------------- account detail
    @app.get("/accounts/{account_id}", dependencies=dep, response_class=HTMLResponse)
    def account_detail(account_id: int, login_started: str = ""):
        try:
            a = db.get_account(account_id)
        except KeyError:
            raise HTTPException(404, "no such account")
        jobs = [j for j in db.list_jobs(order="id DESC") if j["account_id"] == account_id]
        running = worker.is_login_running(account_id)
        btn_cls = "red" if a["login_status"] == "login_required" else "grey"
        btn_lbl = "Logging in..." if running else f"Re-login ({a['email'] or a['name']})"
        dis = "disabled" if running else ""
        first_fmt = (a["formats"].split(",")[0] or "short").strip()
        banner = (f'<div class="warn">Browser login window opened for <b>{esc(login_started)}</b>. '
                  'Complete Google sign-in in that window — paused jobs will resume automatically.</div>'
                  if login_started else "")
        email_txt = f" ({esc(a['email'])})" if a["email"] else ""
        st_cls = "login_required" if a["login_status"] == "login_required" else ("ok" if a["login_status"] == "ok" else "")
        header_card = (
            f'<div class="card"><h2>{esc(a["name"])}{email_txt} '
            f'<span class="pill {st_cls}">{esc(a["login_status"])}</span></h2>'
            f'<small>Profile: {esc(a["profile"])} &middot; Formats: {esc(a["formats"])} &middot; '
            f'Today: {db.usage_today(account_id)} / {a["daily_limit"]}</small><br><br>'
            f'<form method="post" action="/accounts/{account_id}/login" style="display:inline-block;margin-right:8px">'
            f'<input type="hidden" name="next" value="/accounts/{account_id}">'
            f'<button class="{btn_cls}" {dis}>{btn_lbl}</button></form>'
            f'<a class="btn" href="/jobs/new?format={esc(first_fmt)}">+ New {esc(first_fmt)} job</a>'
            + (f'<div class="err" style="margin-top:10px">{esc(a["last_error"])}</div>' if a["last_error"] else "")
            + "</div>"
        )
        att = [j for j in jobs if j["state"] == S.NEEDS_ATTENTION]
        att_html = ""
        if att:
            rows = "".join(f'<tr><td><a href="/jobs/{j["id"]}">#{j["id"]} {esc(j["title"])}</a></td>'
                           f'<td>{esc(j["error"])}</td></tr>' for j in att)
            att_html = f'<div class="card"><h2>Needs your attention</h2><table>{rows}</table></div>'
        rev = [j for j in jobs if j["state"] == S.REVIEW]
        rev_html = ""
        if rev:
            rows = "".join(f'<tr><td><a href="/jobs/{j["id"]}">#{j["id"]} {esc(j["title"])}</a></td>'
                           f'<td>{esc(j["format"])}</td></tr>' for j in rev)
            rev_html = f'<div class="card"><h2>Waiting for your review</h2><table>{rows}</table></div>'
        job_rows = "".join(
            f'<tr><td><a href="/jobs/{j["id"]}">#{j["id"]}</a></td><td>{esc(j["title"])}</td>'
            f'<td>{esc(j["format"])}</td><td><span class="pill {j["state"]}">{j["state"]}</span></td>'
            f'<td>{esc(j["updated_at"])}</td></tr>' for j in jobs[:60]
        ) or '<tr><td colspan="5"><small>No jobs for this account yet.</small></td></tr>'
        jobs_card = (f'<div class="card"><h2>Jobs for {esc(a["name"])} ({len(jobs)})</h2>'
                     f'<table><tr><th>ID</th><th>Title</th><th>Format</th><th>State</th><th>Updated</th></tr>'
                     f'{job_rows}</table></div>')
        return page(f"Account: {a['name']}", f"{banner}{header_card}{att_html}{rev_html}{jobs_card}", refresh=True)

    # --------------------------------------------------------------- all jobs
    @app.get("/jobs", dependencies=dep, response_class=HTMLResponse)
    def all_jobs_page(account: str = ""):
        counts = db.counts_by_state()
        accounts = db.accounts()
        acc_map = {a["id"]: a["name"] for a in accounts}
        stats = "".join(
            f'<div class="stat"><b>{counts.get(st, 0)}</b>{st.replace("_", " ").title()}</div>'
            for st in (S.DRAFT, S.QUEUED, S.GENERATING, S.PROCESSING, S.REVIEW, S.UPLOAD_QUEUED,
                       S.UPLOADED, S.NEEDS_ATTENTION, S.FAILED))
        all_jobs = db.list_jobs(order="id DESC")
        if account == "unassigned":
            filtered_jobs = [j for j in all_jobs if j["account_id"] is None]
        elif account:
            filtered_jobs = [j for j in all_jobs if str(j["account_id"] or "") == account]
        else:
            filtered_jobs = all_jobs

        def _job_rows(items, show_fmt: bool) -> str:
            out = ""
            for j in items[:60]:
                acct_lbl = acc_map.get(j["account_id"], "unassigned")
                fmt_td = f'<td>{esc(j["format"])}</td>' if show_fmt else ""
                out += (
                    f'<tr><td><a href="/jobs/{j["id"]}">#{j["id"]}</a></td>'
                    f'<td>{esc(j["title"])}</td>{fmt_td}'
                    f'<td><span class="pill">{esc(acct_lbl)}</span></td>'
                    f'<td><span class="pill {j["state"]}">{j["state"]}</span></td>'
                    f'<td>{esc(j["updated_at"])}</td></tr>')
            return out or '<tr><td colspan="6"><small>No jobs in this section.</small></td></tr>'

        short_jobs = [j for j in filtered_jobs if j["format"] == "short"]
        long_jobs = [j for j in filtered_jobs if j["format"] != "short"]

        def _pill_link(val: str, label: str) -> str:
            active = " style='background:#2457d6;color:#fff;text-decoration:none;margin-right:6px'" if account == val else " style='text-decoration:none;margin-right:6px'"
            href = "/jobs" if not val else f"/jobs?account={val}"
            return f'<a class="pill"{active} href="{href}">{esc(label)}</a>'

        filter_bar = '<div style="margin-bottom:12px"><b>Filter by account:</b> ' + _pill_link("", "All")
        for a in accounts:
            filter_bar += _pill_link(str(a["id"]), f"{a['name']} ({a['formats']})")
        filter_bar += _pill_link("unassigned", "Unassigned") + "</div>"

        body = (
            f'<div class="stats">{stats}</div><br>{filter_bar}'
            f'<div class="card"><h2>Shorts ({len(short_jobs)})</h2><table><tr><th>ID</th><th>Title</th>'
            f'<th>Account</th><th>State</th><th>Updated</th></tr>{_job_rows(short_jobs, False)}</table></div>'
            f'<div class="card"><h2>Long Videos ({len(long_jobs)})</h2><table><tr><th>ID</th><th>Title</th>'
            f'<th>Format</th><th>Account</th><th>State</th><th>Updated</th></tr>{_job_rows(long_jobs, True)}</table></div>')
        return page("All Jobs", body, refresh=True)

    # ----------------------------------------------------------- upload video
    @app.get("/upload", dependencies=dep, response_class=HTMLResponse)
    def upload_form(saved: str = ""):
        banner = (f'<div class="warn">Saved <b>{esc(saved)}</b>. The worker will process &amp; queue it within ~{settings.poll_interval}s.</div>'
                  if saved else "")
        shorts_info = esc(str(settings.shorts_dir or "disabled"))
        body = f"""{banner}<div class="card"><h2>Upload a local video</h2>
<small>Drops directly into <code>{shorts_info}</code> (no cloud storage).</small>
<form method="post" action="/upload" enctype="multipart/form-data">
<label>Mode</label>
<select name="mode">
  <option value="raw">NotebookLM Raw (edit: trim + remove watermark + VIKIORA logo → ready-to-upload → Private)</option>
  <option value="direct">NotebookLM Direct (no edit → Private upload)</option>
  <option value="ready">Already Edited (AI title/description/tags → Private upload)</option>
</select>
<label>Topic / Title hint (optional — uses filename if blank)</label>
<input name="topic" placeholder="e.g. Why This Jellyfish Will Never Die">
<label>Video file (.mp4)</label>
<input type="file" name="file" accept="video/mp4,.mp4" required>
<br><br><button>Upload &amp; queue</button></form></div>"""
        return page("Upload Video", body)

    @app.post("/upload", dependencies=dep)
    async def upload_save(mode: str = Form("raw"), topic: str = Form(""),
                          file: UploadFile = File(...)):
        if not settings.shorts_dir:
            raise HTTPException(400, "SHORTS_DIR is disabled in .env")
        settings.ensure_dirs()
        target_dir = {
            "raw": settings.shorts_raw_dir,
            "direct": settings.shorts_direct_dir,
            "ready": settings.shorts_ready_dir,
        }.get(mode)
        if target_dir is None:
            raise HTTPException(400, "invalid mode")
        orig = Path(file.filename or "video.mp4")
        stem = re.sub(r"[^A-Za-z0-9 _-]+", "", topic.strip() or orig.stem).strip().replace(" ", "-")[:80] or "video"
        dest = target_dir / f"{stem}.mp4"
        n = 1
        while dest.exists():
            dest = target_dir / f"{stem}-{n}.mp4"
            n += 1
        tmp = target_dir / f".{dest.name}.part"
        with tmp.open("wb") as out:
            while chunk := await file.read(1024 * 1024):
                out.write(chunk)
        tmp.replace(dest)
        return RedirectResponse(f"/upload?saved={dest.parent.name}/{dest.name}", status_code=303)

    # ---------------------------------------------------------------- new job
    @app.get("/jobs/new", dependencies=dep, response_class=HTMLResponse)
    def new_form(format: str = ""):
        fmt_opts = "".join(
            f'<option{" selected" if f == format else ""}>{f}</option>' for f in VALID_FORMATS
        )
        body = f"""<div class="card"><h2>New video job ({esc(settings.channel_name)})</h2>
<form method="post" action="/jobs">
<div class="row"><div><label>YouTube title</label><input name="title" required maxlength="100"></div>
<div><label>Format</label><select name="format">{fmt_opts}</select></div></div>
<label>Research / source document (goes into NotebookLM as the source)</label>
<textarea name="source_text" required style="min-height:200px"></textarea>
<label>NotebookLM video instructions (the customisation prompt)</label>
<textarea name="video_prompt" required></textarea>
<label>YouTube description</label><textarea name="description"></textarea>
<div class="row"><div><label>Tags (comma separated)</label><input name="tags"></div>
<div><label>Category ID</label><input name="category_id" value="{esc(settings.default_category_id)}"></div>
<div><label>Playlist ID (optional)</label><input name="playlist_id"></div>
<div><label>Language</label><input name="language" value="{esc(settings.default_language)}"></div></div>
<label><input type="checkbox" name="branding" value="1" checked style="width:auto"> Add channel logo</label>
<label><input type="checkbox" name="made_for_kids" value="1" style="width:auto"> Made for kids</label>
<label><input type="checkbox" name="start_now" value="1" checked style="width:auto"> Approve now (start automatically)</label>
<br><button>Create job</button></form></div>"""
        return page("New job", body)

    @app.post("/jobs", dependencies=dep)
    def create(title: str = Form(...), format: str = Form(...), source_text: str = Form(...),
               video_prompt: str = Form(...), description: str = Form(""), tags: str = Form(""),
               category_id: str = Form(""), playlist_id: str = Form(""), language: str = Form(""),
               branding: str = Form(""), made_for_kids: str = Form(""), start_now: str = Form("")):
        try:
            jid = db.create_job(settings.channel_key, dict(
                title=title, format=format, source_text=source_text, video_prompt=video_prompt,
                description=description, tags=tags, category_id=category_id, playlist_id=playlist_id,
                language=language, branding=bool(branding), made_for_kids=bool(made_for_kids)),
                settings, start_now=bool(start_now))
        except ValueError as e:
            raise HTTPException(400, str(e))
        return RedirectResponse(f"/jobs/{jid}", status_code=303)

    # ------------------------------------------------------------- job detail
    @app.get("/jobs/{job_id}", dependencies=dep, response_class=HTMLResponse)
    def detail(job_id: int, login_started: str = ""):
        try:
            j = db.get_job(job_id)
        except KeyError:
            raise HTTPException(404, "no such job")
        st = j["state"]
        parts = []
        if login_started:
            parts.append(f'<div class="warn">Browser login window opened for <b>{esc(login_started)}</b>. '
                         'Complete Google sign-in there — this job will resume automatically.</div>')
        parts.append(f'<div class="card"><h2>#{j["id"]} {esc(j["title"])} '
                     f'<span class="pill {st}">{st}</span></h2>'
                     f'<small>{esc(j["format"])} · {esc(j["language"])} · '
                     f'notebook {esc(j["notebook_id"] or "-")} · task {esc(j["task_id"] or "-")}</small></div>')
        if st == S.NEEDS_ATTENTION:
            relogin_html = ""
            if j["account_id"] and "login" in (j["error"] or "").lower():
                relogin_html = (f'<form method="post" action="/accounts/{j["account_id"]}/login" '
                                f'style="margin-bottom:12px"><input type="hidden" name="next" value="/jobs/{job_id}">'
                                '<button>Re-login in browser &amp; auto-resume</button></form>')
            parts.append(f'<div class="err"><b>Needs you:</b> {esc(j["error"])}</div>'
                         f'<div class="card"><h2>Resume</h2>{relogin_html}'
                         f'<form method="post" action="/jobs/{job_id}/action">'
                         '<input type="hidden" name="action" value="retry">'
                         '<label>Notebook ID (only if you found one in NotebookLM)</label><input name="notebook_id">'
                         '<label><input type="checkbox" name="source_added" value="1" style="width:auto"> '
                         'the research source is already in the notebook</label>'
                         '<label>Task ID (only if a video is already generating)</label><input name="task_id">'
                         '<br><button>Retry / continue</button></form>'
                         f'<form method="post" action="/jobs/{job_id}/action" style="margin-top:8px">'
                         '<input type="hidden" name="action" value="requeue"><button class="grey">'
                         'Start again from the beginning</button></form></div>')
        if st in (S.REVIEW, S.UPLOAD_QUEUED, S.UPLOADED) and j["processed_path"]:
            parts.append(f'<div class="card"><h2>Preview</h2><video controls src="/media/{job_id}/video"></video>'
                         + (f'<p><img class="th" src="/media/{job_id}/thumb"></p>' if j["thumbnail_path"] else "")
                         + (f'<p>Info: {esc(j["video_info"])}</p>' if j["video_info"] else "") + "</div>")
        if st == S.UPLOADED:
            parts.append(f'<div class="card"><h2>Uploaded (private)</h2><a href="{esc(j["youtube_url"])}" '
                         f'target="_blank">{esc(j["youtube_url"])}</a><br><small>Open YouTube Studio to '
                         'publish it when you are happy.</small></div>')
        actions = []
        if st == S.DRAFT:
            actions.append(("approve_draft", "Approve & start", ""))
        if st == S.REVIEW:
            actions.append(("approve_upload", "Approve - upload as PRIVATE", ""))
        if st in (S.REVIEW, S.UPLOAD_QUEUED, S.UPLOADED) and j["raw_path"]:
            lbl = "Re-process & re-upload" if st == S.UPLOADED else "Re-process video"
            actions.append(("reprocess", lbl, "grey"))
        if st in (S.REVIEW, S.DRAFT, S.QUEUED):
            actions.append(("reject", "Reject", "red"))
        if actions:
            parts.append('<div class="card">' + "".join(
                f'<form method="post" action="/jobs/{job_id}/action" style="display:inline-block;margin-right:8px">'
                f'<input type="hidden" name="action" value="{a}"><button class="{c}">{lbl}</button></form>'
                for a, lbl, c in actions) + "</div>")
        if st in (S.DRAFT, S.QUEUED, S.REVIEW, S.NEEDS_ATTENTION, S.UPLOAD_QUEUED):
            tags = ", ".join(json.loads(j["tags"] or "[]"))
            parts.append(f"""<div class="card"><h2>YouTube details</h2>
<form method="post" action="/jobs/{job_id}/metadata">
<label>Title</label><input name="title" value="{esc(j['title'])}" maxlength="100">
<label>Description</label><textarea name="description">{esc(j['description'])}</textarea>
<div class="row"><div><label>Tags</label><input name="tags" value="{esc(tags)}"></div>
<div><label>Category ID</label><input name="category_id" value="{esc(j['category_id'])}"></div>
<div><label>Playlist ID</label><input name="playlist_id" value="{esc(j['playlist_id'])}"></div></div>
<label><input type="checkbox" name="made_for_kids" value="1" {'checked' if j['made_for_kids'] else ''}
 style="width:auto"> Made for kids</label><br><button>Save details</button></form></div>""")
        if st == S.REVIEW:
            parts.append(f'<div class="card"><h2>Replace thumbnail</h2><form method="post" '
                         f'action="/jobs/{job_id}/thumbnail" enctype="multipart/form-data">'
                         '<input type="file" name="file" accept="image/jpeg,image/png"><br><br>'
                         '<button class="grey">Upload thumbnail</button></form></div>')
        ev = "".join(f'<tr><td>{esc(e["ts"])}</td><td>{esc(e["to_state"])}</td><td>{esc(e["message"])}</td></tr>'
                     for e in db.events(job_id))
        parts.append(f'<div class="card"><h2>History</h2><table>{ev}</table></div>')
        return page(f"Job {job_id}", "".join(parts))

    @app.post("/accounts/{account_id}/login", dependencies=dep)
    def account_login(account_id: int, next: str = Form("/")):
        try:
            acct = db.get_account(account_id)
        except KeyError:
            raise HTTPException(404, "no such account")
        worker.start_interactive_login(account_id)
        target = next if next.startswith("/") else "/"
        sep = "&" if "?" in target else "?"
        return RedirectResponse(f"{target}{sep}login_started={acct['name']}", status_code=303)

    @app.post("/jobs/{job_id}/action", dependencies=dep)
    def action(job_id: int, action: str = Form(...), notebook_id: str = Form(""),
               task_id: str = Form(""), source_added: str = Form("")):
        msg = worker.apply_action(job_id, action, notebook_id=notebook_id, task_id=task_id,
                                  source_added=bool(source_added))
        if msg != "ok":
            raise HTTPException(400, msg)
        return RedirectResponse(f"/jobs/{job_id}", status_code=303)

    @app.post("/jobs/{job_id}/metadata", dependencies=dep)
    def metadata(job_id: int, title: str = Form(...), description: str = Form(""),
                 tags: str = Form(""), category_id: str = Form("22"), playlist_id: str = Form(""),
                 made_for_kids: str = Form("")):
        j = db.get_job(job_id)
        if j["state"] in (S.UPLOADING, S.UPLOADED, S.REJECTED, S.FAILED):
            raise HTTPException(400, "details can no longer be changed")
        tag_list = [t.strip() for t in tags.split(",") if t.strip()]
        db.update_job(job_id, title=title.strip()[:100], description=description,
                      tags=json.dumps(tag_list, ensure_ascii=False), category_id=category_id.strip() or "22",
                      playlist_id=playlist_id.strip(), made_for_kids=int(bool(made_for_kids)))
        db.add_event(job_id, "details edited by you")
        return RedirectResponse(f"/jobs/{job_id}", status_code=303)

    @app.post("/jobs/{job_id}/thumbnail", dependencies=dep)
    async def thumbnail(job_id: int, file: UploadFile = File(...)):
        from PIL import Image
        import io
        data = await file.read()
        try:
            img = Image.open(io.BytesIO(data)).convert("RGB")
        except Exception:
            raise HTTPException(400, "that file is not a valid image")
        out = settings.thumbs_dir / f"job{job_id}_custom.jpg"
        q = 92
        while True:
            img.save(out, "JPEG", quality=q, optimize=True)
            if out.stat().st_size <= 1_900_000 or q <= 50:
                break
            q -= 8
        db.update_job(job_id, thumbnail_path=str(out), thumbnail_uploaded=0)
        db.add_event(job_id, "thumbnail replaced by you")
        return RedirectResponse(f"/jobs/{job_id}", status_code=303)

    # ------------------------------------------------------------------ media
    @app.get("/media/{job_id}/{kind}", dependencies=dep)
    def media(job_id: int, kind: str):
        j = db.get_job(job_id)
        path = {"video": j["processed_path"], "thumb": j["thumbnail_path"]}.get(kind)
        if not path or not Path(path).is_file():
            raise HTTPException(404, "file not available")
        return FileResponse(path)

    return app
