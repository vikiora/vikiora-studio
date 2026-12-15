"""Job states. Deliberately small - every state has exactly one owner."""

DRAFT = "DRAFT"                    # created, waiting for your approval
QUEUED = "QUEUED"                  # approved, waiting for a free account
STARTING = "STARTING"              # creating notebook / adding source / starting generation
GENERATING = "GENERATING"          # NotebookLM is rendering; we poll
DOWNLOADING = "DOWNLOADING"
PROCESSING = "PROCESSING"          # ffmpeg trim / logo / thumbnail
REVIEW = "REVIEW"                  # YOUR turn: preview, edit metadata, approve
UPLOAD_QUEUED = "UPLOAD_QUEUED"    # you approved; waiting for the uploader
UPLOADING = "UPLOADING"
UPLOADED = "UPLOADED"              # done - private video on YouTube
NEEDS_ATTENTION = "NEEDS_ATTENTION"  # paused, needs a human (login, CAPTCHA, unclear outcome...)
FAILED = "FAILED"                  # gave up
REJECTED = "REJECTED"              # you rejected it in review

ALL = (DRAFT, QUEUED, STARTING, GENERATING, DOWNLOADING, PROCESSING, REVIEW,
       UPLOAD_QUEUED, UPLOADING, UPLOADED, NEEDS_ATTENTION, FAILED, REJECTED)

# States the worker acts on.
WORKER_STATES = (QUEUED, STARTING, GENERATING, DOWNLOADING, PROCESSING,
                 UPLOAD_QUEUED, UPLOADING)

# States that occupy a NotebookLM account.
ACCOUNT_BUSY_STATES = (STARTING, GENERATING)

FINAL = (UPLOADED, FAILED, REJECTED)
