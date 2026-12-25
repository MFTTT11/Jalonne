#!/bin/sh
# Use a trusted prefix under the caller's control.
set -eu

fail() {
    printf '%s\n' "$1" >&2
    exit 1
}

case "$PREFIX" in /*) ;; *) fail "Use an absolute PREFIX" ;; esac
case "$DESTDIR" in ""|/*) ;; *) fail "Use an absolute DESTDIR" ;; esac
dir="$DESTDIR$PREFIX/bin"
target="$dir/j"

# Advice only, after a successful install. Never edit a shell startup file.
# POSIX.1-2024 defines -ef, and dash and bash both support it.
# shellcheck disable=SC3013
advise() {
    found=$(command -v j) || found=
    if [ -n "$found" ] && [ "$found" -ef "$target" ]; then return 0; fi
    listed=
    set -f
    IFS=:
    for entry in ${PATH-}; do
        if [ "$entry" -ef "$dir" ]; then listed=yes; fi
    done
    if [ -z "$listed" ]; then printf 'Note: %s is not on your PATH.\n' "$dir"; fi
    if [ -n "$found" ]; then
        printf 'Note: j currently runs %s, not the file just installed.\n' "$found"
    fi
    printf '%s %s\n' 'Shell aliases and functions are not checked.' \
        'See "Put j on your PATH" in docs/distribution.md.'
}

check_version() {
    expected=${VERSION:-}
    if [ -z "$expected" ]; then
        [ -r VERSION ] || return 0
        IFS= read -r expected < VERSION || [ -n "$expected" ] || return 0
    fi
    if built=$(./j --version 2>/dev/null); then
        if [ "$built" != "Jalonne $expected" ]; then
            fail "Refusing to install ./j ($built): it does not match VERSION ($expected). Run make clean && make, then run make install again."
        fi
    elif [ -z "$DESTDIR" ]; then
        fail "Refusing to install ./j: could not verify it matches VERSION ($expected). Run make clean && make, then run make install again."
    fi
}

case "$1" in
    install)
        check_version
        mkdir -p "$dir"
        if [ -e "$target" ] || [ -L "$target" ]; then
            fail "Refusing to overwrite $target. Check the existing command first. To upgrade, see docs/distribution.md."
        fi
        temporary=$(mktemp "$dir/.jarvis.XXXXXXXX")
        trap 'unlink "$temporary"' EXIT
        trap 'exit 1' HUP INT TERM
        cp ./j "$temporary"
        chmod 755 "$temporary"
        ln "$temporary" "$target"
        printf 'Installed %s\n' "$target"
        if [ -z "$DESTDIR" ]; then advise; fi
        ;;
    uninstall)
        if [ -L "$target" ] || [ ! -f "$target" ] || ! cmp -s ./j "$target"; then
            fail "Refusing removal. Use the same build and check $target. To upgrade, see docs/distribution.md."
        fi
        unlink "$target"
        printf 'Removed %s\n' "$target"
        ;;
    *) fail "Use make install or make uninstall" ;;
esac
