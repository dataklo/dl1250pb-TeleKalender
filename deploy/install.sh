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

fail() {
    printf 'Installation abgebrochen: %s\n' "$1" >&2
    exit 1
}

exec {installer_lock}>>/run/sondercall-installer.lock
flock -n "$installer_lock" || fail 'Es läuft bereits eine Installation.'

install_system_packages() {
    echo "[1/5] Systempakete und Asterisk vorbereiten"
    apt-get update
    apt-get install -y git python3 python3-venv sudo ca-certificates curl openssl espeak-ng sox openssh-client nginx bzip2 libgomp1 restic
    "$src/deploy/install-asterisk.sh"
}
if [[ ! -L /opt/sondercall/current ]]; then
    install_system_packages
fi
getent group sondercall >/dev/null || groupadd --system sondercall
getent group asterisk >/dev/null || groupadd --system asterisk
id asterisk >/dev/null 2>&1 || useradd --system --gid asterisk --home-dir /var/lib/asterisk --shell /usr/sbin/nologin asterisk
usermod -aG sondercall asterisk
for user in sondercall-web sondercall-update; do
    id "$user" >/dev/null 2>&1 || useradd --system --gid sondercall --home-dir /nonexistent --shell /usr/sbin/nologin "$user"
done
[[ ! -L /opt/sondercall ]] || fail '/opt/sondercall ist ein Symlink.'
install -d -o sondercall-update -g sondercall -m 2750 /opt/sondercall
runuser -u sondercall-update -- install -d -m 2750 /opt/sondercall/releases
install -d -o sondercall-update -g sondercall -m 0700 /var/backups/sondercall
install -d -o root -g root -m 0700 /var/backups/sondercall-manual
install -d -o root -g sondercall -m 2770 /var/lib/sondercall
install -d -o asterisk -g sondercall -m 2750 /var/lib/sondercall-sip
install -d -o root -g sondercall -m 0750 /var/lib/sondercall-sip-config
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

state=/var/lib/sondercall
database=$state/state.sqlite3
root=/opt/sondercall
current=$root/current
release=$root/releases/$commit
bootstrap=/usr/local/lib/sondercall/bootstrap
bootstrap_root=/usr/local/lib/sondercall/bootstrap-releases
next_bootstrap=$bootstrap_root/$commit
maintenance=$state/maintenance
mail_timer=sondercall-mail.timer
sip_timers=(sondercall-backup.timer sondercall-sip-status.timer sondercall-sip-apply.timer)
units=(sondercall-web.service sondercall-update.service "$mail_timer" "${sip_timers[@]}")

# The lock holder runs unprivileged and refuses symlinks in the shared state.
state_tool=(/usr/bin/python3 -I -c "$(cat deploy/upgrade-state.py)")
as_update=(runuser -u sondercall-update --)
coproc INSTALL_LOCKS { umask 0007; "${as_update[@]}" "${state_tool[@]}" locks "$state" "$$"; }
exec {guard_in}>&"${INSTALL_LOCKS[1]}"
exec {guard_out}<&"${INSTALL_LOCKS[0]}"
open_lock() {
    local name=$1 message=$2 answer
    printf '%s\n' "$name" >&"$guard_in"
    read -r -t 5 answer <&"$guard_out" && [[ $answer == ready ]] || fail "$message"
}

open_lock update 'Der Update-Dienst ist gerade beschäftigt. Bitte danach erneut starten.'
previous=
if [[ -L $current ]]; then
    previous=$(readlink "$current")
    [[ $previous =~ ^releases/[0-9a-f]{40}$ &&
       -d $root/$previous && ! -L $root/$previous &&
       $(cat "$root/$previous/COMMIT") == "${previous#releases/}" ]] ||
        fail 'Das bestehende Release unter /opt/sondercall/current konnte nicht geprüft werden.'
elif [[ -e $current ]]; then
    fail '/opt/sondercall/current ist kein Release-Verweis.'
fi

if [[ -e $state/recovery.json || -L $state/recovery.json ||
      -e $maintenance || -L $maintenance ]]; then
    fail 'Es ist bereits eine Wartung oder Wiederherstellung aktiv. Zuerst deren Status prüfen.'
