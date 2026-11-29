#!/bin/bash
set -euo pipefail
umask 0022
[[ $EUID -eq 0 ]] || { echo 'Die Stimme als root installieren.' >&2; exit 1; }
exec {voice_lock}>>/run/sondercall-voice.lock
flock -n "$voice_lock" || { echo 'Die Stimme wird bereits installiert.' >&2; exit 1; }

voice_dir=/usr/local/share/sondercall/voice
voice_name=de_DE-thorsten-medium.onnx
model_sha=2d98b40baac55e4206f64114110a3474807e26440b80d465cd202af1e95be5e0
config_sha=974adee790533adb273a1ac88f49027d2a1b8f0f2cf4905954a4791e79264e85
archive_sha=50487d9c95fdf2191f31d2588569381063ba1591dcd4c7d4bdd30f12b2191714
archive_path=vits-piper-de_DE-thorsten-medium
release_url="https://github.com/k2-fsa/sherpa-onnx/releases/download/tts-models/$archive_path.tar.bz2"
deploy=$(cd "$(dirname "$0")" && pwd)
requirements=$deploy/../requirements-voice.txt
runtime=$voice_dir/runtime

check() {
    [[ -f $2 ]] && printf '%s  %s\n' "$1" "$2" | sha256sum --check --status
}

if ! (check "$model_sha" "$voice_dir/$voice_name" && check "$config_sha" "$voice_dir/$voice_name.json"); then
    work=$(mktemp -d)
    trap 'rm -rf -- "$work"' EXIT
    archive=$work/voice.tar.bz2
    curl --fail --silent --show-error --location --proto '=https' --proto-redir '=https' \
        --connect-timeout 10 --max-time 180 --retry 2 --output "$archive" "$release_url"
    check "$archive_sha" "$archive" || { echo 'Prüfsumme des Piper-Stimmarchivs stimmt nicht.' >&2; exit 1; }
    for file in "$voice_name" "$voice_name.json" MODEL_CARD; do
        tar -xjOf "$archive" -- "$archive_path/$file" > "$work/$file"
    done
    check "$model_sha" "$work/$voice_name"
    check "$config_sha" "$work/$voice_name.json"
    install -d -o root -g root -m 0755 "$voice_dir"
    install -o root -g root -m 0644 "$work/$voice_name" "$work/$voice_name.json" "$work/MODEL_CARD" "$voice_dir/"
fi

read -r pins _ < <(sha256sum "$requirements")
if [[ ! -x $runtime/bin/python || ! -f $runtime/READY || $(cat "$runtime/READY") != "$pins" ]]; then
    rm -f -- "$runtime/READY"
    if [[ ! -x $runtime/bin/python || ! -f $runtime/PINS || $(cat "$runtime/PINS") != "$pins" ]]; then
        python3 -m venv --clear "$runtime"
        printf '%s\n' "$pins" > "$runtime/PINS"
    fi
    bash "$deploy/install-python-packages.sh" "$runtime/bin/python" "$requirements"
    "$runtime/bin/python" -I -c 'import onnxruntime, piper'
    printf '%s\n' "$pins" > "$runtime/READY.new"
    mv -f -- "$runtime/READY.new" "$runtime/READY"
fi
printf '%s\n' 'Deutsche Piper-Stimme Thorsten installiert.'
