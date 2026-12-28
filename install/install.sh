#!/bin/bash
# Install paper_intake's external assets to their system locations.
# Run from the repo root: ./install/install.sh
#
# Layout:
#   install/                  fractus backend poller plist
#   install/mini/             remaining fractus backend plists
#   install/mb/               legacy local-frontend plists for mb only
#   install/skills/add-paper/ Claude Code skill (cross-machine)
#
# Dispatch is by LocalHostName. fractus owns publisher, archive, queue, inbox,
# and digest roles. The retired work/mm branch only removes old jobs.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/.." && pwd)"
RUNNER_INSTALLER="$HOME/tools/bringup/bin/install-tools-python-runner"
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
    rm -f "$plist"
    echo "Disabled launchd job if present: $label"
}

# 1) LLM skills for "add this paper" CLI invocations.
# Install to both .claude and .grok (and .cursor if exists) for compatibility.
for SKILL_BASE in "$HOME/.claude" "$HOME/.grok" "$HOME/.cursor"; do
    if [ -d "$SKILL_BASE" ] || [ "$SKILL_BASE" = "$HOME/.grok" ]; then
        SKILL_DIR="$SKILL_BASE/skills/add-paper"
        mkdir -p "$SKILL_DIR"
        install -m 644 "$HERE/skills/add-paper/SKILL.md" "$SKILL_DIR/SKILL.md"
        echo "Installed add-paper skill to $SKILL_DIR"
    fi
done

if ! is_host_in "$HOST" mini fractus work mm mb; then
    echo "Warning: host '$HOST' has no paper_intake LaunchAgent role."
    exit 0
fi

if is_host_in "$HOST" work mm; then
    disable_label com.miyawaki.paperintake
    disable_label com.miyawaki.paper-intake-digest
    disable_label com.miyawaki.paper-intake-inbox-watch
    disable_label com.miyawaki.paper-intake-backlog-server
    disable_label com.miyawaki.paper-intake-frontend
    disable_label com.miyawaki.paper-intake-archive-worker
    echo "work/mm: paper-intake backend migrated to mini; stale jobs removed."
    exit 0
fi

# Protected-library LaunchAgents use one signed, stable TCC launch parent.
# Python remains the child runtime and can change without invalidating the
# privacy grant.
if [ ! -x "$RUNNER_INSTALLER" ]; then
    echo "Tools Python Runner installer not found at $RUNNER_INSTALLER" >&2
    exit 1
fi
"$RUNNER_INSTALLER" >/dev/null
if ! "$HOME/tools/bringup/bin/check-python-runtime-migration" --privacy-probe-only; then
    echo "Grant Full Disk Access to $HOME/Applications/ToolsPythonRunner.app, then rerun." >&2
    exit 1
fi

# 2) LaunchAgents by host role.
if is_host_in "$HOST" mini fractus; then
    # fractus owns every backend role. Its residential network can use the
    # publisher/OA path and the archive lane.
    disable_label com.miyawaki.paper-intake-frontend
    for f in "$HERE"/*.plist "$HERE/mini"/*.plist; do
        [ -e "$f" ] || continue
        install_plist "$f"
    done
    echo "mini: installed paper-intake backend and archive worker."
elif is_host_in "$HOST" mb; then
    disable_label com.miyawaki.paper-intake-archive-worker
    for f in "$HERE/mb"/*.plist; do
        [ -e "$f" ] || continue
        install_plist "$f"
    done
fi

echo
echo "Done. Next steps:"
echo "  - ~/tools/bringup/bin/setup-python-env.sh"
echo "  - ~/tools/bringup/python-env/.pixi/envs/tools/bin/python -m playwright install chromium"
echo "  - on Linux: python -m playwright install-deps chromium"
echo "  - generate an app-specific password at appleid.apple.com and:"
echo "      security add-generic-password -s paper_intake.imap \\"
echo "          -a omiyawaki@icloud.com -w 'xxxx-xxxx-xxxx-xxxx' -U"
echo "  - edit interests_context.md to reflect your preferences"
