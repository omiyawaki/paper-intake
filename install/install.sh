#!/bin/bash
# Install paper_intake's external assets to their system locations.
# Run from the repo root: ./install/install.sh
#
# Layout:
#   install/                  backend poller plist (work only)
#   install/mm/               legacy backend plists, now installed on work
#   install/mb/               legacy local-frontend plists for mb only
#   install/skills/add-paper/ Claude Code skill (cross-machine)
#
# Dispatch is by LocalHostName. work is the only active backend; home is
# retired and this installer disables any stale paper_intake agents there.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/.." && pwd)"
HOST="$(scutil --get LocalHostName 2>/dev/null || hostname -s)"
UID_NUM="$(id -u)"

echo "Repo: $REPO"
echo "Host: $HOST"

is_host_in() {
    local needle="$1"; shift
    local candidate
    for candidate in "$@"; do
        [[ "$needle" == "$candidate" ]] && return 0
    done
    return 1
}

install_plist() {
    local src="$1"
    local dest="$HOME/Library/LaunchAgents/$(basename "$src")"
    install -m 644 "$src" "$dest"
    launchctl unload "$dest" 2>/dev/null || true
    launchctl enable "gui/$UID_NUM/$(/usr/libexec/PlistBuddy -c 'Print :Label' "$dest")" 2>/dev/null || true
    launchctl load -w "$dest"
    echo "Installed launchd job: $dest"
}

disable_label() {
    local label="$1"
    local plist="$HOME/Library/LaunchAgents/$label.plist"
    launchctl bootout "gui/$UID_NUM" "$plist" >/dev/null 2>&1 || true
    launchctl disable "gui/$UID_NUM/$label" >/dev/null 2>&1 || true
    launchctl unload -w "$plist" >/dev/null 2>&1 || true
    echo "Disabled launchd job if present: $label"
}

# 1) Claude Code skill for "add this paper" CLI invocations.
SKILL_DIR="$HOME/.claude/skills/add-paper"
mkdir -p "$SKILL_DIR"
install -m 644 "$HERE/skills/add-paper/SKILL.md" "$SKILL_DIR/SKILL.md"
echo "Installed add-paper skill to $SKILL_DIR"

# 2) LaunchAgents by host role.
if is_host_in "$HOST" home; then
    disable_label com.miyawaki.paperintake
    disable_label com.miyawaki.paper-intake-digest
    disable_label com.miyawaki.paper-intake-inbox-watch
    disable_label com.miyawaki.paper-intake-backlog-server
    disable_label com.miyawaki.paper-intake-frontend
    echo "home is retired for paper_intake backend work; no LaunchAgents installed."
elif is_host_in "$HOST" work mm; then
    disable_label com.miyawaki.paper-intake-frontend
    for f in "$HERE"/*.plist "$HERE/mm"/*.plist; do
        [ -e "$f" ] || continue
        install_plist "$f"
    done
elif is_host_in "$HOST" mb; then
    for f in "$HERE/mb"/*.plist; do
        [ -e "$f" ] || continue
        install_plist "$f"
    done
else
    echo "Warning: host '$HOST' has no paper_intake LaunchAgent role."
fi

echo
echo "Done. Next steps:"
echo "  - pip3 install playwright feedparser"
echo "  - /usr/bin/python3 -m playwright install chromium"
echo "  - generate an app-specific password at appleid.apple.com and:"
echo "      security add-generic-password -s paper_intake.imap \\"
echo "          -a omiyawaki@icloud.com -w 'xxxx-xxxx-xxxx-xxxx' -U"
echo "  - edit interests_context.md to reflect your preferences"
