#!/bin/bash
# Install paper_intake's external assets to their system locations.
# Run from the repo root: ./install/install.sh
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/.." && pwd)"

echo "Repo: $REPO"

# 1) Mail rule handler: copy source + compile to .scpt where Mail loads it
MAIL_DIR="$HOME/Library/Application Scripts/com.apple.mail"
mkdir -p "$MAIL_DIR"
install -m 644 "$HERE/scholar_alerts_handler.applescript" "$MAIL_DIR/"
osacompile -o "$MAIL_DIR/scholar_alerts_handler.scpt" \
           "$MAIL_DIR/scholar_alerts_handler.applescript"
echo "Installed Mail rule handler to $MAIL_DIR"
echo "  -> set up the Mail rule manually: see SETUP.md"

# 2) launchd plist for the polling worker
PLIST_DEST="$HOME/Library/LaunchAgents/com.miyawaki.paperintake.plist"
install -m 644 "$HERE/com.miyawaki.paperintake.plist" "$PLIST_DEST"
launchctl unload "$PLIST_DEST" 2>/dev/null || true
launchctl load -w "$PLIST_DEST"
echo "Installed launchd job: $PLIST_DEST"

# 3) Claude Code skill for "add this paper" CLI invocations
SKILL_DIR="$HOME/.claude/skills/add-paper"
mkdir -p "$SKILL_DIR"
install -m 644 "$HERE/skills/add-paper/SKILL.md" "$SKILL_DIR/SKILL.md"
echo "Installed add-paper skill to $SKILL_DIR"

echo
echo "Done. Next steps:"
echo "  - pip3 install playwright"
echo "  - /usr/bin/python3 -m playwright install chromium"
echo "  - configure the Mail.app rule per SETUP.md"
echo "  - edit interests_context.md to reflect your preferences"
