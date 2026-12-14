#!/data/data/com.termux/files/usr/bin/sh
# Platrixa — install ONE named Termux worker instance (S2 + M7).
#
# Run INSIDE Termux from a clone of the repository:
#
#   sh device/termux/install-termux-service.sh --instance alice          # prepare
#   sh device/termux/install-termux-service.sh --instance alice --start  # prepare + start
#   sh device/termux/install-termux-service.sh --instance alice --update # replace changed assets
#
# Each instance gets its own service directory, env file, key file, log,
# status file and lock. Several instances run under ONE runsvdir.
#
# It writes:
#   $PREFIX/var/service/platrixa-worker[-INSTANCE]/{run,finish,platrixa_instance_identity.sh}
#   ~/.termux/boot/platrixa-worker-boot.sh        (shared, brings up all)
#   ~/.platrixa/worker[-INSTANCE].env             (from the example, only if absent)
#   ~/.platrixa/logs/, ~/.platrixa/status/, ~/.platrixa/slots/, ~/.platrixa/locks/
#
# Safety rules:
#   * an installed script or boot hook is NEVER replaced silently. A file that
#     already exists with different content stops the install (exit 4) unless
#     --update is given; --update keeps a timestamped copy first
#     (<file>.bak.<UTC timestamp>).
#   * a key file that holds the SAME credential as any other instance's key
#     file on this device is refused (exit 3). Only SHA-256 digests of the
#     normalized value are compared; the value is never printed.
#
# It never writes, prints, or asks for the API key. The key file
# (~/.platrixa/worker[-INSTANCE].key) must already exist with mode 600.

set -eu

INSTANCE="default"
START=0
DRY_RUN=0
UPDATE=0

while [ "$#" -gt 0 ]; do
    case "$1" in
        --instance)
            [ "$#" -ge 2 ] || { echo "--instance needs a name" >&2; exit 2; }
            INSTANCE="$2"; shift 2 ;;
        --instance=*) INSTANCE="${1#--instance=}"; shift ;;
        --start) START=1; shift ;;
        --dry-run) DRY_RUN=1; shift ;;
        --update) UPDATE=1; shift ;;
        -h|--help) sed -n '2,30p' "$0"; exit 0 ;;
        *) echo "unknown argument: $1" >&2; exit 2 ;;
    esac
done

case "$INSTANCE" in
    default|'' ) INSTANCE="default"; SUFFIX="" ;;
    *[!A-Za-z0-9_-]* ) echo "invalid instance name '$INSTANCE' (use A-Z a-z 0-9 _ -)" >&2; exit 2 ;;
    * ) SUFFIX="-$INSTANCE" ;;
esac

PREFIX="${PREFIX:-/data/data/com.termux/files/usr}"
case "$PREFIX" in
    *com.termux*) : ;;
    *)
        echo "this installer must run inside Termux (PREFIX=$PREFIX)" >&2
        exit 2
        ;;
esac

HOME_DIR="${HOME:?HOME must be set}"
SOURCE_DIR="$(cd "$(dirname "$0")" && pwd)"
SERVICE_SRC="$SOURCE_DIR/service/platrixa-worker"
BOOT_SRC="$SOURCE_DIR/boot/platrixa-worker-boot.sh"
ENV_EXAMPLE="$SOURCE_DIR/worker.env.example"
SERVICE_NAME="platrixa-worker$SUFFIX"
SERVICE_DIR="$PREFIX/var/service/$SERVICE_NAME"
BOOT_DIR="$HOME_DIR/.termux/boot"
BOOT_FILE="$BOOT_DIR/platrixa-worker-boot.sh"
PRIVATE_DIR="$HOME_DIR/.platrixa"

say() { echo "platrixa-install[$INSTANCE]: $*"; }

run() {
    if [ "$DRY_RUN" = "1" ]; then
        say "would run: $*"
    else
        "$@"
    fi
}

# --- prerequisites ---------------------------------------------------------
missing=0
for tool in curl python sv runsvdir; do
    if ! command -v "$tool" >/dev/null 2>&1; then
        say "missing '$tool'; install with: pkg install $tool"
        missing=1
    fi
done
if [ "$missing" = "1" ]; then
    say "install the missing tools and re-run"
    exit 2
fi
if ! command -v termux-wake-lock >/dev/null 2>&1; then
    say "note: termux-wake-lock not found (optional; pkg install termux-api)"
fi
if ! command -v pgrep >/dev/null 2>&1; then
    say "note: pgrep not found (the boot hook uses it; pkg install procps)"
fi

# --- safe asset installation ------------------------------------------------
# install_asset SOURCE DEST MODE LABEL
#   0 installed, or already identical
#   4 refused: a different file exists and --update was not given
install_asset() {
    _src="$1"
    _dst="$2"
    _mode="$3"
    _label="$4"
    if [ -f "$_dst" ] && cmp -s "$_src" "$_dst"; then
        say "unchanged $_label: $_dst"
        return 0
    fi
    if [ -e "$_dst" ]; then
        if [ "$UPDATE" != "1" ]; then
            say "REFUSING to overwrite existing $_label: $_dst"
            say "re-run with --update to replace it (a timestamped backup is kept)"
            return 4
        fi
        _stamp="$(date -u +%Y%m%dT%H%M%SZ)"
        run cp -p "$_dst" "$_dst.bak.$_stamp"
        say "backed up existing $_label to $_dst.bak.$_stamp"
    fi
    run cp "$_src" "$_dst"
    run chmod "$_mode" "$_dst"
    say "installed $_label: $_dst"
    return 0
}

