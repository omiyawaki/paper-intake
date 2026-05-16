#!/bin/bash
# Deploy paper_intake source to the canonical backend host (work).
# Only syncs code + config. Never touches runtime state, logs, or lock files.
#
# The backend moved from `home` to `work` so PDF fetches see Union's
# institutional IP — unlocks publisher subscriptions that the
# residential home IP can't reach.
set -e

DEST="work.tail5169ee.ts.net:tools/paper_intake/"
SRC="$(dirname "$0")/"

rsync -av \
    --exclude='frontend.py' \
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
