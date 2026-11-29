#!/bin/bash
set -euo pipefail
umask 0022

voice_dir=/usr/local/share/sondercall/voice
voice_name=de_DE-thorsten-medium.onnx
model_sha=2d98b40baac55e4206f64114110a3474807e26440b80d465cd202af1e95be5e0
config_sha=974adee790533adb273a1ac88f49027d2a1b8f0f2cf4905954a4791e79264e85
archive_sha=50487d9c95fdf2191f31d2588569381063ba1591dcd4c7d4bdd30f12b2191714
archive_path=vits-piper-de_DE-thorsten-medium
release_url="https://github.com/k2-fsa/sherpa-onnx/releases/download/tts-models/$archive_path.tar.bz2"

check() {
    [[ -f $2 ]] && printf '%s  %s\n' "$1" "$2" | sha256sum --check --status
}

if check "$model_sha" "$voice_dir/$voice_name" 2>/dev/null &&
    check "$config_sha" "$voice_dir/$voice_name.json" 2>/dev/null; then
    printf '%s\n' 'Deutsche Piper-Stimme ist bereits installiert.'
    exit 0
fi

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
printf '%s\n' 'Deutsche Piper-Stimme Thorsten installiert.'
