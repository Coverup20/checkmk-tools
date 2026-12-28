#!/bin/sh
#
# SPDX-License-Identifier: GPL-2.0-only
#
# Shared schedule helpers for documentary-inventory-agent (POSIX sh).
# Sourced by collect.sh, the Checkmk agent plugins and the administrative CLI.
# This library never exits the caller and never changes shell options.
#
# Configuration keys (key=value file, inline comments after '#' are ignored):
#   SCHEDULE_DAY       1-31, clamped to the last day of shorter months
#   SCHEDULE_TIME      HH:MM local time (00:00-23:59)
#   SCHEDULE_MONTHS    every N months (1-12, default 1)
#   SCHEDULE_ANCHOR    YYYY-MM anchor month; empty means every month
#   COLLECT_ENABLED    1/0 enable local collector JSON snapshot
#   HOSTNAME_OVERRIDE  optional hostname override

DI_DEFAULT_CONFIG="/etc/documentary-inventory-agent.conf"
DI_DEFAULT_LEGACY_CONFIG="/etc/default/documentary-inventory-collect"

di_trim() {
    _dt_val=$1
    while :; do
        case "$_dt_val" in
            [[:space:]]*) _dt_val=${_dt_val#?} ;;
            *) break ;;
        esac
    done
    while :; do
        case "$_dt_val" in
            *[[:space:]]) _dt_val=${_dt_val%?} ;;
            *) break ;;
        esac
    done
    printf '%s' "$_dt_val"
}

di_strip_zeros() {
    _sz_val=$1
    while :; do
        case "$_sz_val" in
            0?*) _sz_val=${_sz_val#0} ;;
            *) break ;;
        esac
    done
    printf '%s' "$_sz_val"
}

di_parse_kv_file() {
    _pkf_file=$1
    _pkf_mode=$2
    _pkf_cr=$(printf '\r')
    while IFS= read -r _pkf_line || [ -n "$_pkf_line" ]; do
        _pkf_line=${_pkf_line%"$_pkf_cr"}
        _pkf_line=$(di_trim "$_pkf_line")
        [ -n "$_pkf_line" ] || continue
        case "$_pkf_line" in
            \#*) continue ;;
        esac
        case "$_pkf_line" in
            export[[:space:]]*)
                _pkf_line=${_pkf_line#export}
                _pkf_line=$(di_trim "$_pkf_line")
                ;;
        esac
        case "$_pkf_line" in
            *=*) ;;
            *) continue ;;
        esac
        _pkf_key=$(di_trim "${_pkf_line%%=*}")
        _pkf_val=${_pkf_line#*=}
        _pkf_val=${_pkf_val%%#*}
        _pkf_val=$(di_trim "$_pkf_val")
        case "$_pkf_val" in
            \"*\") _pkf_val=${_pkf_val#\"}; _pkf_val=${_pkf_val%\"} ;;
            \'*\') _pkf_val=${_pkf_val#\'}; _pkf_val=${_pkf_val%\'} ;;
        esac
        if [ "$_pkf_mode" = "legacy" ]; then
            case "$_pkf_key" in
                ENABLED) DI_LEGACY_ENABLED=$_pkf_val ;;
                HOSTNAME_OVERRIDE) DI_LEGACY_HOSTNAME_OVERRIDE=$_pkf_val ;;
            esac
        else
            case "$_pkf_key" in
                SCHEDULE_DAY) DI_SCHEDULE_DAY=$_pkf_val ;;
                SCHEDULE_TIME) DI_SCHEDULE_TIME=$_pkf_val ;;
                SCHEDULE_MONTHS) DI_SCHEDULE_MONTHS=$_pkf_val ;;
                SCHEDULE_ANCHOR) DI_SCHEDULE_ANCHOR=$_pkf_val ;;
                COLLECT_ENABLED) DI_COLLECT_ENABLED=$_pkf_val ;;
                HOSTNAME_OVERRIDE) DI_HOSTNAME_OVERRIDE=$_pkf_val ;;
            esac
        fi
    done < "$_pkf_file"
    return 0
}

# Parse the primary schedule config file only.
di_config_load() {
    _dcl_file=${1:-${DOCUMENTARY_INVENTORY_CONFIG:-$DI_DEFAULT_CONFIG}}
    DI_CONFIG_PATH=$_dcl_file
    DI_CONFIG_READ=0
    DI_SCHEDULE_DAY=""
    DI_SCHEDULE_TIME=""
    DI_SCHEDULE_MONTHS=""
    DI_SCHEDULE_ANCHOR=""
    DI_COLLECT_ENABLED=""
    DI_HOSTNAME_OVERRIDE=""
    [ -r "$_dcl_file" ] || return 1
    DI_CONFIG_READ=1
    di_parse_kv_file "$_dcl_file" config
    return 0
}

