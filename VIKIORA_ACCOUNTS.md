# Vikiora Video Studio — Accounts & Credentials Map

> **Security note:** Never put raw passwords, API keys, OAuth client secrets, or token files in this document.
> All live secrets stay in git-ignored local files listed below.

## Connected Accounts

| Service | Google Account | Purpose | Where Secret / Session Lives |
|---|---|---|---|
| **YouTube Data API v3** | `vikiora.official@gmail.com` | Channel owner OAuth (private uploads only) | Client ID/Secret in `.env` (`YOUTUBE_CLIENT_ID`, `YOUTUBE_CLIENT_SECRET`); OAuth token in `storage/tokens/youtube_vikiora.json` |
| **YouTube Channel** | `@vikiora.official` | Target upload channel (`vikiora`, ID `UCn4OlzdyV9aUFC7ecMVt2-A`) | Selected during `run.py youtube-auth` |
| **Gemini API** | `vikiora.official@gmail.com` | AI topic picking, `source_text`, <=850-char 3D `video_prompt`, YouTube metadata | `.env` (`GEMINI_API_KEY`, `GEMINI_MODEL=gemini-3.5-flash-lite`) |
| **NotebookLM (`short`)** | `vikiora.official@gmail.com` | Unofficial `notebooklm-py` Shorts generation (`vikiora_short` profile) | `C:\Users\Vikram\.notebooklm\profiles\vikiora_short\storage_state.json` |
| **NotebookLM (`video`)** | *(not signed in yet)* | Long-form formats (`explainer,brief,cinematic`, `vikiora_video` profile) | `C:\Users\Vikram\.notebooklm\profiles\vikiora_video\storage_state.json` |
| **Local Dashboard** | `admin` | Local web UI (`http://127.0.0.1:8000`) | Password in `.env` (`DASHBOARD_PASSWORD`) |

> **Risk tip:** Right now `vikiora.official@gmail.com` is used for both **official YouTube API** and **unofficial NotebookLM automation**. For long-term safety, consider moving `nlm-login short` (and `video`) to a separate Google account while keeping `vikiora.official@gmail.com` strictly for `youtube-auth` and Gemini API.

## Schedule & Processing Settings (`.env`)

- `AUTO_ENABLED=true` — enables scheduled AI topic/prompt/metadata generation
- `AUTO_SCHEDULE_TIMES=08:00,20:00` — local 24-hour times (generates & queues to `REVIEW`; manual Private upload stays intact)
- `AI_PROVIDER=gemini`
- `GEMINI_MODEL=gemini-3.5-flash-lite` (auto-fallbacks: `gemini-3.1-flash-lite`, `gemini-3-flash-preview`)
- `DAILY_TARGET=2`
- `TRIM_END_SECONDS=3.2` — trims NotebookLM outro card on processed video (original kept in `storage/incoming/`)

## Key Commands

```powershell
cd "d:\One Drive\OneDrive\Desktop\vikiora-studio"

# Health check
.\.venv\Scripts\python.exe run.py doctor

# Start dashboard + worker (http://127.0.0.1:8000)
.\.venv\Scripts\python.exe run.py start

# List jobs
.\.venv\Scripts\python.exe run.py list

# Generate & queue one AI-picked Short right now
.\.venv\Scripts\python.exe run.py auto-now

# Re-authorize YouTube (needed every 7 days while Google Cloud OAuth is in Testing mode)
.\.venv\Scripts\python.exe run.py youtube-auth

# Re-login / check NotebookLM accounts
.\.venv\Scripts\python.exe run.py nlm-login short
.\.venv\Scripts\python.exe run.py nlm-check short
```
