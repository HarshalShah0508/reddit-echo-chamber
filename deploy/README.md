# Deploying on the LAN server (`reddit@172.16.88.100`)

The server holds the data and runs the dashboard. Nothing is uploaded to a cloud service.

```
Browser on LAN --HTTPS--> Caddy --> Streamlit on 127.0.0.1:8501 (systemd)

~/reddit-dashboard/   code, .venv, .env        replaced on each deploy
~/reddit-data/        raw/ processed/ parquet/ subreddit_metadata/ logs/
                      collection_state.csv collection_log.csv
~/backups/            nightly backups
```

## 1. Check the server

```bash
ssh reddit@172.16.88.100
uname -a; cat /etc/os-release; python3 --version
free -h; df -h ~; nproc
sudo -v && echo HAS_SUDO || echo NO_SUDO
ip -4 addr | grep inet
find ~ -maxdepth 4 -type d -name reddit_kolkata
curl -sS -o /dev/null -w "%{http_code}\n" https://generativelanguage.googleapis.com
curl -sS -o /dev/null -w "%{http_code}\n" https://arctic-shift.photon-reddit.com
```

You need Python 3.11 or 3.12, preferably 8 GB of RAM or more (each collection rebuilds all
tables in memory), 10 GB of free disk, and both `curl` calls connecting (any status code is
fine). A certificate error means the network intercepts TLS: get its CA certificate from
the network admin and set `SSL_CERT_FILE` and `REQUESTS_CA_BUNDLE` in `.env`. Do not turn
certificate verification off.

## 2. Create the data folder (on the server)

Set `OLD` to the existing `reddit_kolkata` folder found above.

```bash
OLD=/path/to/reddit_kolkata
mkdir -p ~/backups ~/reddit-data
tar czf ~/backups/before-deploy.tar.gz -C "$(dirname "$OLD")" reddit_kolkata
cd "$OLD"
cp -a raw processed parquet subreddit_metadata collection_state.csv collection_log.csv ~/reddit-data/
chmod -R go-rwx ~/reddit-data ~/backups
```

First compare `collection_state.csv` and the folders under `raw/` with the copy on your own
machine. If yours is newer, copy it to the server before this step. After deployment the
server copy is the master: never copy older data over it.

## 3. Send the code (on your machine)

```bash
git commit ...          # only committed code is deployed
deploy/deploy.sh
```

## 4. Install and configure (on the server)

```bash
cd ~/reddit-dashboard
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python security.py hash-password     # run twice: user and admin passwords
nano .env
chmod 600 .env
```

`.env`:

```
GEMINI_API_KEY=...
APP_PASSWORD_HASH='pbkdf2_sha256$...'
ADMIN_PASSWORD_HASH='pbkdf2_sha256$...'
REDDIT_DATA_DIR=/home/reddit/reddit-data
```

Only admins can collect or update subreddits. Do not add Bright Data keys or
`ALLOW_UNAUTHENTICATED`.

Test before installing the service:

```bash
.venv/bin/streamlit run app.py --server.address 127.0.0.1
# on your machine:  ssh -L 8501:127.0.0.1:8501 reddit@172.16.88.100
# then open          http://localhost:8501
```

## 5. Run permanently

With sudo:

```bash
sudo cp deploy/reddit-dashboard.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now reddit-dashboard
sudo apt install caddy
sudo cp deploy/Caddyfile /etc/caddy/Caddyfile && sudo systemctl reload caddy
```

Apache already serves port 80 on this server; Caddy uses only 443 and leaves it alone.
The firewall (`ufw`) is inactive. Don't enable it without checking with whoever else uses the
server, since it would block their services. Streamlit itself listens only on localhost.

Open `https://172.16.88.100`. Browsers show a certificate warning until Caddy's root
certificate is installed on that computer.

Without sudo, follow the instructions at the top of `reddit-dashboard.user.service` and
`Caddyfile`. The address becomes `https://172.16.88.100:8443`.

## 6. Operate

| Task | Command |
|---|---|
| Nightly backup | add the cron line at the top of `backup.sh` |
| Update the code | `deploy/deploy.sh`, then restart the service (not during a collection) |
| Service logs | `journalctl -u reddit-dashboard -f` |
| Security log | `tail -f ~/reddit-data/logs/audit.log` |

Copy a backup to another machine every week. A backup on the same disk does not survive a
disk failure.

## 7. Check it works

- From another computer on the LAN, `https://172.16.88.100` loads and port 8501 does not.
- Five wrong passwords lock you out.
- `audit.log` shows LAN IP addresses.
- As admin, add a small subreddit. It appears in `~/reddit-data/raw/` and can be queried.
- Watch memory with `free -h` during that collection.
- After a reboot the dashboard comes back and the data is still there.
