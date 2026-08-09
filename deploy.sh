#!/bin/bash
# Deploy paper_intake source to the canonical backend host (home).
# Only syncs code + config. Never touches runtime state, logs, or lock files.
#
# The home backend owns publisher, archive, queue, and digest roles.
set -e

DEST="home.tail5169ee.ts.net:tools/paper_intake/"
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
