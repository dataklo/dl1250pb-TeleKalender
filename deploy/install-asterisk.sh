#!/bin/bash
set -euo pipefail
version=22.12.0
commit=d3fb2aa68d38b5c931faec521ee7e54b3664130b
module_parent=/usr/lib/asterisk
make_modules_accessible() {
    if [[ ! -d $module_parent || -L $module_parent ]]; then
        echo 'Asterisk-Modulpfad konnte nicht geprüft werden.' >&2
        exit 1
    fi
    # The service must be able to traverse the root-owned library directory.
    chmod a+rx "$module_parent"
}
if /usr/sbin/asterisk -V 2>/dev/null | grep -Fxq "Asterisk $version"; then
    make_modules_accessible
    exit 0
fi
if command -v asterisk >/dev/null || [[ -e /usr/sbin/asterisk ]]; then
    echo 'Vorhandene Asterisk-Installation zuerst separat prüfen.' >&2
    exit 1
fi
apt-get install -y build-essential ca-certificates curl bzip2 patch pkg-config \
    libedit-dev libjansson-dev libxml2-dev libsqlite3-dev libssl-dev libncurses-dev uuid-dev
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
cd "$work"
curl -fLSs --retry 2 "https://codeload.github.com/asterisk/asterisk/tar.gz/$commit" -o source.tar.gz
printf '%s\n' 'e70e4b2a04de95f96a2f5f0e959302972dd31f9a71cf22ac509f14afe85871db  source.tar.gz' | sha256sum --check
mkdir dependencies
curl -fLSs --retry 2 https://raw.githubusercontent.com/asterisk/third-party/master/pjproject/2.17/pjproject-2.17.tar.bz2 -o dependencies/pjproject-2.17.tar.bz2
printf '%s\n' '04b2eb1f0f01aa0ad1945b167171843448a51aa6b7c3e806496d434f13a112b7  dependencies/pjproject-2.17.tar.bz2' | sha256sum --check
export EXTERNALS_CACHE_DIR="$work/dependencies"
tar -xzf source.tar.gz
cd "asterisk-$commit"
printf '%s\n' "$version" > .version
./configure --prefix=/usr --libdir=/usr/lib --sysconfdir=/etc --localstatedir=/var --with-pjproject-bundled
make menuselect.makeopts
menuselect/menuselect --disable BUILD_NATIVE --disable chan_iax2 --disable-category MENUSELECT_CORE_SOUNDS \
    --disable-category MENUSELECT_MOH --disable-category MENUSELECT_EXTRA_SOUNDS menuselect.makeopts
# PJPROJECT can start compiling before the output directory exists in parallel builds.
# Keep compiler diagnostics on stderr even though upstream make suppresses them by default.
# Limit GCC memory on small containers without disabling compiler hardening.
build_flags=(-j1 REALLY_QUIET= DEBUG=-g0 OPTIMIZE=-O1)
make "${build_flags[@]}"
(umask 0022; make "${build_flags[@]}" install)
make_modules_accessible
/usr/sbin/asterisk -V
