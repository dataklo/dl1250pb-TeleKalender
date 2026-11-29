#!/bin/bash
set -euo pipefail
umask 0027
[[ $EUID -eq 0 ]] || { echo 'Installation als root im dedizierten Container ausführen.' >&2; exit 1; }
source /etc/os-release
case "$ID:$VERSION_ID" in
    debian:13|ubuntu:26.04) ;;
    *) echo 'Die Installation setzt Debian 13 oder Ubuntu 26.04 LTS voraus.' >&2; exit 1 ;;
esac
[[ -d /run/systemd/system ]] || { echo 'Der Container muss mit systemd gestartet sein.' >&2; exit 1; }
cd "$(dirname "$0")/.."
src=$PWD
commit=$(git rev-parse --verify 'HEAD^{commit}')
if [[ -n $(git status --porcelain --untracked-files=normal) ]]; then
    echo 'Zuerst einen sauberen Projekt-Commit auschecken.' >&2
    exit 1
fi
if [[ -L /opt/sondercall/current && $(readlink /opt/sondercall/current) != "releases/$commit" ]]; then
    echo 'Für einen bestehenden anderen Stand den Update- oder Wartungsweg verwenden.' >&2
    exit 1
fi
apt-get update
apt-get install -y git python3 python3-venv sudo ca-certificates curl openssl espeak-ng sox openssh-client nginx
"$src/deploy/install-asterisk.sh"
getent group sondercall >/dev/null || groupadd --system sondercall
getent group asterisk >/dev/null || groupadd --system asterisk
id asterisk >/dev/null 2>&1 || useradd --system --gid asterisk --home-dir /var/lib/asterisk --shell /usr/sbin/nologin asterisk
usermod -aG sondercall asterisk
for user in sondercall-web sondercall-update; do
    id "$user" >/dev/null 2>&1 || useradd --system --gid sondercall --home-dir /nonexistent --shell /usr/sbin/nologin "$user"
done
install -d -o sondercall-update -g sondercall -m 2750 /opt/sondercall /opt/sondercall/releases
install -d -o sondercall-update -g sondercall -m 0700 /var/backups/sondercall
install -d -o root -g sondercall -m 2770 /var/lib/sondercall
install -d -o asterisk -g sondercall -m 2750 /var/lib/sondercall-sip
install -d -o root -g sondercall -m 0750 /etc/sondercall
install -d -o root -g asterisk -m 0750 /etc/asterisk
install -d -o asterisk -g asterisk -m 0750 /var/lib/asterisk /var/lib/asterisk/agi-bin \
    /var/log/asterisk /var/spool/asterisk /var/lib/sondercall-audio
install -d -o root -g asterisk -m 0750 /var/lib/sondercall-audio/recorded
install -d -m 0755 /usr/local/lib/sondercall
if [[ ! -f /etc/sondercall/config.toml ]]; then
    secret=$(python3 -c 'import secrets; print(secrets.token_hex(32))')
    sed "s/^secret = .*/secret = \"$secret\"/" deploy/config.example.toml > /etc/sondercall/config.toml
    chown root:sondercall /etc/sondercall/config.toml
    chmod 0640 /etc/sondercall/config.toml
fi
for name in asterisk pjsip extensions rtp modules; do
    if [[ ! -e /etc/asterisk/$name.conf ]]; then
        install -g asterisk -m 0640 "deploy/$name.conf.example" "/etc/asterisk/$name.conf"
    else
        printf 'Vorhandene Datei behalten: /etc/asterisk/%s.conf\n' "$name"
    fi
done
if [[ ! -f /etc/sondercall/ssh_config ]]; then
    install -g sondercall -m 0640 deploy/ssh_config.example /etc/sondercall/ssh_config
fi
install -o root -g asterisk -m 0750 deploy/sondercall-agi /var/lib/asterisk/agi-bin/sondercall-agi
install -o root -m 0755 deploy/sondercall-web /usr/local/lib/sondercall/web
install -o root -m 0755 deploy/sondercall-mail /usr/local/lib/sondercall/mail
install -o root -g root -m 0644 sondercall/sip_status.py /usr/local/lib/sondercall/sip_status.py
for unit in deploy/*.service deploy/*.timer; do install -m 0644 "$unit" /etc/systemd/system/; done
printf '%s\n' 'sondercall-update ALL=(root) NOPASSWD: /usr/bin/systemctl restart sondercall-web.service' > /etc/sudoers.d/sondercall-update
chmod 0440 /etc/sudoers.d/sondercall-update
visudo -cf /etc/sudoers.d/sondercall-update
release="/opt/sondercall/releases/$commit"
if [[ ! -f $release/COMMIT ]]; then
    install -d -o sondercall-update -g sondercall -m 2750 "$release"
    git archive "$commit" | runuser -u sondercall-update -- tar -xf - -C "$release"
    runuser -u sondercall-update -- python3 -m venv "$release/.venv"
    runuser -u sondercall-update -- "$release/.venv/bin/pip" install --no-input --no-cache-dir --only-binary=:all: -r "$release/requirements.txt"
    (
        cd "$release"
        runuser -u sondercall-update -- .venv/bin/python -m unittest discover -s tests
        runuser -u sondercall-update -- .venv/bin/python -m sondercall.manage verify
    )
    printf '%s\n' "$commit" > "$release/COMMIT"
fi
bootstrap=/usr/local/lib/sondercall/bootstrap
if [[ ! -x $bootstrap/.venv/bin/python || ! -f $bootstrap/sondercall/updater.py ]]; then
    install -d -m 0755 "$bootstrap"
    git archive "$commit" sondercall | tar -xf - -C "$bootstrap"
    chown -R root:root "$bootstrap"
    chmod -R a+rX "$bootstrap"
    (umask 0022; python3 -m venv "$bootstrap/.venv")
    (umask 0022; "$bootstrap/.venv/bin/pip" install --no-input --no-cache-dir --only-binary=:all: -r "$src/requirements.txt")
fi
if [[ ! -L /opt/sondercall/current ]]; then
    (cd "$release"; runuser -u sondercall-update -- sh -c 'umask 0007; exec .venv/bin/python -m sondercall.manage migrate')
    ln -s "releases/$commit" /opt/sondercall/current
fi
# SQLite creates new files without group-write by default. Web, AGI and worker
# share the database via the dedicated runtime group.
test -f /var/lib/sondercall/state.sqlite3
chown sondercall-update:sondercall /var/lib/sondercall/state.sqlite3
chmod 0660 /var/lib/sondercall/state.sqlite3
systemctl daemon-reload
systemctl enable --now sondercall-web.service sondercall-update.service sondercall-mail.timer sondercall-sip-status.timer
"$src/deploy/install-http-proxy.sh"
printf 'Installiert: %s\nAsterisk erst nach lokaler SIP-Konfiguration aktivieren. Siehe README.md.\n' "$commit"
