#!/data/data/com.termux/files/usr/bin/sh
# Platrixa - service-local instance identity resolver.
#
# This file is installed next to run/finish and sourced by them. It resolves
# one stable instance name for the physical service directory it is invoked
# from, without relying on a manually injected PLATRIXA_WORKER_INSTANCE value
# in the parent shell.
#
# Contract:
#   Sources (all present sources must agree):
#     1. service directory name: platrixa-worker-<name>
#     2. $SERVICE_DIR/instance.id
#     3. PLATRIXA_WORKER_INSTANCE, if explicitly set
#   If no source is present, only the original default service directory
#   (platrixa-worker) may resolve to "default"; every other case fails closed.
#
# Output variables set on success:
#   INSTANCE, SUFFIX, PLATRIXA_IDENTITY_SOURCE
# Return status: 0 success, 78 (EX_CONFIG) failure.

_platrixa_fail() {
    echo "platrixa-worker: identity resolution failed: $*" >&2
}

_platrixa_valid_instance() {
    _name="$1"
    [ -n "$_name" ] || return 1
    [ "${#_name}" -le 32 ] || return 1
    case "$_name" in
        *[!A-Za-z0-9_-]*) return 1 ;;
    esac
    case "$_name" in
        [A-Za-z0-9]*) : ;;
        *) return 1 ;;
    esac
    return 0
}