fi

operation() {
    (umask 0007; cd "$src"; /usr/bin/python3 -m sondercall.operations "$state" "$1")
}

automatic_maintenance=false
finish_operation() {
    if [[ $automatic_maintenance == true ]]; then
        operation "$1" || printf '%s\n' 'Betriebsmeldung konnte nicht gespeichert werden.' >&2
    fi
}

if [[ -n $previous ]]; then
    automatic_maintenance=true
    trap 'result=$?; (( result == 0 )) || finish_operation update_error' EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
    operation update_start
    install_system_packages
fi

[[ ! -L $release ]] || fail 'Das vorgesehene Release-Verzeichnis ist ein Symlink.'
echo "[2/5] Release und Python-Pakete prüfen"
if [[ ! -f $release/COMMIT ]]; then
    "${as_update[@]}" install -d -m 2750 "$release"
    git archive "$commit" | runuser -u sondercall-update -- tar -xf - -C "$release"
    runuser -u sondercall-update -- python3 -m venv "$release/.venv"
    "${as_update[@]}" bash "$release/deploy/install-python-packages.sh" \
        "$release/.venv/bin/python" "$release/requirements.txt"
    (
        cd "$release"
        runuser -u sondercall-update -- .venv/bin/python -m unittest discover -s tests
        runuser -u sondercall-update -- .venv/bin/python -m sondercall.manage verify
    )
    "${as_update[@]}" sh -c 'printf "%s\n" "$2" > "$1"' sh "$release/COMMIT" "$commit"
fi
[[ $(cat "$release/COMMIT") == "$commit" && -x $release/.venv/bin/python ]] ||
    fail 'Die Dateien des vorgesehenen Releases sind unvollständig.'

if [[ ! -f $next_bootstrap/COMMIT ]]; then
    install -d -o root -g root -m 0755 "$bootstrap_root" "$next_bootstrap"
    git archive "$commit" sondercall | tar -xf - -C "$next_bootstrap"
    chown -R root:root "$next_bootstrap"
    chmod -R a+rX "$next_bootstrap"
    (
        umask 0022
        python3 -m venv "$next_bootstrap/.venv"
        # The update worker runs release commands in their own environment.
        "$next_bootstrap/.venv/bin/python" -m pip install \
            --no-input --no-cache-dir --only-binary=:all: -c "$src/requirements.txt" phonenumbers tzdata
        cd "$next_bootstrap"
        runuser -u sondercall-update -- .venv/bin/python -c 'import sondercall.updater'
    )
    printf '%s\n' "$commit" > "$next_bootstrap/COMMIT"
fi

echo "[3/5] Dienste und Sicherungen vorbereiten"
managed_files=(
    /usr/local/lib/sondercall/backup
    /var/lib/asterisk/agi-bin/sondercall-agi
    /usr/local/lib/sondercall/web
    /usr/local/lib/sondercall/mail
    /usr/local/lib/sondercall/sip_status.py
    /usr/local/lib/sondercall/sip_configuration.py
    /etc/sudoers.d/sondercall-update
)
for unit_file in deploy/*.service deploy/*.timer; do
    managed_files+=("/etc/systemd/system/${unit_file##*/}")
done

