#!/bin/bash
# A compatible previous release can use the current database without losing new bookings.
set -euo pipefail
[[ $EUID = 0 ]] || { echo "Als root im geprüften Quellverzeichnis ausführen."; exit 1; }
cd "$(dirname "$0")/.."
current=$(cat /opt/sondercall/current/COMMIT)
[[ $current =~ ^[0-9a-f]{40}$ ]] || exit 1
echo "Aktiv: $current"
git log -10 --format='%H %cs %s' "$current"
read -rp 'Vollständige Commit-ID des geprüften früheren Stands: ' target
[[ $target =~ ^[0-9a-f]{40}$ && $target != "$current" ]] || exit 1
git merge-base --is-ancestor "$target" "$current"
if ! git diff --quiet "$target" "$current" -- deploy sondercall/migrations sondercall/updater.py; then
    echo 'Systemdateien oder Schema weichen ab. Passende Sicherung und manuelle Rückkehr laut README erforderlich.'
    exit 1
fi
echo 'Die aktuelle Datenbank bleibt erhalten. Der Installer sichert vor dem Wechsel und prüft den Dienst.'
read -rp 'Zur Bestätigung ZURÜCK eingeben: ' answer
[[ $answer == ZURÜCK ]] || exit 1
work=$(mktemp -d /root/sondercall-release.XXXXXXXX)
git worktree add --detach "$work" "$target"
trap 'git worktree remove "$work"' EXIT
bash "$work/deploy/install.sh"
