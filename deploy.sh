#!/bin/bash
# Deploy paper_intake source to Mac mini.
# Only syncs code + config. Never touches runtime state, logs, or lock files.
set -e

DEST="mm:tools/paper_intake/"
SRC="$(dirname "$0")/"

rsync -av \
    --exclude='mb_server.py' \
    --include='*.py' \
    --include='README.md' \
    --include='SETUP.md' \
    --include='interests.md' \
    --include='interests_context.md' \
    --include='feeds.json' \
    --include='publishers.json' \
    --include='install/' \
    --include='install/**' \
    --include='fixtures/' \
    --include='fixtures/**' \
    --include='deploy.sh' \
    --include='.gitignore' \
    --exclude='*' \
    "$SRC" "$DEST"

echo "Deployed to $DEST"