install_system_files() {
    install -o root -g root -m 0700 deploy/sondercall-backup /usr/local/lib/sondercall/backup
    install -o root -g asterisk -m 0750 deploy/sondercall-agi /var/lib/asterisk/agi-bin/sondercall-agi
    install -o root -m 0755 deploy/sondercall-web /usr/local/lib/sondercall/web
    install -o root -m 0755 deploy/sondercall-mail /usr/local/lib/sondercall/mail
    install -o root -g root -m 0644 sondercall/sip_status.py /usr/local/lib/sondercall/sip_status.py
    install -o root -g root -m 0644 sondercall/sip_configuration.py /usr/local/lib/sondercall/sip_configuration.py
    for unit_file in deploy/*.service deploy/*.timer; do
        install -m 0644 "$unit_file" /etc/systemd/system/
    done
    printf '%s\n' 'sondercall-update ALL=(root) NOPASSWD: /usr/bin/systemctl restart sondercall-web.service' > /etc/sudoers.d/sondercall-update
    chmod 0440 /etc/sudoers.d/sondercall-update
    visudo -cf /etc/sudoers.d/sondercall-update
    systemctl daemon-reload
}

replace_link() {
    local target=$1 link=$2 stage
    if [[ $link == "$current" ]]; then
        "${as_update[@]}" "${state_tool[@]}" link "$link" "$target"
        return
    fi
    stage=$(mktemp -d "${link%/*}/.sondercall-link.XXXXXX")
    if ln -s -- "$target" "$stage/link" && mv -Tf -- "$stage/link" "$link"; then
        rmdir -- "$stage"
    else
        rm -f -- "$stage/link"
        rmdir -- "$stage"
        return 1
    fi
}

check_database_access() {
    "${state_tool[@]}" access "$database"
}

migrate_database() {
    (
        cd "$release"
        runuser -u sondercall-update -- sh -c 'umask 0007; exec .venv/bin/python -m sondercall.manage migrate'
    )
    echo "[4/5] Datenbank und Dienste prüfen"
    check_database_access
}

check_web() {
    local expected=$1 endpoint=$2 response attempt
    for ((attempt=0; attempt<20; attempt++)); do
        if response=$(curl --silent --fail --max-time 2 --noproxy '*' "$endpoint") &&
            [[ $response == *"\"commit\":\"$expected\""* ]]; then
            return 0
        fi
        sleep 1
    done
    return 1
}

# The stored bootstrap has its own fixed path so venv entry points survive a
# switch of the public bootstrap symlink. Keep a legacy directory for rollback.
backup=
previous_bootstrap=
legacy_bootstrap=
activate_bootstrap() {
    if [[ -L $bootstrap ]]; then
        previous_bootstrap=$(readlink "$bootstrap")
        if [[ -n $backup ]]; then
            printf '%s\n' "$previous_bootstrap" > "$backup/bootstrap-link"
        fi
    elif [[ -d $bootstrap ]]; then
        legacy_bootstrap=$bootstrap_root/legacy.$(basename "${backup:-$commit.$$}")
        if [[ -n $backup ]]; then
            printf '%s\n' "$legacy_bootstrap" > "$backup/bootstrap-directory"
        fi
        mv -T -- "$bootstrap" "$legacy_bootstrap"
    fi
    replace_link "$next_bootstrap" "$bootstrap"
}

restore_bootstrap() {
    if [[ -n $legacy_bootstrap ]]; then
        if [[ -d $legacy_bootstrap ]]; then
            rm -f -- "$bootstrap" && mv -T -- "$legacy_bootstrap" "$bootstrap"
        fi
    elif [[ -n $previous_bootstrap ]]; then
        replace_link "$previous_bootstrap" "$bootstrap"
    else
        rm -f -- "$bootstrap"
    fi
}

save_system_files() {
    local file
    for file in "${managed_files[@]}"; do
        if [[ -e $file || -L $file ]]; then
            mkdir -p -- "$backup/system${file%/*}"
            cp -aT -- "$file" "$backup/system$file"
        fi
    done
}

restore_system_files() {
    local file
    for file in "${managed_files[@]}"; do
        if [[ -e $backup/system$file || -L $backup/system$file ]]; then
            cp -aT --remove-destination -- "$backup/system$file" "$file" || return 1
        else
            rm -f -- "$file" || return 1
        fi
    done
    systemctl daemon-reload
}

if [[ -n $previous && ( $previous != "releases/$commit" ||
                       ! -L $bootstrap || $(readlink "$bootstrap") != "$next_bootstrap" ) ]]; then
    open_lock gate 'Das System wird gerade gewartet. Bitte später erneut starten.'
    open_lock calls 'Es laufen noch Gespräche. Bitte nach deren Ende erneut starten.'
    open_lock admin 'Es laufen noch Änderungen oder Mail-Aufträge. Bitte danach erneut starten.'

    test -f "$database" || fail 'Die Datenbank des bestehenden Releases fehlt.'
    backup=$(mktemp -d /var/backups/sondercall-manual/upgrade.XXXXXX)
    save_system_files
    printf '%s\n' "$previous" > "$backup/release"
    (
        umask 0077
        "${as_update[@]}" "${state_tool[@]}" backup "$database" > "$backup/state.sqlite3"
    )
    sync -f "$backup"

    changed_bootstrap=false
    enabled_units=false
    rollback() {
        local result=$? reverted=true timer
        trap - EXIT
        if (( result != 0 )); then
            printf 'Upgrade fehlgeschlagen. Stelle den vorherigen Stand aus %s wieder her.\n' "$backup" >&2
            set +e
            if [[ $enabled_units == true ]]; then
                for timer in "${sip_timers[@]}"; do
                    if [[ ! -e $backup/system/etc/systemd/system/$timer ]]; then
                        systemctl disable --now "$timer" || reverted=false
                    fi
                done
            fi
            systemctl stop sondercall-web.service sondercall-update.service || reverted=false
            restore_system_files || reverted=false
            if [[ $changed_bootstrap == true ]]; then
                restore_bootstrap || reverted=false
            fi
            replace_link "$previous" "$current" || reverted=false
            "${as_update[@]}" "${state_tool[@]}" restore "$database" < "$backup/state.sqlite3" || reverted=false
            if [[ $reverted == true ]] &&
                systemctl start sondercall-web.service sondercall-update.service &&
                check_web "${previous#releases/}" http://127.0.0.1:8765/health &&
                check_web "${previous#releases/}" http://127.0.0.1/health &&
                sync -f "$root" "$bootstrap_root" "$state"; then
                rm -f -- "$maintenance"
                printf '%s\n' 'Vorheriger Stand wieder aktiv.' >&2
            else
                printf 'Rückkehr nicht verifiziert. Wartung bleibt aktiv. Sicherung: %s\n' "$backup" >&2
            fi
            finish_operation update_error
        fi
        exit "$result"
    }

    # Keep a durable gate if power is lost or SIGKILL interrupts activation.
    (set -o noclobber; printf 'Manuelles Upgrade von %s; Sicherung: %s\n' "$previous" "$backup" > "$maintenance") ||
        fail 'Wartung wurde inzwischen von einem anderen Vorgang begonnen.'
    sync -f "$state"
    trap rollback EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
    systemctl stop sondercall-update.service
    install_system_files
    migrate_database
    changed_bootstrap=true
    activate_bootstrap
    replace_link "releases/$commit" "$current"
    systemctl restart sondercall-web.service
    "$src/deploy/install-http-proxy.sh"
    check_web "$commit" http://127.0.0.1:8765/health &&
        check_web "$commit" http://127.0.0.1/health ||
        fail 'Die Webverwaltung meldet das neue Release nicht.'
    "${as_update[@]}" "${state_tool[@]}" record-install "$database" "$commit"
    enabled_units=true
    systemctl enable --now "${units[@]}"
    sync -f "$root" "$bootstrap_root" "$state"
    rm -f -- "$maintenance"
    printf 'Aktualisiert: %s\nSicherung vor dem Upgrade: %s\n' "$commit" "$backup"
else
    install_system_files
    if [[ -z $previous ]]; then
        migrate_database
        activate_bootstrap
        replace_link "releases/$commit" "$current"
    fi
    echo "[4/5] Datenbank und Dienste prüfen"
    check_database_access
    systemctl enable --now "${units[@]}"
    "$src/deploy/install-http-proxy.sh"
    check_web "$commit" http://127.0.0.1:8765/health &&
        check_web "$commit" http://127.0.0.1/health ||
        fail 'Die Webverwaltung meldet den installierten Stand nicht.'
    printf 'Installiert: %s\nSIP in der Webverwaltung unter Einstellungen einrichten.\n' "$commit"
fi

finish_operation update_success
trap - EXIT INT TERM

echo "[5/5] Telefonstimme einrichten"
if ! "$src/deploy/install-voice.sh"; then
    printf '%s\n' 'Der Telefonkalender ist installiert. Die Piper-Stimme konnte nicht eingerichtet werden. Das Telefonmenü verwendet bei Bedarf eSpeak.' >&2
fi
