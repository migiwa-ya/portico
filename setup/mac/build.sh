#!/bin/sh
set -eu
umask 077
src=$(CDPATH= cd -- "$(dirname "$0")" && pwd -P)
repo=$(CDPATH= cd -- "$src/../.." && pwd -P)
# Pass the optional section archive and digest through to the registered reviewer.
case "$#" in
    4) ;;
    6) case "$5" in /*) ;; *) exit 2 ;; esac ;;
    *)
        echo 'Usage: build.sh SETTINGS NEW_STAGE SOURCE_ARCHIVE SOURCE_SHA256 [SECTION_ARCHIVE SECTION_SHA256]' >&2
        exit 2 ;;
esac
work=$(/usr/bin/mktemp -d "${TMPDIR:-/tmp}/portico-build.XXXXXXXX")
trap '/bin/rm -rf -- "$work"' EXIT
/bin/cp "$1" "$work/settings.json"
archive=$3
case "$archive" in /*|-) ;; *) archive=$PWD/$archive ;; esac
cd "$repo"
"${PYTHON_BIN:?Set PYTHON_BIN to the approved Python launcher}" -B -m adapters.mac "$work/settings.json" "$work" "$archive" "$4"
/usr/bin/codesign --force --sign - --identifier local.portico.worker-bridge --options runtime \
    --timestamp=none "$work/worker-bridge"
/usr/bin/codesign --verify --strict "$work/worker-bridge"
settings=$work/settings.json
stage=$2
shift 4
"$PYTHON_BIN" -B -m setup.mac.verify_review build "$settings" "$work/worker-bridge" "$stage" "$@"
