"""Security controls for the public Streamlit dashboard (app.py).

Everything here is process-wide (shared by every visitor's session) unless noted, because
per-session counters in st.session_state reset on a page refresh and are no protection on
their own. One Streamlit process serves all sessions, so in-memory state guarded by a lock
is enough for a single-instance deployment like Streamlit Community Cloud.

Controls:
- Authentication: constant-time password check (plain secret or PBKDF2 hash), per-client
  brute-force lockout, idle and absolute session timeouts, optional admin role.
- Rate limiting: per-client sliding windows plus global daily budgets for Gemini calls
  and background collections.
- Input validation: question length/characters, strict subreddit-name format.
- SQL sandbox: AST statement-type check via DuckDB's parser, keyword/function denylist,
  DuckDB with external access disabled except the dataset files, locked configuration,
  memory/thread caps, per-query timeout and row cap.
- Error hygiene: internal paths and stack details never reach the browser.
- Audit log: JSON-lines file of security-relevant events (logins, queries, rejections).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import shutil
import threading
import time
import unicodedata
from collections import defaultdict, deque
from logging.handlers import RotatingFileHandler
from pathlib import Path

import duckdb
import streamlit as st

from reddit_kolkata.collection_code import config as pipeline_config

# ---------------------------------------------------------------------------
# Tunables
# ---------------------------------------------------------------------------
MAX_QUESTION_CHARS = 500

LOGIN_MAX_FAILURES = 5            # failures allowed per client within the window
LOGIN_FAILURE_WINDOW_S = 15 * 60
LOGIN_LOCKOUT_S = 15 * 60
LOGIN_GLOBAL_MAX_FAILURES_PER_HOUR = 100   # catches distributed guessing across many IPs

SESSION_IDLE_TIMEOUT_S = 30 * 60
SESSION_ABSOLUTE_TIMEOUT_S = 8 * 60 * 60

QUERIES_PER_CLIENT_PER_HOUR = 30
QUERIES_GLOBAL_PER_DAY = 500      # hard ceiling on Gemini spend per day
COLLECTIONS_PER_CLIENT_PER_DAY = 3
COLLECTIONS_GLOBAL_PER_DAY = 10
MIN_FREE_DISK_BYTES = 2 * 1024**3  # refuse new collections below 2 GB free

QUERY_TIMEOUT_S = 20
MAX_RESULT_ROWS = 1000
DUCKDB_MEMORY_LIMIT = "1GB"
DUCKDB_THREADS = 2

_SUBREDDIT_RE = re.compile(r"^[a-z0-9][a-z0-9_]{1,20}$")

# ---------------------------------------------------------------------------
# Audit logging
# ---------------------------------------------------------------------------
_AUDIT_PATH = pipeline_config.LOGS_DIR / "audit.log"


@st.cache_resource(show_spinner=False)
def _audit_logger() -> logging.Logger:
    logger = logging.getLogger("dashboard.audit")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    if not logger.handlers:
        handler = RotatingFileHandler(_AUDIT_PATH, maxBytes=5 * 1024**2, backupCount=5, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(handler)
    return logger


def audit(event: str, **fields) -> None:
    """Append one JSON line. Never log secrets or passwords -- callers pass only metadata."""
    record = {"ts": round(time.time(), 3), "event": event, "client": client_id(), **fields}
    try:
        _audit_logger().info(json.dumps(record, default=str, ensure_ascii=False))
    except Exception:  # audit failure must never take the app down
        pass


# ---------------------------------------------------------------------------
# Client identity
# ---------------------------------------------------------------------------
def client_id() -> str:
    """Best-effort per-visitor key for rate limiting.

    Behind Streamlit Cloud / a reverse proxy the socket peer is the proxy, so prefer the
    first X-Forwarded-For hop. That header is client-controlled when there is no proxy, so
    the global budgets below exist precisely because this key can be spoofed.
    """
    import ipaddress

    try:
        ip = st.context.ip_address
        if ip:
            try:
                if ipaddress.ip_address(ip).is_global:
                    return str(ip)[:64]
            except ValueError:
                pass
        headers = st.context.headers
        xff = headers.get("X-Forwarded-For") if headers else None
        if xff:
            return xff.split(",")[0].strip()[:64]
        if ip:
            return str(ip)[:64]
    except Exception:
        pass
    return "session:" + _session_key()


def _session_key() -> str:
    if "_sec_session_key" not in st.session_state:
        import secrets
        st.session_state._sec_session_key = secrets.token_hex(8)
    return st.session_state._sec_session_key


# ---------------------------------------------------------------------------
# Rate limiting (process-wide)
# ---------------------------------------------------------------------------
class SlidingWindowLimiter:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._events: dict[str, deque[float]] = defaultdict(deque)

    def _prune(self, key: str, window_s: float, now: float) -> deque[float]:
        q = self._events[key]
        while q and q[0] <= now - window_s:
            q.popleft()
        return q

    def count(self, key: str, window_s: float) -> int:
        with self._lock:
            return len(self._prune(key, window_s, time.time()))

    def try_acquire(self, key: str, limit: int, window_s: float) -> bool:
        with self._lock:
            now = time.time()
            q = self._prune(key, window_s, now)
            if len(q) >= limit:
                return False
            q.append(now)
            return True

    def hit(self, key: str) -> None:
        with self._lock:
            self._events[key].append(time.time())

    def reset(self, key: str) -> None:
        with self._lock:
            self._events.pop(key, None)


@st.cache_resource(show_spinner=False)
def limiter() -> SlidingWindowLimiter:
    return SlidingWindowLimiter()


@st.cache_resource(show_spinner=False)
def _lockouts() -> dict[str, float]:
    return {}


_DAY = 24 * 60 * 60
_HOUR = 60 * 60


def acquire_query_slot() -> str | None:
    """Returns None if allowed, otherwise a user-facing reason."""
    cid = client_id()
    lim = limiter()
    if lim.count("query:global", _DAY) >= QUERIES_GLOBAL_PER_DAY:
        audit("rate_limited", scope="query_global")
        return "The dashboard has reached its daily question budget. Please try again tomorrow."
    if not lim.try_acquire(f"query:{cid}", QUERIES_PER_CLIENT_PER_HOUR, _HOUR):
        audit("rate_limited", scope="query_client")
        return f"You've reached the limit of {QUERIES_PER_CLIENT_PER_HOUR} questions per hour. Please wait a while."
    lim.hit("query:global")
    return None


def acquire_collection_slot() -> str | None:
    cid = client_id()
    lim = limiter()
    if lim.count("collect:global", _DAY) >= COLLECTIONS_GLOBAL_PER_DAY:
        audit("rate_limited", scope="collect_global")
        return "The dashboard has reached its daily collection budget. Please try again tomorrow."
    try:
        free = shutil.disk_usage(pipeline_config.ROOT).free
    except OSError:
        free = 0
    if free < MIN_FREE_DISK_BYTES:
        audit("collect_refused_disk", free_bytes=free)
        return "Collection is temporarily unavailable (server storage is low)."
    if not lim.try_acquire(f"collect:{cid}", COLLECTIONS_PER_CLIENT_PER_DAY, _DAY):
        audit("rate_limited", scope="collect_client")
        return f"You've reached the limit of {COLLECTIONS_PER_CLIENT_PER_DAY} collections per day."
    lim.hit("collect:global")
    return None


# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------
def _verify_secret(entered: str, plain: str | None, hashed: str | None) -> bool:
    """Constant-time check against either a PBKDF2 hash or a plain secret.

    Hash format (generate with `python security.py hash-password`):
        pbkdf2_sha256$<iterations>$<salt_hex>$<hash_hex>
    """
    entered_b = entered.encode("utf-8")
    if hashed:
        try:
            algo, iters, salt_hex, hash_hex = hashed.split("$")
            if algo != "pbkdf2_sha256":
                return False
            candidate = hashlib.pbkdf2_hmac("sha256", entered_b, bytes.fromhex(salt_hex), int(iters))
            return hmac.compare_digest(candidate, bytes.fromhex(hash_hex))
        except (ValueError, TypeError):
            return False
    if plain:
        # Compare digests so length differences don't leak via timing either.
        return hmac.compare_digest(
            hashlib.sha256(entered_b).digest(), hashlib.sha256(plain.encode("utf-8")).digest()
        )
    return False


def hash_password(password: str, iterations: int = 600_000) -> str:
    import secrets
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return f"pbkdf2_sha256${iterations}${salt.hex()}${digest.hex()}"


def _locked_out_for(cid: str) -> float:
    until = _lockouts().get(cid, 0.0)
    return max(0.0, until - time.time())


def _record_login_failure(cid: str) -> None:
    lim = limiter()
    lim.hit(f"loginfail:{cid}")
    lim.hit("loginfail:global")
    if lim.count(f"loginfail:{cid}", LOGIN_FAILURE_WINDOW_S) >= LOGIN_MAX_FAILURES:
        _lockouts()[cid] = time.time() + LOGIN_LOCKOUT_S
        audit("login_lockout", seconds=LOGIN_LOCKOUT_S)


def _session_expired() -> str | None:
    now = time.time()
    started = st.session_state.get("_sec_login_at", 0.0)
    last = st.session_state.get("_sec_last_seen", 0.0)
    if now - started > SESSION_ABSOLUTE_TIMEOUT_S:
        return "absolute"
    if now - last > SESSION_IDLE_TIMEOUT_S:
        return "idle"
    return None


def logout(reason: str = "user") -> None:
    audit("logout", reason=reason)
    for key in list(st.session_state.keys()):
        del st.session_state[key]


def require_login(get_secret, title: str) -> None:
    """Gate the rest of the script behind a password. Stops the script if not logged in.

    Secrets (any one per role is enough; *_HASH takes precedence):
      APP_PASSWORD / APP_PASSWORD_HASH      -- regular users
      ADMIN_PASSWORD / ADMIN_PASSWORD_HASH  -- admins (unlocks subreddit collection)
    If no user secret is set the app refuses to start unless ALLOW_UNAUTHENTICATED=1,
    so a deploy that forgot its secrets fails closed instead of going public.
    """
    if st.session_state.get("authenticated"):
        expired = _session_expired()
        if expired:
            logout(reason=f"timeout_{expired}")
            st.warning("Your session expired. Please log in again.")
        else:
            st.session_state._sec_last_seen = time.time()
            return

    user_plain, user_hash = get_secret("APP_PASSWORD"), get_secret("APP_PASSWORD_HASH")
    admin_plain, admin_hash = get_secret("ADMIN_PASSWORD"), get_secret("ADMIN_PASSWORD_HASH")

    if not any((user_plain, user_hash, admin_plain, admin_hash)):
        if str(get_secret("ALLOW_UNAUTHENTICATED") or "") == "1":
            st.warning("Running without a password (ALLOW_UNAUTHENTICATED=1). Local development only.")
            st.session_state.authenticated = True
            st.session_state.is_admin = True
            st.session_state._sec_login_at = st.session_state._sec_last_seen = time.time()
            return
        st.error("This app is not configured: set APP_PASSWORD (or APP_PASSWORD_HASH) in secrets.")
        st.stop()

    st.title(title)
    cid = client_id()
    remaining = _locked_out_for(cid)
    if remaining:
        st.error(f"Too many failed attempts. Try again in {int(remaining // 60) + 1} minute(s).")
        st.stop()
    if limiter().count("loginfail:global", _HOUR) >= LOGIN_GLOBAL_MAX_FAILURES_PER_HOUR:
        audit("login_global_lock")
        st.error("Login is temporarily disabled due to unusual activity. Please try again later.")
        st.stop()

    with st.form("login", clear_on_submit=True):
        entered = st.text_input("Password", type="password", max_chars=256)
        submitted = st.form_submit_button("Log in")

    if submitted:
        is_admin = bool(admin_plain or admin_hash) and _verify_secret(entered, admin_plain, admin_hash)
        is_user = is_admin or _verify_secret(entered, user_plain, user_hash)
        if is_user:
            limiter().reset(f"loginfail:{cid}")
            _lockouts().pop(cid, None)
            # Fresh session state on login: nothing from the anonymous session carries over.
            for key in list(st.session_state.keys()):
                if key != "_sec_session_key":
                    del st.session_state[key]
            st.session_state.authenticated = True
            st.session_state.is_admin = is_admin
            st.session_state._sec_login_at = st.session_state._sec_last_seen = time.time()
            audit("login_success", admin=is_admin)
            st.rerun()
        else:
            _record_login_failure(cid)
            audit("login_failure")
            time.sleep(1.0)  # slows scripted guessing; constant regardless of reason
            st.error("Incorrect password.")
    st.stop()


# ---------------------------------------------------------------------------
# Input validation
# ---------------------------------------------------------------------------
def clean_question(raw: str) -> tuple[str | None, str | None]:
    """Returns (question, None) or (None, error)."""
    text = unicodedata.normalize("NFKC", raw or "")
    text = "".join(ch for ch in text if ch in "\n\t" or unicodedata.category(ch)[0] != "C")
    text = text.strip()
    if not text:
        return None, "Enter a question first."
    if len(text) > MAX_QUESTION_CHARS:
        return None, f"Questions are limited to {MAX_QUESTION_CHARS} characters."
    return text, None


def clean_subreddit(raw: str) -> tuple[str | None, str | None]:
    name = (raw or "").strip()
    if name.lower().startswith("/r/"):
        name = name[3:]
    elif name.lower().startswith("r/"):
        name = name[2:]
    name = name.strip("/").lower()
    if not _SUBREDDIT_RE.fullmatch(name):
        return None, "Subreddit names are 2-21 characters: letters, digits and underscores only."
    return name, None


# ---------------------------------------------------------------------------
# SQL sandbox
# ---------------------------------------------------------------------------
def sandboxed_connection(build_views) -> duckdb.DuckDBPyConnection:
    """In-memory DuckDB whose only reachable files are the dataset's Parquet/CSV.

    `build_views(con)` registers the views while file access is still open; afterwards
    external access is disabled except for the allowlisted paths, and the configuration is
    locked so a generated query can't re-enable anything. This is the real boundary -- the
    regex checks in validate_query are defence in depth.
    """
    con = duckdb.connect(":memory:")
    allowed_dirs = [str(pipeline_config.PARQUET_DIR.resolve()) + "/"]
    allowed_files = [
        str((pipeline_config.PROCESSED_DIR / f"{n}.csv").resolve())
        for n in ("crossposts", "users", "monthly_activity")
    ]
    con.execute("SET allowed_directories = $1", [allowed_dirs])
    con.execute("SET allowed_paths = $1", [allowed_files])
    con.execute("SET autoinstall_known_extensions = false")
    con.execute("SET autoload_known_extensions = false")
    con.execute(f"SET memory_limit = '{DUCKDB_MEMORY_LIMIT}'")
    con.execute(f"SET threads = {int(DUCKDB_THREADS)}")
    con.execute("SET max_temp_directory_size = '0B'")
    build_views(con)
    con.execute("SET enable_external_access = false")
    con.execute("SET lock_configuration = true")
    return con


def validate_query(con: duckdb.DuckDBPyConnection, sql: str, regex_check) -> str:
    """Parse with DuckDB itself and require exactly one SELECT. Returns the statement text.

    `regex_check` is query_interface.validate_readonly (keyword/function denylist).
    Raises ValueError with a user-safe message.
    """
    try:
        statements = con.extract_statements(sql)
    except duckdb.Error as e:
        raise ValueError("The generated query could not be parsed.") from e
    if len(statements) != 1:
        raise ValueError("The generated query must be exactly one statement.")
    stmt = statements[0]
    if stmt.type != duckdb.StatementType.SELECT:
        raise ValueError("Only read-only SELECT queries are allowed.")
    text = stmt.query.strip().rstrip(";")
    try:
        regex_check(text)
    except ValueError as e:
        raise ValueError("The generated query used a disallowed keyword or function.") from e
    return text


def run_query(con: duckdb.DuckDBPyConnection, sql: str):
    """Run on a per-call cursor (connections aren't thread-safe across sessions) with a
    row cap and a wall-clock timeout. Returns (DataFrame, truncated: bool)."""
    cur = con.cursor()
    timer = threading.Timer(QUERY_TIMEOUT_S, cur.interrupt)
    timer.start()
    try:
        df = cur.execute(f"SELECT * FROM ({sql}) AS _q LIMIT {MAX_RESULT_ROWS + 1}").fetchdf()
    finally:
        timer.cancel()
        cur.close()
    truncated = len(df) > MAX_RESULT_ROWS
    return df.head(MAX_RESULT_ROWS), truncated


_MD_SPECIAL = re.compile(r"([\\`*_{}\[\]()<>#+!|~$:-])")


def md_escape(text: str) -> str:
    """Neutralise Markdown in untrusted text (LLM output, DB error messages) before it goes
    into st.info/st.error, which render Markdown -- otherwise a prompt-injected answer could
    plant phishing links or remote tracking images in the page."""
    return _MD_SPECIAL.sub(r"\\\1", text)


def safe_error(e: BaseException) -> str:
    """User-facing error text with no filesystem paths or internals."""
    if isinstance(e, duckdb.InterruptException):
        return f"The query took longer than {QUERY_TIMEOUT_S}s and was stopped."
    if isinstance(e, duckdb.PermissionException):
        return "The query tried to access data outside the dataset and was blocked."
    if isinstance(e, duckdb.OutOfMemoryException):
        return "The query needed too much memory. Try a narrower question."
    if isinstance(e, duckdb.Error):
        msg = str(e).splitlines()[0]
        msg = re.sub(r"(/[^\s'\"]+)+", "<path>", msg)
        return f"Query failed: {msg[:200]}"
    return "Something went wrong. Please try again."


if __name__ == "__main__":
    import getpass
    import sys

    if sys.argv[1:] == ["hash-password"]:
        pw = getpass.getpass("Password: ")
        if pw != getpass.getpass("Repeat: "):
            raise SystemExit("Passwords do not match.")
        if len(pw) < 12:
            raise SystemExit("Use at least 12 characters.")
        print(hash_password(pw))
    else:
        print("usage: python security.py hash-password")
