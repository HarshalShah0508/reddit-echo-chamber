"""Streamlit front-end for reddit_kolkata.query_interface.

Lets a logged-in user ask a natural-language question about the collected subreddit
dataset; Gemini writes the DuckDB SQL, this app validates it and runs it in a sandbox.
Security controls live in security.py -- see SECURITY.md for the full list.

Run locally:
    ALLOW_UNAUTHENTICATED=1 streamlit run app.py      # or set APP_PASSWORD in .env

Deploy: runs on the LAN server next to the data -- see deploy/README.md.
"""
from __future__ import annotations

import os
import time

import streamlit as st

st.set_page_config(page_title="Reddit Kolkata Query", page_icon="🔎", layout="centered")

import security  # noqa: E402  (after set_page_config, which must be the first st call)
from reddit_kolkata.collection_code import collect_on_demand, config as pipeline_config  # noqa: E402
from reddit_kolkata.collection_code.arcticshift_client import fetch_subreddit_about  # noqa: E402
from reddit_kolkata.query_interface import create_views, generate_sql, validate_readonly  # noqa: E402

TITLE = "🔎 Reddit Kolkata Query"

EXAMPLE_QUESTIONS = [
    "How many posts and comments does each subreddit have in total?",
    "Top 10 highest-scoring posts in kolkatalife",
    "Which month had the most posts across all three subreddits?",
    "How many unique authors posted in both kolkata and kolkatacity?",
]


def _get_secret(key: str) -> str | None:
    """Streamlit Cloud injects secrets via st.secrets; locally st.secrets raises when there
    is no secrets.toml, so fall back to the environment (populated from .env by config.py)."""
    try:
        if key in st.secrets:
            return str(st.secrets[key])
    except Exception:
        pass
    return os.environ.get(key)


def _streamlit_secret_as_env() -> None:
    """Mirror GEMINI_API_KEY into os.environ so genai.Client() finds it either way."""
    key = _get_secret("GEMINI_API_KEY")
    if key and not os.environ.get("GEMINI_API_KEY"):
        os.environ["GEMINI_API_KEY"] = key


def _data_version() -> tuple:
    """Changes whenever a collection rewrites the data."""
    files = [pipeline_config.PARQUET_MANIFEST_PATH] + [
        pipeline_config.PROCESSED_DIR / f"{n}.csv" for n in ("users", "crossposts", "monthly_activity")
    ]
    return tuple(f.stat().st_mtime_ns if f.exists() else 0 for f in files)


# Keyed on the data version so every session picks up new data (users.csv gains columns
# when a subreddit is added, which would break an old view).
@st.cache_resource(show_spinner=False, max_entries=1)
def get_connection(version: tuple):
    return security.sandboxed_connection(create_views)


def _start_collection(slug: str) -> None:
    job = collect_on_demand.launch(slug)
    if job is None:
        st.error("Another collection is running. Try again when it finishes.")
    else:
        security.audit("collect_started", subreddit=slug)
        st.info(f"Started collecting r/{slug} in the background.")


def _collection_busy() -> bool:
    return any(j["state"] == "running" for j in collect_on_demand.list_jobs())


_streamlit_secret_as_env()
security.require_login(_get_secret, TITLE)

# ---------------------------------------------------------------------------
# Sidebar: session info + logout
# ---------------------------------------------------------------------------
with st.sidebar:
    role = "admin" if st.session_state.get("is_admin") else "user"
    st.caption(f"Signed in ({role}). Sessions expire after "
               f"{security.SESSION_IDLE_TIMEOUT_S // 60} min of inactivity.")
    if st.button("Log out"):
        security.logout()
        st.rerun()

st.title(TITLE)
st.caption(
    "Ask a question in plain English about the collected subreddits. "
    "Gemini writes a read-only SQL query against the dataset and runs it live."
)

with st.expander("Example questions"):
    for q in EXAMPLE_QUESTIONS:
        if st.button(q, use_container_width=True):
            st.session_state.question = q

question = st.text_input(
    "Your question",
    key="question",
    max_chars=security.MAX_QUESTION_CHARS,
    placeholder="e.g. How many posts mention metro per month?",
)
ask = st.button("Ask", type="primary")

