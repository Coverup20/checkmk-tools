#!/bin/sh
#
# SPDX-License-Identifier: GPL-2.0-only
#
# NethSecurity 8 (OpenWrt, BusyBox) wrapper for the standalone documentary
# inventory collector. Runs the collector and atomically writes the JSON
# snapshot to /mnt/data/documentary-inventory/<hostname>.json (persistent ext4
# data partition) or /etc/documentary-inventory/<hostname>.json when /mnt/data
# is not available.
# Invoked every minute by BusyBox crond (/etc/crontabs/root); this script
# checks the shared schedule in /etc/documentary-inventory-agent.conf and
# exits silently when collection is disabled or not due since the last
# successful run (.last_success stamp).
# When no valid schedule is configured it falls back to a 30-day interval.
# After a successful collection, if PUSH_ENABLED=1 and PUSH_DESTINATION is
# set in the config file, the snapshot is pushed over SSH (Dropbear/BusyBox
# ssh) using PUSH_KEY and PUSH_PORT. Push failures are recorded in
# .last_push_error and never fail the collection; success writes .last_push.

# shellcheck disable=SC2034  # package version metadata
VERSION="0.5.0"

CONFIG_FILE="${DOCUMENTARY_INVENTORY_CONFIG:-/etc/documentary-inventory-agent.conf}"
LEGACY_CONFIG_FILE="${DOCUMENTARY_LEGACY_CONFIG:-/etc/default/documentary-inventory-collect}"
SCHEDULE_LIB="${DOCUMENTARY_SCHEDULE_LIB:-/usr/local/lib/documentary-inventory/schedule.sh}"
COLLECTOR="${COLLECTOR:-/usr/local/lib/documentary-inventory/documentary_inventory_linux.sh}"
if [ -z "${STATE_DIR:-}" ]; then
    if [ -d /mnt/data ]; then
        STATE_DIR="/mnt/data/documentary-inventory"
    else
        STATE_DIR="/etc/documentary-inventory"
    fi
fi
FALLBACK_INTERVAL="${DOCUMENTARY_COLLECT_INTERVAL:-2592000}"

case "$FALLBACK_INTERVAL" in
    ''|*[!0-9]*) FALLBACK_INTERVAL=2592000 ;;
esac

# Read a key=value setting from the config file (optional trailing # comment,
# surrounding spaces and quotes are stripped). Prints nothing when absent.
di_config_value() {
    _cv_key=$1
    [ -r "$CONFIG_FILE" ] || return 0
    awk -v key="$_cv_key" '
        {
            line = $0
            sub(/\r$/, "", line)
            sub(/#.*/, "", line)
            sub(/^[[:space:]]+/, "", line)
            sub(/[[:space:]]+$/, "", line)
            if (line == "" || index(line, "=") == 0) next
            if (line ~ /^export[[:space:]]+/) {
                sub(/^export[[:space:]]+/, "", line)
            }
            pos = index(line, "=")
            k = substr(line, 1, pos - 1)
            v = substr(line, pos + 1)
            sub(/^[[:space:]]+/, "", k)
            sub(/[[:space:]]+$/, "", k)
            sub(/^[[:space:]]+/, "", v)
            sub(/[[:space:]]+$/, "", v)
            if (length(v) >= 2) {
                first = substr(v, 1, 1)
                last = substr(v, length(v), 1)
                if ((first == "\"" && last == "\"") || \
                    (first == "\047" && last == "\047")) {
                    v = substr(v, 2, length(v) - 2)
                }
            }
            if (k == key) val = v
        }
        END { printf "%s", val }
    ' "$CONFIG_FILE" 2>/dev/null
}

PUSH_ENABLED="${DOCUMENTARY_PUSH_ENABLED:-}"
if [ -z "$PUSH_ENABLED" ]; then
    PUSH_ENABLED=$(di_config_value PUSH_ENABLED)
fi
[ -n "$PUSH_ENABLED" ] || PUSH_ENABLED=0

PUSH_DESTINATION="${DOCUMENTARY_PUSH_DESTINATION:-}"
if [ -z "$PUSH_DESTINATION" ]; then
    PUSH_DESTINATION=$(di_config_value PUSH_DESTINATION)
fi

PUSH_PORT="${DOCUMENTARY_PUSH_PORT:-}"
if [ -z "$PUSH_PORT" ]; then
    PUSH_PORT=$(di_config_value PUSH_PORT)
fi
[ -n "$PUSH_PORT" ] || PUSH_PORT=22

PUSH_KEY="${DOCUMENTARY_PUSH_KEY:-}"
if [ -z "$PUSH_KEY" ]; then
    PUSH_KEY=$(di_config_value PUSH_KEY)
fi
[ -n "$PUSH_KEY" ] || PUSH_KEY="/mnt/data/documentary-inventory/ssh/id_ed25519"

if [ ! -r "$SCHEDULE_LIB" ]; then
    echo "documentary-inventory-collect: schedule library not readable: $SCHEDULE_LIB" >&2
    exit 1
fi
# shellcheck source=/dev/null
. "$SCHEDULE_LIB"
di_load_config "$CONFIG_FILE" "$LEGACY_CONFIG_FILE"

if [ "${DI_COLLECT_ENABLED:-1}" != "1" ]; then
    exit 0
fi

now=$(date +%s)
case "$now" in
    ''|*[!0-9]*)
        echo "documentary-inventory-collect: cannot determine current time" >&2
        exit 1
        ;;
esac

STAMP_FILE="$STATE_DIR/.last_success"

