#!/usr/bin/env bash
set -euo pipefail

if [[ $# -ne 0 ]]; then
    printf '%s\n' 'Aufruf: bash tools/build-putty-installer.sh > dl1250pb-putty-install.sh' >&2
    exit 1
fi

repo=$(cd "$(dirname "$0")/.." && pwd)
ref=refs/heads/main
commit=$(git -C "$repo" rev-parse --verify "$ref^{commit}")
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
git -C "$repo" bundle create "$work/project.bundle" "$ref"
if [[ $(git bundle list-heads "$work/project.bundle" "$ref") != "$commit $ref" ]]; then
    printf '%s\n' 'Der Branch main hat sich während des Builds geändert. Einfügeskript neu erzeugen.' >&2
    exit 1
fi
read -r checksum _ < <(sha256sum "$work/project.bundle")

cat <<'INSTALLER_HEADER'
#!/usr/bin/env bash
# Den gesamten Inhalt in die Root-Shell des Proxmox-Containers einfügen.
bash <<'DL1250PB_INSTALL'
set -euo pipefail
umask 077
INSTALLER_HEADER
printf 'commit=%s\nchecksum=%s\n' "$commit" "$checksum"
cat <<'INSTALLER_BODY'
checkout=/root/sondercall-src
origin=https://github.com/dataklo/dl1250pb-TeleKalender.git

fail() {
    printf 'Installation abgebrochen: %s\n' "$1" >&2
    exit 1
}

if [[ $EUID -ne 0 ]]; then
    fail 'In PuTTY zuerst eine Root-Shell im Container öffnen.'
fi
source /etc/os-release
case "$ID:$VERSION_ID" in
    debian:13|ubuntu:26.04) ;;
    *) fail 'Dieses Skript setzt Debian 13 oder Ubuntu 26.04 LTS im Proxmox-LXC voraus.' ;;
esac
if [[ ! -d /run/systemd/system ]]; then
    fail 'Der Container muss mit systemd gestartet sein.'
fi

extract_bundle() {
    base64 --decode <<'DL1250PB_BUNDLE'
INSTALLER_BODY
base64 "$work/project.bundle"
cat <<'INSTALLER_FOOTER'
DL1250PB_BUNDLE
}

if [[ -L $checkout ]]; then
    fail "$checkout ist ein Symlink. Der bestehende Pfad wird beibehalten."
fi

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y git ca-certificates

if [[ -e $checkout ]]; then
    [[ -d $checkout/.git ]] || fail "$checkout ist bereits belegt."
    actual=$(git -C "$checkout" rev-parse --verify 'HEAD^{commit}')
    [[ $actual == "$commit" ]] ||
        fail "$checkout enthält einen anderen Commit. Zuerst dort git pull --ff-only origin main ausführen und das Einfügeskript neu erzeugen."
    [[ $(git -C "$checkout" remote get-url origin) == "$origin" ]] ||
        fail "$checkout ist mit einem anderen Git-Remote verknüpft."
else
    work=$(mktemp -d)
    trap 'rm -rf -- "$work"' EXIT
    extract_bundle > "$work/project.bundle"
    printf '%s  %s\n' "$checksum" "$work/project.bundle" | sha256sum --check --status ||
        fail 'Die Prüfsumme stimmt nicht. Die vollständige Datei erneut in PuTTY einfügen.'
    printf '%s refs/heads/main\n' "$commit" > "$work/expected-ref"
    git bundle list-heads "$work/project.bundle" refs/heads/main > "$work/actual-ref"
    cmp -s "$work/expected-ref" "$work/actual-ref" ||
        fail 'Die mitgelieferte Git-Referenz stimmt nicht.'
    git clone --branch main --single-branch "$work/project.bundle" "$checkout"
    git -C "$checkout" remote set-url origin "$origin"
fi

bash "$checkout/deploy/install.sh"

ready=false
for ((attempt=0; attempt<20; attempt++)); do
    if response=$(curl --silent --fail --max-time 2 --noproxy '*' http://127.0.0.1/health) &&
        [[ $response == *"\"commit\":\"$commit\""* ]]; then
        ready=true
        break
    fi
    sleep 1
done
if [[ $ready != true ]]; then
    fail 'Die Webverwaltung auf Port 80 meldet den installierten Commit nicht. Details mit journalctl -u nginx -u sondercall-web -n 60 --no-pager prüfen.'
fi

cd /opt/sondercall/current
admin=$(/usr/bin/python3 -I - <<'PY'
import sqlite3

with sqlite3.connect("file:/var/lib/sondercall/state.sqlite3?mode=ro", uri=True) as db:
    print(db.execute("SELECT EXISTS (SELECT 1 FROM admin WHERE id = 1)").fetchone()[0])
PY
)
if [[ $admin == 0 ]]; then
    if [[ -t 1 ]]; then
        printf '\n%s\n' 'Jetzt das Betreiberpasswort setzen (mindestens 12 Zeichen).'
        runuser --pty -u sondercall-web -- sh -c \
            'umask 0007; exec .venv/bin/python -m sondercall.manage password' </dev/tty
    else
        printf '%s\n' 'Betreiberpasswort in einer interaktiven Root-Shell setzen:' \
            "cd /opt/sondercall/current && runuser --pty -u sondercall-web -- sh -c 'umask 0007; exec .venv/bin/python -m sondercall.manage password'"
    fi
fi

printf '\nWebverwaltung auf Port 80 für Commit %.12s geprüft.\n' "$commit"
printf '%s\n' \
    'Im internen Netz im Browser https://CONTAINER-IP/ öffnen. Nach der Anmeldung zeigt Status die Betriebsbereitschaft.' \
    'SIP, Nextcloud und SMTP in der Webverwaltung unter Einstellungen einrichten.' \
    "Erster Testanruf und Zugriff per SSH-Tunnel: $checkout/README.md"
DL1250PB_INSTALL
INSTALLER_FOOTER