if ask:
    cleaned, err = security.clean_question(question)
    if err:
        st.warning(err)
    elif (reason := security.acquire_query_slot()):
        st.error(reason)
    else:
        sql = None
        with st.spinner("Asking Gemini..."):
            try:
                sql, notes = generate_sql(cleaned, effort="low")
            except SystemExit as e:
                security.audit("gemini_error", detail=str(e)[:300])
                st.error("The SQL generator is unavailable right now. Please try again shortly.")
            except Exception as e:
                security.audit("gemini_error", detail=type(e).__name__)
                st.error("The SQL generator returned an unexpected response.")

        if sql:
            con = get_connection(_data_version())
            try:
                sql = security.validate_query(con, sql, validate_readonly)
            except ValueError as e:
                security.audit("query_rejected", question=cleaned[:300], sql=sql[:2000], reason=str(e))
                st.error(f"Generated query rejected: {e}")
                sql = None

        if sql:
            st.code(sql, language="sql")
            if notes:
                st.info(security.md_escape(notes[:2000]))
            try:
                df, truncated = security.run_query(con, sql)
                security.audit("query_ok", question=cleaned[:300], sql=sql[:2000], rows=len(df))
                if df.empty:
                    st.write("(0 rows)")
                else:
                    st.dataframe(df, use_container_width=True)
                    if truncated:
                        st.caption(f"Showing the first {security.MAX_RESULT_ROWS} rows.")
            except Exception as e:
                security.audit("query_failed", question=cleaned[:300], sql=sql[:2000], error=type(e).__name__)
                st.error(security.md_escape(security.safe_error(e)))

# ---------------------------------------------------------------------------
# On-demand collection (admin only when an admin password is configured)
# ---------------------------------------------------------------------------
admin_configured = bool(_get_secret("ADMIN_PASSWORD") or _get_secret("ADMIN_PASSWORD_HASH"))
can_collect = st.session_state.get("is_admin") or not admin_configured

if can_collect:
    with st.expander("Add a subreddit"):
        st.caption(
            "Not in the dataset yet? Enter a subreddit name below. We'll check if it's "
            "already collected, validate it's a real subreddit, and if so pull its last "
            "3 months of posts and comments in the background."
        )
        is_admin = st.session_state.get("is_admin")
        new_sub = st.text_input("Subreddit name", key="new_sub", max_chars=24, placeholder="e.g. kolkata")
        if st.button("Check & Collect"):
            st.session_state.pop("update_candidate", None)
            slug, err = security.clean_subreddit(new_sub)
            if err:
                st.warning(err)
            else:
                current = collect_on_demand.status(slug)
                if current == "ready":
                    st.success(f"r/{slug} is already collected -- ask about it above.")
                    st.session_state.update_candidate = slug
                elif _collection_busy():
                    # Checked before taking a rate-limit slot so a busy server costs nothing.
                    st.error("Another collection is running. Try again when it finishes.")
                elif (reason := security.acquire_collection_slot()):
                    st.error(reason)
                else:
                    if current == "uncollected":
                        with st.spinner(f"Checking r/{slug} exists on Reddit..."):
                            try:
                                about = fetch_subreddit_about(slug)
                            except Exception:
                                about = None
                        if about is None:
                            st.error(f"r/{slug} doesn't look like a real/known subreddit.")
                            slug = None
                    if slug:
                        _start_collection(slug)

        candidate = st.session_state.get("update_candidate")
        if candidate and is_admin and st.button(f"Fetch latest data for r/{candidate}"):
            st.session_state.pop("update_candidate", None)
            if _collection_busy():
                st.error("Another collection is running. Try again when it finishes.")
            elif (reason := security.acquire_collection_slot()):
                st.error(reason)
            else:
                _start_collection(candidate)

        # Jobs are read from disk, so they show up after a refresh and for every user.
        day_ago = time.time() - 24 * 60 * 60
        jobs = [j for j in collect_on_demand.list_jobs()
                if j["state"] == "running" or (j.get("finished_at") or 0) > day_ago]
        for job in jobs:
            slug, state = job["slug"], job["state"]
            if state == "running":
                st.info(f"r/{slug}: collecting...")
            elif state == "done":
                st.success(f"r/{slug}: collected and ready to query above.")
            else:
                st.error(f"r/{slug}: collection failed.")
            if is_admin and state != "done":  # raw logs can contain internal paths; admins only
                st.code(collect_on_demand.tail_log(collect_on_demand.log_path(slug)))

        if any(j["state"] == "running" for j in jobs):
            st.button("Refresh status")