# Parse the legacy /etc/default/documentary-inventory-collect file only.
di_legacy_config_load() {
    _dlc_file=${1:-${DOCUMENTARY_LEGACY_CONFIG:-$DI_DEFAULT_LEGACY_CONFIG}}
    DI_LEGACY_READ=0
    DI_LEGACY_ENABLED=""
    DI_LEGACY_HOSTNAME_OVERRIDE=""
    [ -r "$_dlc_file" ] || return 1
    DI_LEGACY_READ=1
    di_parse_kv_file "$_dlc_file" legacy
    return 0
}

# Load effective configuration: the new config file is primary, the legacy
# file is used only when the new config file is not readable.
di_load_config() {
    _dlf_file=${1:-${DOCUMENTARY_INVENTORY_CONFIG:-$DI_DEFAULT_CONFIG}}
    _dlf_legacy=${2:-${DOCUMENTARY_LEGACY_CONFIG:-$DI_DEFAULT_LEGACY_CONFIG}}
    DI_CONFIG_SOURCE=""
    if di_config_load "$_dlf_file"; then
        DI_CONFIG_SOURCE="config"
    elif di_legacy_config_load "$_dlf_legacy"; then
        DI_SCHEDULE_DAY=""
        DI_SCHEDULE_TIME=""
        DI_SCHEDULE_MONTHS=""
        DI_SCHEDULE_ANCHOR=""
        DI_COLLECT_ENABLED=$DI_LEGACY_ENABLED
        DI_HOSTNAME_OVERRIDE=$DI_LEGACY_HOSTNAME_OVERRIDE
        DI_CONFIG_SOURCE="legacy"
    else
        DI_SCHEDULE_DAY=""
        DI_SCHEDULE_TIME=""
        DI_SCHEDULE_MONTHS=""
        DI_SCHEDULE_ANCHOR=""
        DI_COLLECT_ENABLED=""
        DI_HOSTNAME_OVERRIDE=""
    fi
    [ -n "${DI_COLLECT_ENABLED:-}" ] || DI_COLLECT_ENABLED=1
    return 0
}

# Validate schedule values from the currently loaded configuration.
# On success populates DI_DAY, DI_HOUR, DI_MINUTE, DI_MONTHS,
# DI_HAS_ANCHOR, DI_ANCHOR_YEAR and DI_ANCHOR_MONTH.
di_schedule_valid() {
    DI_DAY=""
    DI_HOUR=""
    DI_MINUTE=""
    DI_MONTHS=1
    DI_HAS_ANCHOR=0
    DI_ANCHOR_YEAR=""
    DI_ANCHOR_MONTH=""

    case "${DI_SCHEDULE_DAY:-}" in
        ''|*[!0-9]*) return 1 ;;
    esac
    _v_day=$(di_strip_zeros "$DI_SCHEDULE_DAY")
    [ "$_v_day" -ge 1 ] && [ "$_v_day" -le 31 ] || return 1

    case "${DI_SCHEDULE_TIME:-}" in
        [01][0-9]:[0-5][0-9]|2[0-3]:[0-5][0-9]) ;;
        *) return 1 ;;
    esac
    _v_hour=${DI_SCHEDULE_TIME%%:*}
    _v_minute=${DI_SCHEDULE_TIME#*:}
    _v_hour=$(di_strip_zeros "$_v_hour")
    _v_minute=$(di_strip_zeros "$_v_minute")

    _v_months="${DI_SCHEDULE_MONTHS:-}"
    if [ -z "$_v_months" ]; then
        _v_months=1
    else
        case "$_v_months" in
            *[!0-9]*) return 1 ;;
        esac
        _v_months=$(di_strip_zeros "$_v_months")
        [ "$_v_months" -ge 1 ] && [ "$_v_months" -le 12 ] || return 1
    fi

    _v_anchor="${DI_SCHEDULE_ANCHOR:-}"
    if [ -n "$_v_anchor" ]; then
        case "$_v_anchor" in
            [0-9][0-9][0-9][0-9]-[0-9][0-9]) ;;
            *) return 1 ;;
        esac
        _v_ay=${_v_anchor%-*}
        _v_am=${_v_anchor#*-}
        _v_ay=$(di_strip_zeros "$_v_ay")
        _v_am=$(di_strip_zeros "$_v_am")
        [ "$_v_ay" -ge 1 ] && [ "$_v_ay" -le 9999 ] || return 1
        [ "$_v_am" -ge 1 ] && [ "$_v_am" -le 12 ] || return 1
        DI_HAS_ANCHOR=1
        DI_ANCHOR_YEAR=$_v_ay
        DI_ANCHOR_MONTH=$_v_am
    fi

    DI_DAY=$_v_day
    DI_HOUR=$_v_hour
    DI_MINUTE=$_v_minute
    DI_MONTHS=$_v_months
    return 0
}

di_days_in_month() {
    _dim_year=$1
    _dim_month=$2
    case "$_dim_month" in
        1|3|5|7|8|10|12) printf '31\n' ;;
        4|6|9|11) printf '30\n' ;;
        2)
            if [ $((_dim_year % 4)) -eq 0 ] && \
                { [ $((_dim_year % 100)) -ne 0 ] || [ $((_dim_year % 400)) -eq 0 ]; }; then
                printf '29\n'
            else
                printf '28\n'
            fi
            ;;
        *) return 1 ;;
    esac
    return 0
}

