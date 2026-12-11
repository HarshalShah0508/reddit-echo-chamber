#!/usr/bin/env bash
# Run on your own machine: sends the last COMMITTED code to the server.
# Untracked files (.env, data) are never sent, and server data is never touched.
#
# Usage: deploy/deploy.sh [user@host]
set -euo pipefail

TARGET="${1:-reddit@172.16.88.100}"
cd "$(git rev-parse --show-toplevel)"

if [ -n "$(git status --porcelain)" ]; then
    echo "Note: uncommitted changes will NOT be deployed."
fi

git archive HEAD app.py security.py requirements.txt .streamlit reddit_kolkata deploy \
    | ssh "$TARGET" 'mkdir -p ~/reddit-dashboard && tar -x -C ~/reddit-dashboard'

echo "Code sent. On the server run:"
echo "  cd ~/reddit-dashboard && .venv/bin/pip install -r requirements.txt"
echo "  sudo systemctl restart reddit-dashboard    # not while a collection is running"
