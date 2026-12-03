"""Public Streamlit front-end for reddit_kolkata.query_interface.

Lets anyone ask a natural-language question about the r/kolkata, r/KolkataCity, and
r/KolkataLife dataset; Gemini writes the DuckDB SQL, this app validates and runs it.

Run locally:
    streamlit run app.py

Deploy: push this repo (including reddit_kolkata/parquet/ and the processed/*.csv files
it reads) to Streamlit Community Cloud, pointing at this file, with GEMINI_API_KEY and
APP_PASSWORD set under the app's Secrets (not committed to .env).
"""
from __future__ import annotations

import os

import streamlit as st

from reddit_kolkata.collection_code import collect_on_demand, config as pipeline_config
from reddit_kolkata.collection_code.arcticshift_client import fetch_subreddit_about
from reddit_kolkata.query_interface import _connect, generate_sql, validate_readonly

# Public deployments use a shared API key paid for by the owner, not the visitor --
# cap queries per browser session so one visitor can't exhaust the Gemini quota/budget
# for everyone else. Raise this if you're fine with the exposure.
MAX_QUERIES_PER_SESSION = 15

# Same reasoning as MAX_QUERIES_PER_SESSION, plus each collection spawns a background
# subprocess that hits the Arctic Shift API -- cap it independently.
MAX_COLLECTIONS_PER_SESSION = 3

EXAMPLE_QUESTIONS = [
    "How many posts and comments does each subreddit have in total?",
    "Top 10 highest-scoring posts in kolkatalife",
    "Which month had the most posts across all three subreddits?",
    "How many unique authors posted in both kolkata and kolkatacity?",
]

st.set_page_config(page_title="Reddit Kolkata Query", page_icon="🔎", layout="centered")


@st.cache_resource(show_spinner=False)
def get_connection():
    return _connect()


def _get_secret(key: str) -> str | None:
    """Streamlit Cloud injects secrets via st.secrets, not a .env file; locally there's
    usually no secrets.toml at all, which makes st.secrets raise rather than just miss --
    fall back to the environment (which .env already populates via config.py) either way."""
    try:
        if key in st.secrets:
            return st.secrets[key]
    except Exception:
        pass
    return os.environ.get(key)


def _streamlit_secret_as_env() -> None:
    """Mirror GEMINI_API_KEY into os.environ so query_interface's genai.Client() (which
    reads it from the environment) finds it the same way whether it came from .env or
    Streamlit Cloud's Secrets."""
    key = _get_secret("GEMINI_API_KEY")
    if key and not os.environ.get("GEMINI_API_KEY"):
        os.environ["GEMINI_API_KEY"] = key


def _require_login() -> None:
    if st.session_state.get("authenticated"):
        return
    app_password = _get_secret("APP_PASSWORD")
    if not app_password:
        st.warning("APP_PASSWORD not set -- running unprotected (local/dev only).")
        return
    st.title("🔎 Reddit Kolkata Query")
    entered = st.text_input("Password", type="password")
    if st.button("Log in"):
        if entered == app_password:
            st.session_state.authenticated = True
            st.rerun()
        else:
            st.error("Wrong password.")
    st.stop()


_streamlit_secret_as_env()
_require_login()

st.title("🔎 Reddit Kolkata Query")
st.caption(
    "Ask a question in plain English about r/kolkata, r/KolkataCity, or r/KolkataLife. "
    "Gemini writes a read-only SQL query against the collected dataset and runs it live."
)

if "query_count" not in st.session_state:
    st.session_state.query_count = 0

with st.expander("Example questions"):
    for q in EXAMPLE_QUESTIONS:
        if st.button(q, use_container_width=True):
            st.session_state.question = q

question = st.text_input(
    "Your question",
    key="question",
    placeholder="e.g. How many posts mention metro per month?",
)
ask = st.button("Ask", type="primary")

if ask and question.strip():
    if st.session_state.query_count >= MAX_QUERIES_PER_SESSION:
        st.error(
            f"This demo caps each session at {MAX_QUERIES_PER_SESSION} questions to keep "
            "the shared API quota available for everyone. Refresh the page for a new session."
        )
    else:
        st.session_state.query_count += 1
        with st.spinner("Asking Gemini..."):
            try:
                sql, notes = generate_sql(question, effort="low")
            except SystemExit as e:
                st.error(str(e))
                sql = None

        if sql:
            try:
                validate_readonly(sql)
            except ValueError as e:
                st.error(f"Generated query rejected: {e}")
                sql = None

        if sql:
            st.code(sql.strip(), language="sql")
            if notes:
                st.info(notes)
            try:
                con = get_connection()
                df = con.execute(sql).fetchdf()
                if df.empty:
                    st.write("(0 rows)")
                else:
                    st.dataframe(df, use_container_width=True)
            except Exception as e:
                st.error(f"Query failed: {e}")

st.caption(f"Queries this session: {st.session_state.query_count}/{MAX_QUERIES_PER_SESSION}")

if "ondemand_jobs" not in st.session_state:
    st.session_state.ondemand_jobs = {}
if "collection_count" not in st.session_state:
    st.session_state.collection_count = 0

with st.expander("Add a subreddit"):
    st.caption(
        "Not in the dataset yet? Enter a subreddit name below. We'll check if it's "
        "already collected, validate it's a real subreddit, and if so pull its last "
        "3 months of posts and comments in the background."
    )
    new_sub = st.text_input("Subreddit name", key="new_sub", placeholder="e.g. kolkata")
    if st.button("Check & Collect"):
        slug = pipeline_config.slugify(new_sub) if new_sub.strip() else ""
        if not slug:
            st.warning("Enter a subreddit name first.")
        else:
            current = collect_on_demand.status(slug)
            if current == "ready":
                st.success(f"r/{slug} is already collected -- ask about it above.")
            elif st.session_state.collection_count >= MAX_COLLECTIONS_PER_SESSION:
                st.error(
                    f"This demo caps each session at {MAX_COLLECTIONS_PER_SESSION} "
                    "collections. Refresh the page for a new session."
                )
            else:
                if current == "uncollected":
                    with st.spinner(f"Checking r/{slug} exists on Reddit..."):
                        about = fetch_subreddit_about(slug)
                    if about is None:
                        st.error(f"r/{slug} doesn't look like a real/known subreddit.")
                        slug = None
                if slug:
                    job = collect_on_demand.launch(slug)
                    if job is None:
                        st.error("Too many collections running right now, try again shortly.")
                    else:
                        st.session_state.collection_count += 1
                        st.session_state.ondemand_jobs[slug] = job
                        st.info(f"Started collecting r/{slug} in the background.")

    for slug, job in list(st.session_state.ondemand_jobs.items()):
        job_status = collect_on_demand.poll(job["process"])
        if job_status == "running":
            st.info(f"r/{slug}: collecting...")
            st.code(collect_on_demand.tail_log(job["log_path"]))
        elif job_status == "done":
            st.success(f"r/{slug}: collected and ready to query above.")
            get_connection.clear()
            del st.session_state.ondemand_jobs[slug]
        else:
            st.error(f"r/{slug}: collection failed.")
            st.code(collect_on_demand.tail_log(job["log_path"]))
            del st.session_state.ondemand_jobs[slug]

    if st.session_state.ondemand_jobs:
        st.button("Refresh status")

    st.caption(f"Collections this session: {st.session_state.collection_count}/{MAX_COLLECTIONS_PER_SESSION}")
