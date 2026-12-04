#!/bin/bash
# Install (or remove) the two launchd jobs that make RentSearch run by itself:
#   com.rentsearch.worker   keeps the job worker alive
#   com.rentsearch.daily    runs the pipeline every morning at 7:00
#
#   ./launchd/install.sh            install and start both
#   ./launchd/install.sh uninstall  stop and remove both
#   ./launchd/install.sh status     show whether they are loaded
set -euo pipefail

PROJECT="$(cd "$(dirname "$0")/.." && pwd)"
AGENTS="$HOME/Library/LaunchAgents"
LABELS=(com.rentsearch.worker com.rentsearch.daily)
ACTION="${1:-install}"

uid="$(id -u)"

case "$ACTION" in
install)
    mkdir -p "$AGENTS" "$PROJECT/data/logs"
    for label in "${LABELS[@]}"; do
        template="$PROJECT/launchd/$label.plist.template"
        target="$AGENTS/$label.plist"
        sed "s|__PROJECT__|$PROJECT|g" "$template" > "$target"
        # bootout first so re-running this script is safe.
        launchctl bootout "gui/$uid/$label" 2>/dev/null || true
        launchctl bootstrap "gui/$uid" "$target"
        echo "installed $label"
    done
    echo
    echo "Both jobs are running. The pipeline will run at 7:00 each morning."
    echo "Logs: $PROJECT/data/logs/"
    ;;
uninstall)
    for label in "${LABELS[@]}"; do
        launchctl bootout "gui/$uid/$label" 2>/dev/null || true
        rm -f "$AGENTS/$label.plist"
        echo "removed $label"
    done
    ;;
status)
    for label in "${LABELS[@]}"; do
        if launchctl print "gui/$uid/$label" >/dev/null 2>&1; then
            echo "$label: loaded"
        else
            echo "$label: not loaded"
        fi
    done
    ;;
*)
    echo "usage: $0 [install|uninstall|status]" >&2
    exit 2
    ;;
esac
