# Dashboard security

Security controls for the Streamlit dashboard (`app.py`). The code lives in `security.py`,
the hardened Streamlit settings in `.streamlit/config.toml`.

## Threat model

The dashboard is a public URL that:

1. spends a shared Gemini API key on every question,
2. runs SQL written by an LLM, which a visitor can steer through prompt injection,
3. starts background subprocesses that call an external API and write to disk.

The main risks are cost abuse, reading files outside the dataset (including `.env`),
resource exhaustion, leaking internal details, and brute-forcing the password.

## Controls in place

### Authentication and sessions
| Control | Detail |
|---|---|
| Fail closed | If no password secret is set, the app refuses to start. Local dev needs `ALLOW_UNAUTHENTICATED=1`. |
| Hashed passwords | `APP_PASSWORD_HASH` / `ADMIN_PASSWORD_HASH` use PBKDF2-SHA256 with 600k iterations. Generate them with `python security.py hash-password`. Plain `APP_PASSWORD` still works. |
| Constant-time compare | `hmac.compare_digest` on digests, so timing does not leak the length or content. |
| Brute-force lockout | 5 failures in 15 min locks that client out for 15 min. 100 failures per hour across all clients disables login for everyone. Each failure also waits 1 s. |
| Session timeouts | 30 min idle, 8 h absolute. Session state is cleared on login and on logout. |
| Roles | When an admin password is set, only admins can add a subreddit or see raw job logs. |

### Abuse and cost limits (server-wide, so a page refresh does not reset them)
| Limit | Value |
|---|---|
| Questions per client | 30 per hour |
| Questions, all clients | 500 per day (hard cap on Gemini spend) |
| Collections per client | 3 per day |
| Collections, all clients | 10 per day; one running at a time |
| Disk guard | No new collection when free disk is under 2 GB |
| Job timeout | Each collection step is killed after 2 h |

### SQL sandbox (defense in depth)
1. **DuckDB parser check.** `extract_statements` must return exactly one statement, and it must be a `SELECT`. This replaces splitting on `;`, which comments and string literals could fool.
2. **Denylist.** Blocks keywords such as `ATTACH`, `COPY`, `PRAGMA` and `SET`, and file or SQL-executing functions such as `read_*`, `parquet_*`, `query()`, `glob` and `getenv`.
3. **Sandboxed engine (the real boundary).** `enable_external_access=false`, with only `parquet/` and three CSV files allowlisted. Extension install and autoload are off, and `lock_configuration=true` stops a query from turning any of this back on. Tests confirm that `FROM '.env'`, `FROM '/etc/passwd'`, `FROM 'https://…'`, other project CSVs and `INSTALL` are all blocked.
4. **Resource caps.** Memory is capped at 1 GB with 2 threads and no spilling to disk. Each query gets a 20 s timeout (enforced with `interrupt()`), results are capped at 1000 rows, and every query runs on its own cursor.

### Input validation
- Questions are Unicode-normalized, control characters are stripped, and length is capped at 500 characters.
- Subreddit names must match `^[a-z0-9][a-z0-9_]{1,20}$`. This is checked in the UI and again in `collect_on_demand`.
- Collection jobs no longer use `bash -c`. Arguments go to the child process as an argv list, so shell injection is impossible.
- Fixed bug: `slugify` used `lstrip("r/")`, which turned `reddit` into `eddit`.

### Information disclosure
- `showErrorDetails = "none"`: no tracebacks reach the browser.
- DuckDB errors are mapped to generic messages, with file paths replaced by `<path>`. Gemini errors are logged, not shown.
- Markdown in Gemini's `notes` and in error text is escaped before display. Without this, a prompt-injected answer could plant phishing links or remote tracking images on the page.
- Raw collection logs are visible to admins only.
- `toolbarMode = "viewer"`, so visitors don't see developer options.
- Telemetry is off, static serving is off, and file uploads are capped at 1 MB.

### Transport and browser
- XSRF protection and CORS protection are on (Streamlit defaults, now pinned explicitly).
- On the LAN server, Caddy provides HTTPS (`deploy/Caddyfile`) and Streamlit listens on localhost only.

### Audit log
`reddit_kolkata/logs/audit.log` records JSON lines for login success, failure and lockout, logout and timeout, queries (accepted, rejected or failed, with the question and SQL), rate-limit hits, and collection events. Passwords and secrets are never logged. The file rotates at 5 MB and keeps 5 files.

### Secrets
- `.env` and `.streamlit/secrets.toml` are gitignored. `.streamlit/secrets.toml.example` lists the keys that are needed.
- On the server, secrets go in `~/reddit-dashboard/.env` with mode `600`.

## Deployment checklist

Follow [deploy/README.md](deploy/README.md). In addition:

- [ ] Use different passwords for users and admins, 12+ characters each.
- [ ] Set a **billing budget and alert** on the Google Cloud project behind the Gemini key, and restrict the key to the Generative Language API only.
- [ ] Run `pip-audit -r requirements.txt` and update flagged packages.
- [ ] Use Python 3.11 or later on the server.

## Known limits

- **Client identity.** Limits are keyed by IP. A direct connection uses its real address and ignores headers; behind Caddy, only the last `X-Forwarded-For` entry (added by Caddy) is used.
- **Single instance.** Limiter state lives in memory per process and resets when the app restarts. Running several replicas would need a shared store such as Redis.
- **One server.** Data and audit logs live on the server's disk. Set up the nightly backup in `deploy/backup.sh`.
- **Personal data.** The dataset contains Reddit usernames. Consider whether showing raw `author` values publicly fits your data-use terms.
- **Login method.** The login is a shared password. For named accounts, use Streamlit's built-in OIDC (`st.login`) with Google, or put the app behind Cloudflare Access.
