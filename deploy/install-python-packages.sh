#!/bin/bash
set -euo pipefail

python=$1
requirements=$2

# The lock lists transitive dependencies too. Install each wheel in a fresh
# pip process and check the full environment once all pins are present.
while IFS= read -r package || [[ -n $package ]]; do
    [[ -z $package || $package == \#* ]] && continue
    if [[ ! $package =~ ^[A-Za-z0-9._-]+==[A-Za-z0-9.+!_-]+$ ]]; then
        printf 'Ungültiger Eintrag in der Paketliste: %s\n' "$package" >&2
        exit 1
    fi
    if "$python" -m pip install --disable-pip-version-check --no-input --no-cache-dir \
        --no-deps --no-compile --progress-bar off --only-binary=:all: "$package" </dev/null; then
        continue
    else
        result=$?
        printf 'Paketinstallation unterbrochen bei %s (Exitcode %s).\n' "$package" "$result" >&2
        if [[ $result == 137 && -r /sys/fs/cgroup/memory.events ]]; then
            cat /sys/fs/cgroup/memory.events >&2
        fi
        exit "$result"
    fi
done < "$requirements"

"$python" -m pip check --disable-pip-version-check
