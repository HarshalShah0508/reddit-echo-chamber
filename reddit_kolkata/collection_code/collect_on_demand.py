"""On-demand single-subreddit collection, driven as a background subprocess so a slow or
flaky Arctic Shift run never blocks the calling process (e.g. a Streamlit request).

Reuses run_pipeline.py and convert_to_parquet.py exactly as their existing CLI contracts --
no changes to either. This module's own __main__ runs them in sequence (parquet conversion
only on success) so no shell is ever involved: arguments go to the child as an argv list.
"""
from __future__ import annotations

import fcntl
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from dateutil.relativedelta import relativedelta

from . import config, date_utils, jsonl_utils

# One job at a time: every job rebuilds the shared processed/ tables and collection_state.csv,
# so two running together would overwrite each other's work.
MAX_CONCURRENT_JOBS = 1
_active_processes: list[subprocess.Popen] = []

# One <slug>.json per job, so status survives page refreshes and is visible to everyone.
JOBS_DIR = config.LOGS_DIR / "jobs"
# Held by the running job; also stops a second dashboard process from writing concurrently.
LOCK_PATH = config.DATA_ROOT / ".pipeline.lock"

# Reddit names: 3-21 chars of [A-Za-z0-9_] (a few legacy 2-char ones exist). Anything else
# never reaches the filesystem (log path, raw/ dir) or the child process argv.
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_]{1,20}$")

# Kill a collection that runs longer than this.
JOB_TIMEOUT_S = 2 * 60 * 60


def _valid_slug(subreddit: str) -> str:
    slug = config.slugify(subreddit)
    if not _SLUG_RE.fullmatch(slug):
        raise ValueError(f"Invalid subreddit name: {subreddit!r}")
    return slug


def status(subreddit: str) -> str:
    """'ready' (queryable now), 'raw_only' (collected but not converted to parquet yet),
    or 'uncollected'."""
    slug = _valid_slug(subreddit)
    if any((config.POSTS_PARQUET_DIR / f"subreddit={slug}").glob("month=*")):
        return "ready"
    if (config.RAW_DIR / slug).is_dir():
        return "raw_only"
    return "uncollected"


def log_path(slug: str) -> Path:
    return config.LOGS_DIR / f"ondemand_{_valid_slug(slug)}.log"


def _job_path(slug: str) -> Path:
    return JOBS_DIR / f"{slug}.json"


def _pid_alive(pid) -> bool:
    try:
        os.kill(int(pid), 0)
    except (ProcessLookupError, TypeError, ValueError):
        return False
    except PermissionError:
        return True
    return True


def list_jobs() -> list[dict]:
    """All known jobs, newest first. Each has slug, state ('running'|'done'|'failed'),
    started_at, finished_at, pid. A 'running' job whose process is gone (server restart,
    kill) is reported and saved as 'failed'."""
    # poll() reaps finished children, which would otherwise still look alive as zombies.
    _active_processes[:] = [p for p in _active_processes if p.poll() is None]
    jobs = []
    for path in JOBS_DIR.glob("*.json"):
        try:
            job = jsonl_utils.read_json(path)
        except (OSError, ValueError):
            continue
        if job.get("state") == "running" and not _pid_alive(job.get("pid")):
            job = jsonl_utils.read_json(path)  # it may have just finished
            if job.get("state") == "running":
                job.update(state="failed", finished_at=time.time())
                jsonl_utils.write_json_atomic(path, job)
        jobs.append(job)
    return sorted(jobs, key=lambda j: j.get("started_at", 0), reverse=True)


def launch(subreddit: str, months_back: int = 3) -> dict | None:
    """Start collection + parquet conversion for `subreddit` in the background.

    Works both for a new subreddit and to update an existing one (only months not already
    marked complete are fetched). Returns the job record, or None if a job is already running.
    """
    slug = _valid_slug(subreddit)
    running = [j for j in list_jobs() if j.get("state") == "running"]
    if len(running) >= MAX_CONCURRENT_JOBS:
        return None

    months_back = max(1, min(int(months_back), 12))
    start_date = (date_utils.today_utc() - relativedelta(months=months_back)).isoformat()

    with log_path(slug).open("w") as log_fh:  # child holds its own copy of the descriptor
        process = subprocess.Popen(
            [sys.executable, "-m", "reddit_kolkata.collection_code.collect_on_demand", slug, start_date],
            cwd=config.ROOT.parent,
            stdin=subprocess.DEVNULL,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    _active_processes.append(process)
    job = {"slug": slug, "state": "running", "started_at": time.time(), "finished_at": None, "pid": process.pid}
    jsonl_utils.write_json_atomic(_job_path(slug), job)
    return job


def tail_log(log_path: Path, n: int = 15) -> str:
    if not log_path.exists():
        return ""
    lines = log_path.read_text(errors="replace").splitlines()
    return "\n".join(lines[-n:])


def _finish_job(slug: str, code: int) -> None:
    path = _job_path(slug)
    job = jsonl_utils.read_json(path) if path.exists() else {"slug": slug, "started_at": time.time()}
    job.update(state="done" if code == 0 else "failed", finished_at=time.time(), pid=os.getpid())
    jsonl_utils.write_json_atomic(path, job)


def _run_job(slug: str, start_date: str) -> int:
    """Child-process entry point: run the steps under the pipeline lock, record the result."""
    slug = _valid_slug(slug)
    code = 1
    try:
        with open(LOCK_PATH, "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            code = _run_steps(slug, start_date)
    finally:
        _finish_job(slug, code)
    return code


def _run_steps(slug: str, start_date: str) -> int:
    """Collect, then convert to parquet only if collection worked."""
    py = sys.executable
    steps = [
        [py, "-m", "reddit_kolkata.collection_code.run_pipeline",
         "--subreddit", slug, "--start-date", start_date, "--source", "arcticshift"],
        [py, "-m", "reddit_kolkata.collection_code.convert_to_parquet", "--dataset", "both"],
    ]
    for argv in steps:
        try:
            code = subprocess.run(argv, timeout=JOB_TIMEOUT_S).returncode
        except subprocess.TimeoutExpired:
            print(f"Step timed out after {JOB_TIMEOUT_S}s", flush=True)
            return 124
        if code != 0:
            return code
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 3 or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", sys.argv[2]):
        raise SystemExit("usage: python -m reddit_kolkata.collection_code.collect_on_demand <slug> <YYYY-MM-DD>")
    raise SystemExit(_run_job(sys.argv[1], sys.argv[2]))