scheduled=0
latest=""
if di_schedule_valid; then
    if latest=$(di_latest_occurrence_epoch "$now"); then
        case "$latest" in
            ''|*[!0-9]*) latest="" ;;
            *) scheduled=1 ;;
        esac
    fi
fi

if [ -f "$STAMP_FILE" ]; then
    last=$(cat "$STAMP_FILE" 2>/dev/null || echo 0)
    case "$last" in
        ''|*[!0-9]*) last=0 ;;
    esac
    if [ "$scheduled" = "1" ]; then
        if [ "$last" -ge "$latest" ]; then
            exit 0
        fi
    elif [ $((now - last)) -lt "$FALLBACK_INTERVAL" ]; then
        exit 0
    fi
fi

if [ ! -x "$COLLECTOR" ]; then
    echo "documentary-inventory-collect: collector not executable: $COLLECTOR" >&2
    exit 1
fi

hostname_override="${DI_HOSTNAME_OVERRIDE:-}"
if [ -n "$hostname_override" ]; then
    snapshot_host="$hostname_override"
    collector_arg="$hostname_override"
else
    # BusyBox on NethSecurity has no hostname applet; uname -n is always there.
    snapshot_host=$(uname -n 2>/dev/null || true)
    [ -n "$snapshot_host" ] || snapshot_host=$(hostname 2>/dev/null || true)
    collector_arg=""
fi

case "$snapshot_host" in
    ''|.|..|*/*)
        echo "documentary-inventory-collect: invalid hostname: $snapshot_host" >&2
        exit 1
        ;;
esac

# Avoid GNU install(1): BusyBox on NethSecurity has no install applet.
mkdir -p "$STATE_DIR" || exit 1
chmod 0755 "$STATE_DIR" 2>/dev/null || true

out_file="$STATE_DIR/$snapshot_host.json"
tmp_file="$STATE_DIR/.$snapshot_host.json.tmp.$$"
stamp_tmp="$STATE_DIR/.last_success.tmp.$$"
push_err_tmp="$STATE_DIR/.last_push_error.tmp.$$"
push_stamp_tmp="$STATE_DIR/.last_push.tmp.$$"
push_error_file="$STATE_DIR/.last_push_error"

write_push_error() {
    printf '%s\n' "$1" > "$push_err_tmp" 2>/dev/null || return 0
    chmod 0640 "$push_err_tmp" 2>/dev/null || true
    mv -f "$push_err_tmp" "$push_error_file" 2>/dev/null || true
}

trap 'rm -f -- "$tmp_file" "$stamp_tmp" "$push_err_tmp" "$push_stamp_tmp" 2>/dev/null || true' 0
trap 'exit 1' HUP INT TERM

if [ -n "$collector_arg" ]; then
    "$COLLECTOR" "$collector_arg" > "$tmp_file" || exit 1
else
    "$COLLECTOR" > "$tmp_file" || exit 1
fi

if [ ! -s "$tmp_file" ] || \
    ! grep -q '"schema"[[:space:]]*:[[:space:]]*"documentary-direct-collection-1"' "$tmp_file"; then
    echo "documentary-inventory-collect: collector output validation failed" >&2
    exit 1
fi

chmod 0640 "$tmp_file" || exit 1
mv -f "$tmp_file" "$out_file" || exit 1

printf '%s\n' "$now" > "$stamp_tmp" || exit 1
chmod 0644 "$stamp_tmp" || exit 1
mv -f "$stamp_tmp" "$STAMP_FILE" || exit 1

# Optional push of the snapshot over SSH after a successful collection.
# Push problems never change the collection exit status (always 0 here).
if [ "$PUSH_ENABLED" = "1" ] && [ -n "$PUSH_DESTINATION" ]; then
    if [ ! -r "$PUSH_KEY" ]; then
        write_push_error "PUSH_KEY not readable: $PUSH_KEY"
        exit 0
    fi
    case "$PUSH_PORT" in
        ''|*[!0-9]*)
            write_push_error "invalid PUSH_PORT: $PUSH_PORT"
            exit 0
            ;;
    esac
    while :; do
        case "$PUSH_PORT" in
            0?*) PUSH_PORT=${PUSH_PORT#0} ;;
            *) break ;;
        esac
    done
    if [ "$PUSH_PORT" -lt 1 ] || [ "$PUSH_PORT" -gt 65535 ]; then
        write_push_error "invalid PUSH_PORT: $PUSH_PORT"
        exit 0
    fi
    if command -v timeout >/dev/null 2>&1; then
        timeout 120 ssh -y -i "$PUSH_KEY" -p "$PUSH_PORT" \
            "$PUSH_DESTINATION" < "$out_file" >/dev/null 2>"$push_err_tmp"
        push_rc=$?
    else
        ssh -y -i "$PUSH_KEY" -p "$PUSH_PORT" \
            "$PUSH_DESTINATION" < "$out_file" >/dev/null 2>"$push_err_tmp"
        push_rc=$?
    fi
    if [ "$push_rc" -eq 0 ]; then
        if printf '%s\n' "$now" > "$push_stamp_tmp" && \
            chmod 0644 "$push_stamp_tmp" && \
            mv -f "$push_stamp_tmp" "$STATE_DIR/.last_push"; then
            rm -f -- "$push_error_file"
        else
            write_push_error "cannot write $STATE_DIR/.last_push"
        fi
    else
        if [ ! -s "$push_err_tmp" ]; then
            printf 'ssh exited with status %s\n' "$push_rc" > "$push_err_tmp"
        fi
        chmod 0640 "$push_err_tmp" 2>/dev/null || true
        mv -f "$push_err_tmp" "$push_error_file" 2>/dev/null || true
    fi
fi
exit 0
