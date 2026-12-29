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

VERSION="0.4.0"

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

trap 'rm -f -- "$tmp_file" "$stamp_tmp" 2>/dev/null || true' 0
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
exit 0
