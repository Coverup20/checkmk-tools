#!/bin/bash
#
# Copyright (C) 2025 Nethesis S.r.l.
# SPDX-License-Identifier: GPL-2.0-only
#
# Checkmk agent plugin: documentary system services (systemd).
# Emits a single section <<<documentary_services:sep(124)>>> with one line
# per service unit. When /etc/documentary-inventory-agent.conf contains a
# valid schedule (day/time/months/anchor), a new collection runs only once
# per scheduled occurrence and the cached output is printed in between.
# Without a valid schedule the fallback INTERVAL seconds behavior is used.
# Install as /usr/lib/check_mk_agent/plugins/documentary_services (0755).

VERSION="0.2.0"
INTERVAL="${DOCUMENTARY_SERVICES_INTERVAL:-2592000}"
CONFIG="/etc/check_mk/documentary_services.cfg"
if [ -r "$CONFIG" ]; then
    . "$CONFIG"
fi
INTERVAL="${DOCUMENTARY_SERVICES_INTERVAL:-$INTERVAL}"

STATE_DIR="${DOCUMENTARY_SERVICES_STATE:-/var/lib/check_mk_agent/documentary_services}"
CACHE_FILE="$STATE_DIR/output.txt"
STAMP_FILE="$STATE_DIR/last_success"

sanitize() {
    printf '%s' "$1" | tr '|\r\n' '/  ' | sed 's/^ *//; s/ *$//'
}

now=$(date +%s)

SCHEDULE_LIB="${DOCUMENTARY_SCHEDULE_LIB:-/usr/local/lib/documentary-inventory/schedule.sh}"
scheduled=0
schedule_latest=""
if [ -r "$SCHEDULE_LIB" ]; then
    # shellcheck source=/dev/null
    . "$SCHEDULE_LIB"
    di_load_config
    if di_schedule_valid; then
        if schedule_latest=$(di_latest_occurrence_epoch "$now"); then
            case "$schedule_latest" in
                ''|*[!0-9]*) schedule_latest="" ;;
                *) scheduled=1 ;;
            esac
        fi
    fi
fi

if [ -s "$CACHE_FILE" ] && [ -f "$STAMP_FILE" ]; then
    last=$(cat "$STAMP_FILE" 2>/dev/null || echo 0)
    case "$last" in (*[!0-9]*|'') last=0 ;; esac
    if [ "$scheduled" = "1" ]; then
        if [ "$last" -ge "$schedule_latest" ]; then
            cat "$CACHE_FILE"
            exit 0
        fi
    elif [ $((now - last)) -lt "$INTERVAL" ]; then
        cat "$CACHE_FILE"
        exit 0
    fi
fi

mkdir -p "$STATE_DIR" 2>/dev/null
body="$STATE_DIR/body.tmp.$$"
tmp="$STATE_DIR/output.tmp.$$"

if command -v systemctl >/dev/null 2>&1; then
    declare -A uf_state=()
    while IFS= read -r line; do
        set -- $line
        unit="${1:-}"
        st="${2:-}"
        [ -n "$unit" ] || continue
        uf_state["$unit"]="$st"
    done < <(systemctl list-unit-files --type=service --no-legend --no-pager 2>/dev/null)

    : > "$body"
    seen=" "
    while IFS= read -r line; do
        line="${line#● }"
        set -- $line
        unit="${1:-}"
        active="${3:-}"
        sub="${4:-}"
        shift 4 2>/dev/null || true
        desc="$*"
        [ -n "$unit" ] || continue
        seen="$seen$unit "
        es="${uf_state[$unit]:-}"
        printf 'systemd|%s|%s|%s|%s||%s|%s|ok\n' "$(sanitize "$unit")" "$(sanitize "$desc")" "$(sanitize "$active")" "$(sanitize "$sub")" "$(sanitize "$es")" "$now" >> "$body"
    done < <(systemctl list-units --type=service --all --no-legend --no-pager --plain 2>/dev/null)

    for unit in "${!uf_state[@]}"; do
        case "$seen" in (*" $unit "*) continue ;; esac
        printf 'systemd|%s|%s|%s|%s||%s|%s|ok\n' "$(sanitize "$unit")" "" "" "" "$(sanitize "${uf_state[$unit]}")" "$now" >> "$body"
    done

    if [ -s "$body" ] && grep -q '|ok$' "$body"; then
        { echo "<<<documentary_services:sep(124)>>>"; sort -t'|' -k2,2 -k1,1 "$body"; } > "$tmp" 2>/dev/null
        rm -f "$body" 2>/dev/null
        if mv -f "$tmp" "$CACHE_FILE" 2>/dev/null; then
            echo "$now" > "$STAMP_FILE" 2>/dev/null
            cat "$CACHE_FILE"
        else
            cat "$tmp" 2>/dev/null
            rm -f "$tmp" 2>/dev/null
        fi
    else
        rm -f "$body" "$tmp" 2>/dev/null
        echo "<<<documentary_services:sep(124)>>>"
        printf 'systemd|__collection__||||||%s|failed\n' "$now"
    fi
else
    rm -f "$body" "$tmp" 2>/dev/null
    echo "<<<documentary_services:sep(124)>>>"
    printf 'systemd|__collection__||||||%s|failed\n' "$now"
fi
exit 0