# Convert local date components to epoch seconds (GNU date).
di_date_epoch() {
    _de_stamp=$(printf '%04d-%02d-%02d %02d:%02d:00' "$1" "$2" "$3" "$4" "$5") || return 1
    _de_epoch=$(date -d "$_de_stamp" '+%s' 2>/dev/null) || return 1
    case "$_de_epoch" in
        ''|*[!0-9]*) return 1 ;;
    esac
    printf '%s\n' "$_de_epoch"
}

# Convert epoch seconds to normalized local "YEAR MONTH".
di_epoch_year_month() {
    _eym=$(date -d "@$1" '+%Y %m' 2>/dev/null) || return 1
    _ey=${_eym%% *}
    _em=${_eym##* }
    case "$_ey$_em" in
        ''|*[!0-9]*) return 1 ;;
    esac
    printf '%s %s\n' "$(di_strip_zeros "$_ey")" "$(di_strip_zeros "$_em")"
}

di_format_epoch() {
    date -d "@$1" '+%Y-%m-%d %H:%M:%S %Z' 2>/dev/null || printf '%s' "$1"
}

di_is_occurrence_month() {
    [ "$DI_HAS_ANCHOR" = "1" ] || return 0
    _iom_delta=$(( ($1 * 12 + $2) - (DI_ANCHOR_YEAR * 12 + DI_ANCHOR_MONTH) ))
    _iom_rem=$(( _iom_delta % DI_MONTHS ))
    if [ "$_iom_rem" -lt 0 ]; then
        _iom_rem=$(( _iom_rem + DI_MONTHS ))
    fi
    [ "$_iom_rem" -eq 0 ]
}

# Epoch of the scheduled occurrence inside the given month (day clamped).
di_occurrence_epoch() {
    _oe_year=$1
    _oe_month=$2
    _oe_dim=$(di_days_in_month "$_oe_year" "$_oe_month") || return 1
    _oe_day=$DI_DAY
    if [ "$_oe_day" -gt "$_oe_dim" ]; then
        _oe_day=$_oe_dim
    fi
    di_date_epoch "$_oe_year" "$_oe_month" "$_oe_day" "$DI_HOUR" "$DI_MINUTE"
}

# Most recent occurrence at or before now.
di_latest_occurrence_epoch() {
    _lo_now=$1
    di_schedule_valid || return 1
    _lo_ym=$(di_epoch_year_month "$_lo_now") || return 1
    _lo_year=${_lo_ym%% *}
    _lo_month=${_lo_ym##* }
    if [ "$DI_HAS_ANCHOR" = "1" ]; then
        _lo_limit=$(( DI_MONTHS + 1 ))
    else
        _lo_limit=2
    fi
    _lo_i=0
    while [ "$_lo_i" -lt "$_lo_limit" ]; do
        if di_is_occurrence_month "$_lo_year" "$_lo_month"; then
            _lo_cand=$(di_occurrence_epoch "$_lo_year" "$_lo_month") || return 1
            if [ "$_lo_cand" -le "$_lo_now" ]; then
                printf '%s\n' "$_lo_cand"
                return 0
            fi
        fi
        _lo_month=$((_lo_month - 1))
        if [ "$_lo_month" -eq 0 ]; then
            _lo_month=12
            _lo_year=$((_lo_year - 1))
        fi
        _lo_i=$((_lo_i + 1))
    done
    _lo_month=$((_lo_month - 1))
    if [ "$_lo_month" -eq 0 ]; then
        _lo_month=12
        _lo_year=$((_lo_year - 1))
    fi
    di_occurrence_epoch "$_lo_year" "$_lo_month"
}

# First occurrence strictly after now.
di_next_occurrence_epoch() {
    _no_now=$1
    di_schedule_valid || return 1
    _no_ym=$(di_epoch_year_month "$_no_now") || return 1
    _no_year=${_no_ym%% *}
    _no_month=${_no_ym##* }
    if [ "$DI_HAS_ANCHOR" = "1" ]; then
        _no_limit=$(( DI_MONTHS + 1 ))
    else
        _no_limit=2
    fi
    _no_i=0
    while [ "$_no_i" -lt "$_no_limit" ]; do
        if di_is_occurrence_month "$_no_year" "$_no_month"; then
            _no_cand=$(di_occurrence_epoch "$_no_year" "$_no_month") || return 1
            if [ "$_no_cand" -gt "$_no_now" ]; then
                printf '%s\n' "$_no_cand"
                return 0
            fi
        fi
        _no_month=$((_no_month + 1))
        if [ "$_no_month" -eq 13 ]; then
            _no_month=1
            _no_year=$((_no_year + 1))
        fi
        _no_i=$((_no_i + 1))
    done
    _no_month=$((_no_month + 1))
    if [ "$_no_month" -eq 13 ]; then
        _no_month=1
        _no_year=$((_no_year + 1))
    fi
    di_occurrence_epoch "$_no_year" "$_no_month"
}
