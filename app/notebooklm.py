"""Thin wrapper around the unofficial `notebooklm-py` command line tool.

This is the ONLY file that knows how NotebookLM is driven. If notebooklm-py
breaks or Google changes something, replace the internals here (for example
with Playwright) - nothing else in the app needs to change.

IMPORTANT: notebooklm-py is an unofficial library. It is not supported by
Google and can stop working without notice.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, Iterable

LOGIN_HINTS = (
    "auth_required", "auth not found", "not logged in", "login required", "please log in", "please login", "notebooklm login",
    "authentication", "unauthenticated", "session expired", "expired", "sign in",
    "storage_state", "cookies",
)
LIMIT_HINTS = (
    "daily limit", "limit reached", "quota", "rate limit", "too many requests",
    "exceeded", "usage limit",
)
DONE = {"completed", "complete", "done", "ready", "succeeded", "success", "finished"}
FAILED = {"failed", "error", "errored", "cancelled", "canceled"}


class NLMError(Exception):
    """The command ran and clearly FAILED. Nothing was created. Safe to retry."""


class NLMNeedsLogin(NLMError):
    """The Google login for this profile is missing or expired. Human needed."""


class NLMLimitReached(NLMError):
    """The account hit a usage limit. Nothing was created. Try another account."""


class NLMUnknownOutcome(Exception):
    """We cannot tell whether the action happened (timeout / unreadable output).
    NOT safe to blindly retry - a human should look."""


def parse_json(text: str) -> Any:
    text = text.strip()
    try:
        return json.loads(text)
    except ValueError:
        pass
    # tolerate status lines around the JSON
    for opener in ("{", "["):
        start = text.find(opener)
        end = text.rfind("}" if opener == "{" else "]")
        if start != -1 and end > start:
            try:
                return json.loads(text[start:end + 1])
            except ValueError:
                continue
    raise ValueError("no JSON found in output")


def find_key(data: Any, keys: Iterable[str]) -> Any:
    """Depth-first search; keys are tried in priority order."""
    keys = tuple(keys)
    for key in keys:
        found = _find(data, key)
        if found not in (None, ""):
            return found
    return None


def _find(data: Any, key: str) -> Any:
    if isinstance(data, dict):
        if key in data and not isinstance(data[key], (dict, list)):
            return data[key]
        for v in data.values():
            r = _find(v, key)
            if r not in (None, ""):
                return r
    elif isinstance(data, list):
        for v in data:
            r = _find(v, key)
            if r not in (None, ""):
                return r
    return None


def classify_failure(text: str) -> type[NLMError]:
    low = text.lower()
    if any(h in low for h in LOGIN_HINTS):
        return NLMNeedsLogin
    if any(h in low for h in LIMIT_HINTS):
        return NLMLimitReached
    return NLMError


class NotebookLMCLI:
    def __init__(self, binary: str = "notebooklm", default_timeout: int = 300):
        self.binary = binary
        self.default_timeout = default_timeout

    # ------------------------------------------------------------- internals
    def _run(self, profile: str, args: list[str], timeout: int | None = None) -> str:
        cmd = [self.binary, "-p", profile, *args]
        try:
            cp = subprocess.run(
                cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=timeout or self.default_timeout,
            )
        except subprocess.TimeoutExpired as e:
            raise NLMUnknownOutcome(f"'{' '.join(args[:2])}' timed out") from e
        except FileNotFoundError as e:
            raise NLMError(
                f"Cannot find '{self.binary}'. Install requirements (pip install -r "
                f"requirements.txt) or set NOTEBOOKLM_BIN in .env") from e
        if cp.returncode != 0:
            text = (cp.stdout or "") + "\n" + (cp.stderr or "")
            raise classify_failure(text)(text.strip()[-800:] or f"exit code {cp.returncode}")
        return cp.stdout or ""

    # ------------------------------------------------------------ operations
    def check_login(self, profile: str) -> None:
        """Raises NLMNeedsLogin if the saved session is not valid."""
        self._run(profile, ["list", "--json"], timeout=90)

    def create_notebook(self, profile: str, title: str) -> str:
        out = self._run(profile, ["create", title, "--json"], timeout=120)
        try:
            nb = find_key(parse_json(out), ("notebook_id", "id"))
        except ValueError:
            nb = None
        if not nb:
            raise NLMUnknownOutcome(f"notebook may have been created but id unreadable: {out[:300]}")
        return str(nb)

    def add_text_source(self, profile: str, notebook_id: str, file_path: Path, title: str) -> None:
        """Adds a .txt file as a source and waits until NotebookLM finished reading it."""
        out = self._run(profile, [
            "source", "add", str(file_path), "--type", "file", "--mime-type", "text/plain",
            "--title", title, "-n", notebook_id, "--json",
        ], timeout=300)
        source_id = None
        try:
            source_id = find_key(parse_json(out), ("source_id", "id"))
        except ValueError:
            pass
        if not source_id:
            raise NLMUnknownOutcome(f"source may have been added but id unreadable: {out[:300]}")
        # wait for processing (exit 0 = ready, 1 = failed, 2 = timeout)
        self._run(profile, ["source", "wait", str(source_id), "-n", notebook_id,
                            "--timeout", "300", "--json"], timeout=360)

    def start_generation(self, profile: str, notebook_id: str, fmt: str,
                         prompt_file: Path, language: str) -> str:
        out = self._run(profile, [
            "generate", "video", "--format", fmt, "--prompt-file", str(prompt_file),
            "--language", language, "-n", notebook_id, "--no-wait", "--json",
        ], timeout=300)
        try:
            data = parse_json(out)
        except ValueError:
            data = None
        task_id = find_key(data, ("task_id", "artifact_id", "id")) if data is not None else None
        if not task_id:
            raise NLMUnknownOutcome(f"generation may have started but task id unreadable: {out[:300]}")
        return str(task_id)

    def poll(self, profile: str, notebook_id: str, task_id: str) -> str:
        """Returns 'completed', 'failed' or 'running'."""
        out = self._run(profile, ["artifact", "poll", task_id, "-n", notebook_id, "--json"],
                        timeout=120)
        try:
            status = find_key(parse_json(out), ("status", "state"))
        except ValueError:
            status = None
        if not status:
            raise NLMError(f"cannot read status from: {out[:300]}")
        s = str(status).strip().lower().replace("-", "_")
        if s in DONE:
            return "completed"
        if s in FAILED:
            return "failed"
        return "running"

    def download_video(self, profile: str, notebook_id: str, task_id: str, out_path: Path) -> Path:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        self._run(profile, [
            "download", "video", str(out_path), "-n", notebook_id, "-a", task_id,
            "--force", "--json",
        ], timeout=900)
        if not out_path.exists() or out_path.stat().st_size == 0:
            raise NLMError("download command finished but the file is missing or empty")
        return out_path

    def login_interactive(self, profile: str) -> int:
        """Opens the browser login window (you sign in once). Returns exit code."""
        return subprocess.call([self.binary, "-p", profile, "login"])
