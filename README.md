# Vikiora Video Studio (VIKIORA channel · Shorts + videos)

Automates: **NotebookLM video generation → download → FFmpeg edit → thumbnail → your review → private YouTube upload.**

Everything runs on your own Windows PC. Cost: ₹0 (free tools; NotebookLM usage depends on your accounts' own limits).

> **Important honesty notes**
> - NotebookLM has **no official public API for video generation**. This app drives it through the
>   **unofficial** `notebooklm-py` library. It can break whenever Google changes NotebookLM. All
>   NotebookLM calls are in one file (`app/notebooklm.py`) so it can be swapped out.
> - Automating a Google account may be against Google's terms; accounts can be restricted. Use accounts you can afford to risk, keep volume modest, and read the terms yourself.
> - Uploads are **always private** (fixed in `app/youtube.py`). You publish manually in YouTube Studio.
> - **Not yet tested against real NotebookLM/YouTube** (the build environment had no access to them).
>   Offline tests with fakes pass. Do the "first run" checklist below before trusting it.

## What you need installed (Windows 10/11)
1. **Python 3.10+** (python.org – tick "Add Python to PATH")
2. **FFmpeg** (includes ffprobe) – e.g. `winget install Gyan.FFmpeg`, then reopen the terminal. Or put full paths in `.env`.
3. A **Google Cloud project** with *YouTube Data API v3* enabled and an **OAuth client ID of type "Desktop app"** (copy its client ID and secret into `.env`). While the app is in "Testing" mode, add your Google account as a *test user*.

## Setup (once)
1. Double-click **`start.bat`** – first run creates `.env` from `.env.example` and opens it. Fill it in (see comments inside). Save, run `start.bat` again; it installs everything.
   *(or manually: `python -m venv .venv`, `.venv\Scripts\activate`, `pip install -r requirements.txt`, `playwright install chromium`)*
2. `python run.py init`
3. `python run.py doctor` → fix any `[FAIL]` line.
4. Sign in to each NotebookLM account **once** (a browser window opens, you log in yourself – 2FA/CAPTCHA are yours to complete; no passwords are stored by this app):
   ```
   python run.py nlm-login short
   python run.py nlm-login video
   python run.py nlm-check short
   python run.py nlm-check video
   ```
5. Authorise YouTube once: `python run.py youtube-auth` (sign in as the **VIKIORA channel owner**).

## Daily use
```
python run.py start        (or double-click start.bat)
```
Open **http://127.0.0.1:8000**.
- **+ New job**: paste the title, research document, NotebookLM instructions, description, tags, category, playlist. Pick format `short` (vertical) or `explainer` / `brief` / `cinematic`. Tick *Approve now* to start automatically.
- Jobs also from a file: `python run.py add-job examples/short_job.json --start`
- The worker then does everything and puts the video in **Waiting for your review**: preview, edit details, replace thumbnail, then **Approve – upload as PRIVATE**.
- Anything needing you shows under **Needs your attention** with instructions and a **Retry** button.

## How it picks work
- Every `POLL_INTERVAL_SECONDS` the worker looks at all jobs.
- A queued job goes to an account that **supports its format**, is active, logged in, under its **daily limit**, and **not busy** (`MAX_CONCURRENT_PER_ACCOUNT`). Least-used account first.
- No more than `DAILY_TARGET` generations are started per day (0 = unlimited).
- Limit reached → account rests until tomorrow and the job moves to another eligible account.
- Generation is checked every `GENERATION_CHECK_INTERVAL_SECONDS` (no fixed 30-minute wait); the browser is not kept open.

## Never-duplicate safety
Creating a notebook, adding the source, starting generation and uploading are marked "in flight" in the database
before they run and their ids are saved the instant they exist. If the PC restarts or the app crashes in the
middle, the job is **paused for you** rather than repeated. Before re-uploading, the app checks your recent
YouTube uploads for the same title.

## YouTube fields sent on upload
title (100 chars), description (+`#Shorts` for shorts if enabled), tags, category ID, default language,
**private**, Made-for-Kids flag, playlist (after upload), custom thumbnail (after upload; custom thumbnails can
need a phone-verified channel – if it fails the video is still uploaded and the history says so).
Common category IDs: 22 People & Blogs, 24 Entertainment, 27 Education, 28 Science & Technology, 25 News & Politics.

## First-run checklist (do this before relying on it)
1. `nlm-check` passes for both accounts.
2. Create ONE short job with a tiny source text, approve it, watch `storage/logs/vikiora.log`.
3. Confirm: notebook appears in NotebookLM, the source was added, generation starts, MP4 downloads.
   If a step fails with an odd message, the raw CLI output is in the job history – send it to me.
4. Look at the end of the downloaded video; only then decide `TRIM_END_SECONDS` (check NotebookLM's terms before removing anything).
5. Upload one job; confirm it appears in YouTube Studio as **Private** with the right title/description/tags/category.

## Files
```
run.py                 command line
start.bat              one-click start (Windows)
.env.example           all settings and credentials (copy to .env)
app/config.py          settings
app/db.py              SQLite (jobs, accounts, history, daily usage, worker lock)
app/scheduler.py       the worker / state machine / recovery
app/notebooklm.py      NotebookLM wrapper (unofficial notebooklm-py)  <- swap here if it breaks
app/processing.py      FFmpeg trim + logo + thumbnails
app/youtube.py         YouTube Data API upload (private only)
app/web.py             dashboard
tests/                 offline tests (python -m pytest tests)
storage/               created at runtime: database, videos, thumbnails, logs, tokens
```

## Security
- `.env` holds your YouTube OAuth client ID/secret – never share it. It is git-ignored.
- `storage/tokens/` holds your YouTube refresh token; NotebookLM login sessions are kept by notebooklm-py in `%USERPROFILE%\.notebooklm\`. Treat both like passwords.
- The dashboard listens on 127.0.0.1 only. Set `DASHBOARD_PASSWORD` if others use the PC.
- Logs mask the configured secrets.

## Keeping it running
Windows sleep pauses everything: set *Settings → Power → Sleep = Never* while plugged in. After a restart just run `start.bat`; jobs resume from where they were.

## Later (already prepared)
Records carry a channel, accounts are config (`ACCOUNT_3_...` up to 9), and formats are per account – so
long videos, more accounts and the other channels are extensions, not rewrites.
