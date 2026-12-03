"""On-demand single-subreddit collection, driven as a background subprocess so a slow or
flaky Arctic Shift run never blocks the calling process (e.g. a Streamlit request).

Reuses run_pipeline.py and convert_to_parquet.py exactly as their existing CLI contracts --
no changes to either. This module's own __main__ runs them in sequence (parquet conversion
only on success) so no shell is ever involved: arguments go to the child as an argv list.
"""
from __future__ import annotations

import re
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


def launch(subreddit: str, months_back: int = 3) -> dict | None:
    """Start collection + parquet conversion for `subreddit` in the background.

    Returns {"process": Popen, "log_path": Path, "slug": str}, or None if
    MAX_CONCURRENT_JOBS are already running server-wide. Caller should keep the dict
    (e.g. in st.session_state) and poll `poll(process)`.
    """
    _active_processes[:] = [p for p in _active_processes if p.poll() is None]
    if len(_active_processes) >= MAX_CONCURRENT_JOBS:
        return None

    slug = _valid_slug(subreddit)
    months_back = max(1, min(int(months_back), 12))
    start_date = (date_utils.today_utc() - relativedelta(months=months_back)).isoformat()
    log_path = config.LOGS_DIR / f"ondemand_{slug}.log"

    log_fh = log_path.open("w")
    process = subprocess.Popen(
        [sys.executable, "-m", "reddit_kolkata.collection_code.collect_on_demand", slug, start_date],
        cwd=config.ROOT.parent,
        stdin=subprocess.DEVNULL,
        stdout=log_fh,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    log_fh.close()  # child holds its own copy of the descriptor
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


def _run_job(slug: str, start_date: str) -> int:
    """Child-process entry point: collect, then convert to parquet only if collection worked."""
    slug = _valid_slug(slug)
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
