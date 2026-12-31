#!/bin/bash
set -euo pipefail

[[ $EUID -eq 0 ]] || { echo 'Nginx-Einrichtung als root ausführen.' >&2; exit 1; }
source_dir=$(cd "$(dirname "$0")" && pwd)
site=/etc/nginx/sites-available/sondercall-http
enabled=/etc/nginx/sites-enabled/sondercall-http
welcome=/etc/nginx/sites-enabled/default
welcome_site=/etc/nginx/sites-available/default

new_site=false
new_link=false
welcome_target=
rollback() {
    if [[ $new_link == true ]]; then
        rm -f -- "$enabled"
    fi
    if [[ $new_site == true ]]; then
        rm -f -- "$site"
    fi
    if [[ -n $welcome_target ]]; then
        ln -s -- "$welcome_target" "$welcome"
    fi
}
trap rollback EXIT

if [[ -e $site || -L $site ]]; then
    if [[ ! -f $site ]]; then
        printf 'Vorhandene Nginx-Konfiguration ist keine lesbare Datei: %s\n' "$site" >&2
        exit 1
    fi
    printf 'Vorhandene Nginx-Konfiguration bleibt erhalten: %s\n' "$site"
else
    install -d -m 0700 /etc/nginx/ssl
    cert=/etc/nginx/ssl/sondercall-fullchain.pem
    key=/etc/nginx/ssl/sondercall.key
    if [[ ! -e $cert && ! -e $key ]]; then
        san=DNS:localhost,IP:127.0.0.1
        for ip in $(hostname -I); do
            [[ $ip == *:* ]] || san+=",IP:$ip"
        done
        openssl req -x509 -newkey rsa:3072 -nodes -days 365 -subj /CN=Telefonkalender \
            -addext "subjectAltName=$san" -keyout "$key" -out "$cert"
        chmod 0600 "$key"
    fi
    openssl x509 -in "$cert" -noout -fingerprint -sha256
    install -o root -g root -m 0644 "$source_dir/nginx-http.conf" "$site"
    new_site=true
fi

if [[ -e $enabled || -L $enabled ]]; then
    if [[ ! -L $enabled || $(readlink -f -- "$enabled") != "$(readlink -f -- "$site")" ]]; then
        printf 'Vorhandener Nginx-Pfad wird nicht überschrieben: %s\n' "$enabled" >&2
        exit 1
    fi
else
    ln -s -- "$site" "$enabled"
    new_link=true
fi

# Nur den unveränderten Debian-Willkommenslink deaktivieren. Angepasste
# Sites bleiben erhalten, auch wenn sie dadurch mit Port 80 konkurrieren.
if [[ -L $welcome && $(readlink -f -- "$welcome") == "$welcome_site" && -f $welcome_site ]]; then
    packaged_checksum=$(dpkg-query -W -f='${Conffiles}\n' nginx-common |
        awk -v path="$welcome_site" '$1 == path { print $2 }')
    if [[ -n $packaged_checksum ]]; then
        read -r actual_checksum _ < <(md5sum -- "$welcome_site")
        if [[ $actual_checksum == "$packaged_checksum" ]]; then
            welcome_target=$(readlink -- "$welcome")
            rm -- "$welcome"
        fi
    fi
fi

if ! /usr/sbin/nginx -t; then
    echo 'Nginx-Konfiguration bitte auf vorhandene Standard-Sites und Port 80 prüfen.' >&2
    exit 1
fi
systemctl enable --now nginx.service
systemctl reload nginx.service
trap - EXIT
