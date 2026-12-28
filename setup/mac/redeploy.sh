#!/bin/sh
# Standalone root entry point. Run the remaining steps from the approved commit.
set -eu
umask 022
PATH=/usr/bin:/bin:/usr/sbin:/sbin
export PATH
usage() {
    echo "usage: redeploy.sh --python <absolute-path> [--trusted <dir>] [--bootstrap <dir>] <commit> <approved-sha256> <source> <stage>" >&2
    exit 1
}
fail() { printf '\n!! stopped at: %s\n' "$*" >&2; exit 1; }

unset PY seen_trusted seen_bootstrap
TRUSTED=/usr/local/src/portico
BOOTSTRAP=/var/root/portico-bootstrap
while [ "$#" -gt 4 ]; do
    [ -n "$2" ] || usage
    case "$1" in
        --python) [ -z "${PY+x}" ] || usage; PY=$2 ;;
        --trusted) [ -z "${seen_trusted+x}" ] || usage; TRUSTED=$2; seen_trusted=1 ;;
        --bootstrap) [ -z "${seen_bootstrap+x}" ] || usage; BOOTSTRAP=$2; seen_bootstrap=1 ;;
        *) usage ;;
    esac
    shift 2
done
[ "$#" -eq 4 ] && [ -n "${PY:-}" ] || usage
COMMIT=$1
APPROVED=$2
SOURCE=$3
STAGE=$4
case "$COMMIT$APPROVED" in *[!0-9a-f]*) usage ;; esac
[ "${#COMMIT}" -ge 7 ] && [ "${#COMMIT}" -le 40 ] && [ "${#APPROVED}" -eq 64 ] || usage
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
for directory in "$BOOTSTRAP" "$SOURCE" "$STAGE"; do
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

printf '\n== 1/6 resolve commit %s\n' "$COMMIT"
git_source() { /usr/bin/git -c safe.directory="$SOURCE" --no-replace-objects -C "$SOURCE" "$@"; }
FULL=$(git_source rev-parse --verify --quiet "$COMMIT^{commit}") || fail "1/6 resolve commit: $COMMIT in $SOURCE"
case "$FULL" in *[!0-9a-f]*) fail "1/6 invalid commit: $COMMIT in $SOURCE" ;; esac
[ "${#FULL}" -eq 40 ] || fail "1/6 invalid commit: $COMMIT in $SOURCE"
printf '%s\n' "$FULL"

printf '\n== 2/6 extract trusted copy\n'
WORK=$(mktemp -d "$TRUSTED.work.XXXXXX") || fail "2/6 create workspace: $TRUSTED.work.XXXXXX"
printf 'workspace %s\n' "$WORK"
mkdir "$WORK/new" || fail "2/6 create $WORK/new"
git_source archive --format=tar --output="$WORK/source.tar" "$FULL" || fail "2/6 git archive: $SOURCE to $WORK/source.tar"
tar --no-same-owner --no-same-permissions -xf "$WORK/source.tar" -C "$WORK/new" || fail "2/6 extract archive: $WORK/source.tar to $WORK/new"
links=$(find "$WORK/new" -type l -print) || fail "2/6 inspect archive: $WORK/new"
[ -z "$links" ] || fail "2/6 link in trusted copy: $WORK/new"
rm -f "$WORK/source.tar" "$WORK/new/COMMIT" "$WORK/new/ROOT" || fail "2/6 remove archive or metadata in $WORK"
printf '%s\n' "$FULL" > "$WORK/new/COMMIT" || fail "2/6 write COMMIT in $WORK/new"
chown -hR root:wheel "$WORK/new" || fail "2/6 chown in $WORK/new"
chmod -R go-w "$WORK/new" || fail "2/6 chmod in $WORK/new"
cd "$WORK/new" || fail "2/6 enter $WORK/new"
exec "$PY" -E -s -B -m setup.redeploy mac "$PY" "$TRUSTED" "$BOOTSTRAP" "$APPROVED" "$SOURCE" "$STAGE"
