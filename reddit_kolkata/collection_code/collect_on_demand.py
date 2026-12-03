"""On-demand single-subreddit collection, driven as a background subprocess so a slow or
flaky Arctic Shift run never blocks the calling process (e.g. a Streamlit request).

Reuses run_pipeline.py and convert_to_parquet.py exactly as their existing CLI contracts --
no changes to either -- chained with `&&` so parquet conversion only runs on success.
"""
from __future__ import annotations

import shlex
import subprocess
import sys
from pathlib import Path

from dateutil.relativedelta import relativedelta

from . import config, date_utils

# A single Streamlit deployment is one process serving every visitor's session, so this
# in-memory list -- not the per-session cap app.py also enforces -- is the real backstop
# against many different visitors each launching jobs at once.
MAX_CONCURRENT_JOBS = 2
_active_processes: list[subprocess.Popen] = []


def status(subreddit: str) -> str:
    """'ready' (queryable now), 'raw_only' (collected but not converted to parquet yet),
    or 'uncollected'."""
    slug = config.slugify(subreddit)
    if any((config.POSTS_PARQUET_DIR / f"subreddit={slug}").glob("month=*")):
        return "ready"
    if (config.RAW_DIR / slug).is_dir():
        return "raw_only"
    return "uncollected"


def launch(subreddit: str, months_back: int = 3) -> dict | None:
    """Start collection + parquet conversion for `subreddit` in the background.

    Returns {"process": Popen, "log_path": Path, "slug": str}, or None if
    MAX_CONCURRENT_JOBS are already running server-wide. Caller should keep the dict
    (e.g. in st.session_state) and poll `poll(process)`.
    """
    _active_processes[:] = [p for p in _active_processes if p.poll() is None]
    if len(_active_processes) >= MAX_CONCURRENT_JOBS:
        return None

    slug = config.slugify(subreddit)
    start_date = (date_utils.today_utc() - relativedelta(months=months_back)).isoformat()
    log_path = config.LOGS_DIR / f"ondemand_{slug}.log"

    python = shlex.quote(sys.executable)
    cmd = (
        f"{python} -m reddit_kolkata.collection_code.run_pipeline "
        f"--subreddit {shlex.quote(slug)} --start-date {start_date} --source arcticshift "
        f"&& {python} -m reddit_kolkata.collection_code.convert_to_parquet --dataset both"
    )
    log_fh = log_path.open("w")
    process = subprocess.Popen(
        ["bash", "-c", cmd],
        cwd=config.ROOT.parent,
        stdout=log_fh,
        stderr=subprocess.STDOUT,
    )
    _active_processes.append(process)
    return {"process": process, "log_path": log_path, "slug": slug}


def poll(process: subprocess.Popen) -> str:
    """'running', 'done' (exit 0), or 'failed' (nonzero exit)."""
    code = process.poll()
    if code is None:
        return "running"
    return "done" if code == 0 else "failed"


def tail_log(log_path: Path, n: int = 15) -> str:
    if not log_path.exists():
        return ""
    lines = log_path.read_text(errors="replace").splitlines()
    return "\n".join(lines[-n:])
