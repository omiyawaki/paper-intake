#!/bin/bash
# Install paper_intake's external assets to their system locations.
# Run from the repo root: ./install/install.sh
#
# Layout:
#   install/                  cross-machine assets (the polling worker plist)
#   install/mb/               assets installed only on mb
#   install/mm/               assets installed only on mm
#   install/skills/add-paper/ Claude Code skill (cross-machine)
#
# Dispatch is by LocalHostName ("mb" or "mm"). Other hostnames install
# only the shared assets and warn.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/.." && pwd)"
HOST="$(scutil --get LocalHostName 2>/dev/null || hostname -s)"

echo "Repo: $REPO"
echo "Host: $HOST"

install_plist() {
    local src="$1"
    local dest="$HOME/Library/LaunchAgents/$(basename "$src")"
    install -m 644 "$src" "$dest"
    launchctl unload "$dest" 2>/dev/null || true
    launchctl load -w "$dest"
    echo "Installed launchd job: $dest"
}

# 1) Shared launchd plists (every host)
for f in "$HERE"/*.plist; do
    [ -e "$f" ] || continue
    install_plist "$f"
done

# 2) Host-specific launchd plists
case "$HOST" in
    mb|mm)
        if [ -d "$HERE/$HOST" ]; then
            for f in "$HERE/$HOST"/*.plist; do
                [ -e "$f" ] || continue
                install_plist "$f"
            done
        fi
        ;;
    *)
        echo "Warning: host '$HOST' has no machine-specific plists — installing shared only."
        ;;
esac

# 3) Claude Code skill for "add this paper" CLI invocations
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