platrixa_resolve_instance() {
    INSTANCE=""
    SUFFIX=""
    PLATRIXA_IDENTITY_SOURCE=""

    _service_dir="${SERVICE_DIR:-${PLATRIXA_SERVICE_DIR:-}}"
    if [ -z "$_service_dir" ]; then
        _platrixa_fail "missing service directory"
        return 78
    fi
    # Reject traversal spellings before resolution.
    case "$_service_dir" in
        *../*|*/..|..) _platrixa_fail "service directory escapes its parent"; return 78 ;;
    esac
    if [ ! -d "$_service_dir" ]; then
        _platrixa_fail "service directory does not exist: $_service_dir"
        return 78
    fi
    _service_dir="$(CDPATH= cd "$_service_dir" && pwd)" || {
        _platrixa_fail "cannot resolve service directory: $_service_dir"
        return 78
    }
    SERVICE_DIR="$_service_dir"

    _service_base="${_service_dir##*/}"
    _basename_instance=""
    _basename_named=0
    case "$_service_base" in
        platrixa-worker)
            _basename_instance="default"
            ;;
        platrixa-worker-*)
            _suffix="${_service_base#platrixa-worker-}"
            if ! _platrixa_valid_instance "$_suffix"; then
                _platrixa_fail "invalid instance in service directory name: $_suffix"
                return 78
            fi
            _basename_instance="$_suffix"
            _basename_named=1
            ;;
    esac

    _instance_file="${PLATRIXA_INSTANCE_FILE:-$SERVICE_DIR/instance.id}"
    if [ -n "${PLATRIXA_INSTANCE_FILE:-}" ]; then
        # Reject any traversal spelling outright, even when intermediate dirs
        # do not exist (canonicalization cannot resolve those).
        case "$_instance_file" in
            *../*|*/..|..) _platrixa_fail "identity file escapes service directory: $_instance_file"; return 78 ;;
        esac
        # Canonicalize the containing directory so traversal spellings such as
        # $SERVICE_DIR/sub/../../../outside.id cannot bypass a plain string
        # prefix check. Reject symlinks outright.
        _instance_parent="$(dirname "$_instance_file")"
        if [ -d "$_instance_parent" ]; then
            _instance_parent="$(CDPATH= cd "$_instance_parent" && pwd)" || {
                _platrixa_fail "cannot resolve identity file directory: $_instance_parent"
                return 78
            }
            _instance_file="$_instance_parent/$(basename "$_instance_file")"
        fi
        case "$_instance_file" in
            "$SERVICE_DIR"/*) : ;;
            *)
                _platrixa_fail "identity file escapes service directory: $_instance_file"
                return 78
                ;;
        esac
        if [ -L "$_instance_file" ]; then
            _platrixa_fail "identity file must not be a symlink: $_instance_file"
            return 78
        fi
    fi

    _file_instance=""
    _file_present=0
    # Reject symlinked identity files regardless of how the path was supplied.
    if [ -L "$_instance_file" ]; then
        _platrixa_fail "identity file must not be a symlink: $_instance_file"
        return 78
    fi
    if [ -e "$_instance_file" ]; then
        if [ ! -f "$_instance_file" ] || [ ! -r "$_instance_file" ]; then
            _platrixa_fail "identity file is not readable: $_instance_file"
            return 78
        fi
        _nonempty="$(grep -c . "$_instance_file" 2>/dev/null || printf '0')"
        case "$_nonempty" in *[!0-9]*) _nonempty=0 ;; esac
        if [ "$_nonempty" -gt 1 ]; then
            _platrixa_fail "identity file contains more than one value: $_instance_file"
            return 78
        fi
        _file_instance="$(sed -n '1p' "$_instance_file" | tr -d '\r')"
        if [ -z "$_file_instance" ]; then
            _platrixa_fail "identity file is empty: $_instance_file"
            return 78
        fi
        if ! _platrixa_valid_instance "$_file_instance"; then
            _platrixa_fail "invalid identity in $_instance_file"
            return 78
        fi
        _file_present=1
    fi

    _env_instance=""
    _env_present=0
    if [ "${PLATRIXA_WORKER_INSTANCE+x}" = "x" ]; then
        _env_present=1
        if [ -z "$PLATRIXA_WORKER_INSTANCE" ]; then
            _env_instance="default"
        else
            _env_instance="$PLATRIXA_WORKER_INSTANCE"
        fi
        if ! _platrixa_valid_instance "$_env_instance"; then
            _platrixa_fail "invalid PLATRIXA_WORKER_INSTANCE: $PLATRIXA_WORKER_INSTANCE"
            return 78
        fi
    fi

    _resolved=""
    _source=""
    if [ -n "$_basename_instance" ]; then
        _resolved="$_basename_instance"
        _source="service-directory-name"
    fi
    if [ "$_file_present" = "1" ]; then
        if [ -z "$_resolved" ]; then
            _resolved="$_file_instance"
            _source="instance.id"
        elif [ "$_resolved" != "$_file_instance" ]; then
            _platrixa_fail "conflicting identity sources: directory=$_resolved file=$_file_instance"
            return 78
        fi
    fi
    if [ "$_env_present" = "1" ]; then
        if [ -z "$_resolved" ]; then
            _resolved="$_env_instance"
            _source="environment"
        elif [ "$_resolved" != "$_env_instance" ]; then
            _platrixa_fail "conflicting identity sources: resolved=$_resolved environment=$_env_instance"
            return 78
        fi
    fi

    if [ -z "$_resolved" ]; then
        if [ "$_service_base" = "platrixa-worker" ]; then
            _resolved="default"
            _source="default-service-compatibility"
        else
            _platrixa_fail "missing instance identity configuration"
            return 78
        fi
    fi

    if [ "$_basename_named" = "1" ] && [ "$_resolved" = "default" ]; then
        _platrixa_fail "named service resolved to default"
        return 78
    fi

    INSTANCE="$_resolved"
    if [ "$INSTANCE" = "default" ]; then
        SUFFIX=""
    else
        SUFFIX="-$INSTANCE"
    fi
    PLATRIXA_IDENTITY_SOURCE="$_source"
    return 0
}

# Direct execution prints the resolved identity and nothing else.
if [ "${PLATRIXA_IDENTITY_LIBRARY:-0}" != "1" ]; then
    if platrixa_resolve_instance; then
        printf '%s\n' "$INSTANCE"
        exit 0
    fi
    exit 78
fi