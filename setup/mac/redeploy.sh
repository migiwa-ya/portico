#!/bin/sh
# Standalone root entry point. Run the remaining steps from the approved commit.
set -eu
umask 022
PATH=/usr/bin:/bin:/usr/sbin:/sbin
export PATH
usage() {
    echo "usage: redeploy.sh --python <absolute-path> [--trusted <dir>] [--bootstrap <dir>] <commit> <source-sha256> <approved-sha256> <archive> <stage>" >&2
    exit 1
}
fail() { printf '\n!! stopped at: %s\n' "$*" >&2; exit 1; }

unset PY seen_trusted seen_bootstrap
TRUSTED=/usr/local/src/portico
BOOTSTRAP=/var/root/portico-bootstrap
while [ "$#" -gt 5 ]; do
    [ -n "$2" ] || usage
    case "$1" in
        --python) [ -z "${PY+x}" ] || usage; PY=$2 ;;
        --trusted) [ -z "${seen_trusted+x}" ] || usage; TRUSTED=$2; seen_trusted=1 ;;
        --bootstrap) [ -z "${seen_bootstrap+x}" ] || usage; BOOTSTRAP=$2; seen_bootstrap=1 ;;
        *) usage ;;
    esac
    shift 2
done
[ "$#" -eq 5 ] && [ -n "${PY:-}" ] || usage
COMMIT=$1
SOURCE_SHA256=$2
APPROVED=$3
ARCHIVE=$4
STAGE=$5
case "$COMMIT$SOURCE_SHA256$APPROVED" in *[!0123456789abcdef]*) usage ;; esac
[ "${#COMMIT}" -eq 40 ] && [ "${#SOURCE_SHA256}" -eq 64 ] && [ "${#APPROVED}" -eq 64 ] || usage
case "$ARCHIVE" in /*) ;; *) usage ;; esac
case "$STAGE" in /*) ;; *) usage ;; esac
[ ! -L "${STAGE%/}" ] || fail "symbolic link at stage root"
for path in "$PY" "$TRUSTED" "$BOOTSTRAP"; do
    case "$path/" in *//*|*/./*|*/../*|*[[:cntrl:]]*) usage ;; /*/*) ;; *) usage ;; esac
done
[ "$(/usr/bin/id -u)" = 0 ] || fail "run as root"
cd /

# Check the whole path before executing the interpreter or writing as root.
protect() {
    entry=$1
    while :; do
        [ ! -L "$entry" ] || fail "symbolic link in protected path: $entry"
        metadata=$(/usr/bin/stat -f '%u %Lp' "$entry") || fail "cannot stat protected path: $entry"
        listing=$(/bin/ls -lde "$entry") || fail "cannot inspect ACL: $entry"
        case "$listing" in *'
'*) fail "ACL in protected path: $entry" ;; esac
        [ "${metadata% *}" = 0 ] && [ "$((0${metadata#* } & 07022))" = 0 ] || fail "unprotected path: $entry"
        [ "$entry" != / ] || break
        entry=${entry%/*}
        entry=${entry:-/}
    done
}
protect "$PY"
[ -f "$PY" ] && [ -x "$PY" ] || fail "invalid Python: $PY"
# /var is a system alias. Use its physical spelling even for the default.
[ "$BOOTSTRAP" != /var/root/portico-bootstrap ] || BOOTSTRAP=/private/var/root/portico-bootstrap
protect "$BOOTSTRAP"
for directory in "$BOOTSTRAP" "$STAGE"; do
    case "$directory" in /*) ;; *) fail "expected absolute directory: $directory" ;; esac
    [ -d "$directory" ] || fail "invalid input directory: $directory"
    physical=$(cd -P "$directory" && printf '%s/' "${PWD%/}") || fail "cannot resolve $directory"
    case "$physical" in "$TRUSTED/"*) fail "trusted copy $TRUSTED contains $directory" ;; esac
    case "$TRUSTED/" in "$physical"*) fail "trusted copy $TRUSTED inside an input: $directory" ;; esac
done
if [ -e "$TRUSTED" ] || [ -L "$TRUSTED" ]; then
    protect "$TRUSTED"
    [ -d "$TRUSTED" ] || fail "invalid trusted directory: $TRUSTED"
else
    parent=${TRUSTED%/*}
    protect "${parent:-/}"
fi

printf '\n== 1/6 verify source archive for %s\n' "$COMMIT"
WORK=$(mktemp -d "$TRUSTED.work.XXXXXX") || fail "1/6 create workspace: $TRUSTED.work.XXXXXX"
trap 'rm -rf "$WORK"' EXIT
trap 'exit 1' HUP INT TERM
chmod 0700 "$WORK" || fail "1/6 protect workspace: $WORK"
printf 'workspace %s\n' "$WORK"
"$PY" -I -S -B - "$ARCHIVE" "$WORK/source.tar" <<'PYTHON' || fail "1/6 copy regular archive (maximum 128 MiB)"
import os
import stat
import sys

path, copy = sys.argv[1:]
try:
    before = os.lstat(path)
    if not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= 128 * 1024 * 1024:
        sys.exit(1)
    # A replacement FIFO must not block open. Bound reads even if the file grows.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY)
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or not os.path.samestat(before, info):
            sys.exit(1)
        remaining = before.st_size
        with open(copy, "xb") as output:
            while remaining:
                chunk = source.read(min(remaining, 1024 * 1024))
                if not chunk:
                    sys.exit(1)
                output.write(chunk)
                remaining -= len(chunk)
            if source.read(1):
                sys.exit(1)
except OSError:
    sys.exit(1)
PYTHON
DIGEST=$(/usr/bin/shasum -a 256 < "$WORK/source.tar") || fail "1/6 hash source archive"
[ "${DIGEST%% *}" = "$SOURCE_SHA256" ] || fail "1/6 source SHA-256 mismatch"

printf '\n== 2/6 inspect and extract trusted copy\n'
mkdir "$WORK/new" || fail "2/6 create $WORK/new"
"$PY" -I -S -B - "$WORK/source.tar" "$WORK/new" "$COMMIT" <<'PYTHON' || fail "2/6 invalid source archive or commit"
import sys
import tarfile

path, target, commit = sys.argv[1:]
try:
    with tarfile.open(path, "r:") as archive:
        for member in archive:
            if archive.pax_headers.get("comment") != commit:
                sys.exit(1)
            if (member.type not in (tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE)
                    or member.sparse is not None or member.size < 0 or member.mode & 0o7000
                    or not member.name or member.name.startswith("/") or ".." in member.name.split("/")):
                sys.exit(1)
        # Extract the same parsed entries, without applying archived ownership.
        archive.extractall(target, members=archive.getmembers(), filter="data")
except Exception:
    sys.exit(1)
PYTHON
[ -f "$WORK/new/setup/__init__.py" ] && [ -f "$WORK/new/setup/redeploy.py" ] || fail "2/6 missing setup.redeploy"
rm -f "$WORK/source.tar" "$WORK/new/COMMIT" "$WORK/new/ROOT" || fail "2/6 remove archive or metadata in $WORK"
printf '%s\n' "$COMMIT" > "$WORK/new/COMMIT" || fail "2/6 write COMMIT in $WORK/new"
chown -hR root:wheel "$WORK/new" || fail "2/6 chown in $WORK/new"
chmod -R go-w "$WORK/new" || fail "2/6 chmod in $WORK/new"
cd "$WORK/new" || fail "2/6 enter $WORK/new"
exec "$PY" -E -s -B -m setup.redeploy mac "$PY" "$TRUSTED" "$BOOTSTRAP" "$APPROVED" "$ARCHIVE" "$STAGE"