# --- assets ----------------------------------------------------------------
run mkdir -p "$SERVICE_DIR" "$BOOT_DIR" "$PRIVATE_DIR/logs" "$PRIVATE_DIR/status" "$PRIVATE_DIR/slots" "$PRIVATE_DIR/locks"

install_rc=0
install_asset "$SERVICE_SRC/run" "$SERVICE_DIR/run" 755 run || install_rc=$?
if [ "$install_rc" -ne 0 ]; then exit "$install_rc"; fi
install_asset "$SERVICE_SRC/finish" "$SERVICE_DIR/finish" 755 finish || install_rc=$?
if [ "$install_rc" -ne 0 ]; then exit "$install_rc"; fi
install_asset "$SERVICE_SRC/platrixa_instance_identity.sh" \
    "$SERVICE_DIR/platrixa_instance_identity.sh" 644 identity-resolver || install_rc=$?
if [ "$install_rc" -ne 0 ]; then exit "$install_rc"; fi
install_asset "$BOOT_SRC" "$BOOT_FILE" 755 boot-hook || install_rc=$?
if [ "$install_rc" -ne 0 ]; then exit "$install_rc"; fi

ENV_FILE="$PRIVATE_DIR/worker$SUFFIX.env"
if [ ! -f "$ENV_FILE" ]; then
    run cp "$ENV_EXAMPLE" "$ENV_FILE"
    run chmod 600 "$ENV_FILE"
    say "created $ENV_FILE — EDIT IT (repo path, worker id, model id, this instance's tenant key)"
else
    say "kept existing $ENV_FILE"
fi

# --- credential checks (never print the value) ------------------------------
KEY_FILE="$PRIVATE_DIR/worker$SUFFIX.key"
KEY_OK=0
if [ ! -f "$KEY_FILE" ]; then
    say "MISSING $KEY_FILE — create it with THIS instance's tenant key, then: chmod 600 $KEY_FILE"
    say "the service will refuse to start until it exists"
else
    KEY_OK=1
    perms="$(stat -c '%a' "$KEY_FILE" 2>/dev/null || echo '')"
    case "$perms" in
        600|400) say "key file present with safe permissions ($perms)" ;;
        *) say "UNSAFE permissions on $KEY_FILE ($perms) — run: chmod 600 $KEY_FILE" ;;
    esac
fi

# --- one credential per instance -------------------------------------------
# The runtime refuses a duplicate through its credential registry. This check
# catches the mistake before anything is installed: it compares SHA-256
# digests of the normalized value (leading/trailing whitespace stripped, the
# same normalization the run script and the worker use), so a copy of another
# instance's key — or the same key with different trailing whitespace — is
# refused. No key value is ever printed.
_credential_digest() {
    python - "$1" <<'PY'
import hashlib
import sys

try:
    with open(sys.argv[1], "rb") as handle:
        raw = handle.read()
except OSError:
    sys.exit(2)
try:
    text = raw.decode("utf-8")
except UnicodeDecodeError:
    sys.exit(3)
if "\x00" in text:
    sys.exit(4)
value = text.strip()
if not value or "\n" in value or "\r" in value:
    sys.exit(4)
sys.stdout.write(hashlib.sha256(value.encode("utf-8")).hexdigest())
PY
}

if [ "$KEY_OK" = "1" ]; then
    my_digest=""
    my_digest="$(_credential_digest "$KEY_FILE" 2>/dev/null)" || my_digest=""
    if [ -z "$my_digest" ]; then
        say "note: cannot read $KEY_FILE as one credential line; the service will refuse it"
    else
        for other in "$PRIVATE_DIR"/worker*.key; do
            [ -f "$other" ] || continue
            [ "$other" = "$KEY_FILE" ] && continue
            case "$other" in
                *.bak.*|*.tmp.*) continue ;;
            esac
            other_digest=""
            other_digest="$(_credential_digest "$other" 2>/dev/null)" || other_digest=""
            [ -n "$other_digest" ] || continue
            if [ "$my_digest" = "$other_digest" ]; then
                say "REFUSING: $KEY_FILE uses the same credential as $other"
                say "each worker instance must use its own tenant credential."
                exit 3
            fi
        done
    fi
fi

say "assets installed for service '$SERVICE_NAME'."
say "The Android model app is NOT started by this installer, by Termux:Boot, or by the worker."
say "logs: $PRIVATE_DIR/logs/worker$SUFFIX.log"
say "status: $PRIVATE_DIR/status/worker$SUFFIX.json"

if [ "$START" = "1" ]; then
    run sv up "$SERVICE_NAME"
    say "requested: sv up $SERVICE_NAME"
else
    say "not started. To start now: sv up $SERVICE_NAME"
    say "                       (or: sv restart $SERVICE_NAME after edits)"
fi
