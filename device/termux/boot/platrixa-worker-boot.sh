#!/data/data/com.termux/files/usr/bin/sh
# Platrixa — Termux:Boot startup script (S2 + M7).
#
# Installed to: ~/.termux/boot/platrixa-worker-boot.sh
#
# ONE runsvdir supervises EVERY platrixa-worker* service. This script starts
# that single supervisor and brings up each installed instance. It never starts
# a second runsvdir tree: two supervisors over the same service directory
# would race to restart the same worker.
#
# Startup is bounded and reported:
#   * it waits for runsvdir to appear with a bounded retry loop, not a fixed
#     sleep, so a slow boot does not lose the services and a broken boot does
#     not hang forever;
#   * each service is started with bounded retries;
#   * every failure is written to the log and to stderr, and the script exits
#     non-zero when any service could not be started.
#
# HONEST LIMITS
#   * This does NOT start the Android model app. The model app has no
#     documented boot receiver, so its server must be started manually after a
#     reboot. Each run script waits for the endpoint and each worker gates
#     every claim, so a late model shows up as "not ready", not as failed jobs.
#   * Termux:Boot must be installed and Termux launched once after installing
#     it; see device/termux/README.md.

set -u

PREFIX="${PREFIX:-/data/data/com.termux/files/usr}"
HOME_DIR="${HOME:?HOME must be set}"
LOG_DIR="${PLATRIXA_LOG_DIR:-$HOME_DIR/.platrixa/logs}"
SERVICE_DIR="$PREFIX/var/service"
LOG_FILE="$LOG_DIR/runsvdir.log"

# Bounded waits. 40 x 1s covers a slow phone boot without hanging forever.
SUPERVISOR_ATTEMPTS="${PLATRIXA_BOOT_SUPERVISOR_ATTEMPTS:-40}"
SUPERVISOR_INTERVAL="${PLATRIXA_BOOT_SUPERVISOR_INTERVAL_S:-1}"
SERVICE_ATTEMPTS="${PLATRIXA_BOOT_SERVICE_ATTEMPTS:-10}"
SERVICE_INTERVAL="${PLATRIXA_BOOT_SERVICE_INTERVAL_S:-1}"

export PATH="$PREFIX/bin:$PATH"
mkdir -p "$LOG_DIR"

log_line() {
    echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) platrixa-boot: $*" >>"$LOG_FILE"
}

fail() {
    log_line "ERROR: $*"
    echo "platrixa-boot: $*" >&2
}

# Keep the CPU awake while workers are supervised, when termux-api is present.
if command -v termux-wake-lock >/dev/null 2>&1; then
    termux-wake-lock || true
fi

# Start runsvdir once. `pgrep -f` is used only for this supervisor check; no
# worker is ever matched, signalled or killed by name here.
if ! pgrep -f "runsvdir $SERVICE_DIR" >/dev/null 2>&1; then
    nohup runsvdir -P "$SERVICE_DIR" >>"$LOG_FILE" 2>&1 &
    log_line "started runsvdir -P $SERVICE_DIR"
fi

# Bounded wait for the supervisor. No fixed sleep.
attempt=0
supervisor_ready=0
while [ "$attempt" -lt "$SUPERVISOR_ATTEMPTS" ]; do
    attempt=$((attempt + 1))
    if pgrep -f "runsvdir $SERVICE_DIR" >/dev/null 2>&1; then
        supervisor_ready=1
        break
    fi
    sleep "$SUPERVISOR_INTERVAL"
done
if [ "$supervisor_ready" != "1" ]; then
    fail "runsvdir did not start under $SERVICE_DIR after $attempt attempt(s)"
    exit 1
fi

if ! command -v sv >/dev/null 2>&1; then
    fail "'sv' is not installed; cannot start any service (pkg install runit)"
    exit 1
fi

# Collect installed platrixa services.
services=""
for service in "$SERVICE_DIR"/platrixa-worker*; do
    [ -d "$service" ] || continue
    services="$services $(basename "$service")"
done

if [ -z "$services" ]; then
    fail "no platrixa-worker* service installed under $SERVICE_DIR"
    exit 1
fi

failed=""
started=""
for name in $services; do
    attempt=0
    up=0
    while [ "$attempt" -lt "$SERVICE_ATTEMPTS" ]; do
        attempt=$((attempt + 1))
        if sv up "$name" >>"$LOG_FILE" 2>&1; then
            up=1
            break
        fi
        sleep "$SERVICE_INTERVAL"
    done
    if [ "$up" = "1" ]; then
        started="$started $name"
    else
        failed="$failed $name"
    fi
done

if [ -n "$started" ]; then
    log_line "started:$started"
fi
if [ -n "$failed" ]; then
    fail "could not start:$failed (see the worker log in $LOG_DIR)"
    exit 1
fi

log_line "boot complete"
exit 0
