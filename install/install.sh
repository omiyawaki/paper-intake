#!/bin/bash
# Install paper_intake's external assets to their system locations.
# Run from the repo root: ./install/install.sh
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/.." && pwd)"

echo "Repo: $REPO"

# 1) launchd plist for the polling worker (RSS + Mail via IMAP, one tick)
PLIST_DEST="$HOME/Library/LaunchAgents/com.miyawaki.paperintake.plist"
install -m 644 "$HERE/com.miyawaki.paperintake.plist" "$PLIST_DEST"
launchctl unload "$PLIST_DEST" 2>/dev/null || true
launchctl load -w "$PLIST_DEST"
echo "Installed launchd job: $PLIST_DEST"

# 2) Claude Code skill for "add this paper" CLI invocations
SKILL_DIR="$HOME/.claude/skills/add-paper"
mkdir -p "$SKILL_DIR"
install -m 644 "$HERE/skills/add-paper/SKILL.md" "$SKILL_DIR/SKILL.md"
echo "Installed add-paper skill to $SKILL_DIR"

echo
echo "Done. Next steps:"
echo "  - pip3 install playwright feedparser"
echo "  - /usr/bin/python3 -m playwright install chromium"
echo "  - generate an app-specific password at appleid.apple.com and:"
echo "      security add-generic-password -s paper_intake.imap \\"
echo "          -a omiyawaki@icloud.com -w 'xxxx-xxxx-xxxx-xxxx' -U"
echo "  - edit interests_context.md to reflect your preferences"
