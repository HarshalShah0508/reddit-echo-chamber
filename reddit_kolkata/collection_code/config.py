"""Central configuration: paths, env vars, and shared constants for the pipeline."""
from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

# .env lives at the project root, one level above reddit_kolkata/
_PROJECT_ROOT = Path(__file__).resolve().parents[2]
load_dotenv(_PROJECT_ROOT / ".env")

ROOT = Path(__file__).resolve().parents[1]  # reddit_kolkata/ (code)
# All collected data lives under DATA_ROOT. A server deployment sets REDDIT_DATA_DIR to a
# folder outside the code, so updating the code can never overwrite collected data.
DATA_ROOT = Path(os.getenv("REDDIT_DATA_DIR") or ROOT).expanduser().resolve()
RAW_DIR = DATA_ROOT / "raw"
PROCESSED_DIR = DATA_ROOT / "processed"
METADATA_DIR = DATA_ROOT / "subreddit_metadata"
LOGS_DIR = DATA_ROOT / "logs"
STATE_CSV = DATA_ROOT / "collection_state.csv"
LOG_CSV = DATA_ROOT / "collection_log.csv"
PARQUET_DIR = DATA_ROOT / "parquet"
POSTS_PARQUET_DIR = PARQUET_DIR / "posts"
COMMENTS_PARQUET_DIR = PARQUET_DIR / "comments"
PARQUET_MANIFEST_PATH = PARQUET_DIR / "_manifest.json"
NOTEBOOKS_DIR = ROOT / "notebooks"

BRIGHTDATA_API_KEY = os.getenv("BRIGHTDATA_API_KEY")
POSTS_DATASET_ID = os.getenv("BRIGHTDATA_REDDIT_POSTS_DATASET_ID")
COMMENTS_DATASET_ID = os.getenv("BRIGHTDATA_REDDIT_COMMENTS_DATASET_ID")
BASE_URL = os.getenv("BRIGHTDATA_DATASETS_BASE_URL", "https://api.brightdata.com/datasets/v3")

COMMENTS_BATCH_SIZE = 50
POLL_INTERVAL_S = 10
POLL_TIMEOUT_S = 3600

REDDIT_PUBLIC_USER_AGENT = "kolkata-research-pipeline/0.1 (contact: harshal05shah@gmail.com)"
REDDIT_PUBLIC_REQUEST_DELAY_S = 2


def slugify(subreddit: str) -> str:
    """Canonical folder-name form of a subreddit, e.g. 'r/KolkataCity' -> 'kolkatacity'."""
    # Strip a literal "r/" or "/r/" prefix only -- str.lstrip("r/") would also eat leading
    # r's from the name itself ("reddit" -> "eddit").
    name = subreddit.strip().lower().strip("/")
    if name.startswith("r/"):
        name = name[2:]
    return name.strip("/")


def subreddit_url(subreddit: str) -> str:
    """Reddit's own display-cased URL isn't recoverable from the slug, so callers pass
    the display name they want to hit; this just normalizes trailing/leading slashes."""
    name = subreddit.strip().strip("/")
    if name.lower().startswith("r/"):
        name = name[2:]
    return f"https://www.reddit.com/r/{name}/"


for _dir in (RAW_DIR, PROCESSED_DIR, METADATA_DIR, LOGS_DIR, PARQUET_DIR, NOTEBOOKS_DIR):
    _dir.mkdir(parents=True, exist_ok=True)



def require_brightdata() -> None:
    """Checked only when Bright Data is actually called, so deployments that use the free
    Arctic Shift source (e.g. the public dashboard) never need to hold the paid key."""
    if not BRIGHTDATA_API_KEY:
        raise ValueError("BRIGHTDATA_API_KEY is missing from .env")
    if not POSTS_DATASET_ID:
        raise ValueError("BRIGHTDATA_REDDIT_POSTS_DATASET_ID is missing from .env")
    if not COMMENTS_DATASET_ID:
        raise ValueError("BRIGHTDATA_REDDIT_COMMENTS_DATASET_ID is missing from .env")
