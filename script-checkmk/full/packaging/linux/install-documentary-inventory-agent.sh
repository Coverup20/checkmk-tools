#!/bin/sh
#
# SPDX-License-Identifier: GPL-2.0-only
#
# Download the documentary-inventory-agent package (.deb or .rpm) from a
# repository served URL, install it and configure the collection schedule.
#
# The repository base URL must be provided by the operator and points to the
# directory that serves the built packages (the contents of dist/).

VERSION="0.1.0"

PACKAGE="documentary-inventory-agent"
PACKAGE_VERSION="0.3.0"
RPM_RELEASE="1"
DEB_FILENAME="${PACKAGE}_${PACKAGE_VERSION}_all.deb"
RPM_FILENAME="${PACKAGE}-${PACKAGE_VERSION}-${RPM_RELEASE}.noarch.rpm"

OS_RELEASE_FILE="${DOC_INV_OS_RELEASE_FILE:-/etc/os-release}"
CONFIG_FILE="${DOC_INV_CONFIG_FILE:-/etc/documentary-inventory-agent.conf}"

repo_base_url=""
deb_url=""
rpm_url=""
day="2"
time="06:00"
months="1"
anchor=""
anchor_given=0
dry_run=0
assume_yes=0
pkg_type=""
pkg_url=""
filename=""
tmp_dir=""
cfg_tmp=""

cleanup() {
    if [ -n "$cfg_tmp" ]; then
        rm -f -- "$cfg_tmp" 2>/dev/null || true
    fi
    if [ -n "$tmp_dir" ] && [ -d "$tmp_dir" ]; then
        find "$tmp_dir" -mindepth 1 -delete 2>/dev/null || true
        rmdir "$tmp_dir" 2>/dev/null || true
    fi
}
trap cleanup 0
trap 'exit 1' HUP INT TERM

usage() {
    cat <<EOF
Usage: $0 --repo-base-url URL [OPTIONS]

Download the package from the repository, install it and configure the
documentary inventory schedule, then enable/restart the systemd timer.

Options:
  --repo-base-url URL   Repository base URL serving the package files
                        (required; the directory holding dist/ contents,
                        for example https://<repo-base-url>/dist)
  --day N               Collection day of month, 1-31 (default: 2)
  --time HH:MM          Collection local time, 00:00-23:59 (default: 06:00)
  --months N            Repeat every N months, 1-12 (default: 1)
  --anchor YYYY-MM      First month of the recurrence cycle
                        (default: current month; "" for every month)
  --deb-url URL         Override the .deb download URL
  --rpm-url URL         Override the .rpm download URL
  --dry-run             Show the resolved plan and commands, change nothing
  --yes                 Do not ask for confirmation
  -h, --help            Show this help

Supported distributions (from /etc/os-release):
  Debian family (debian, ubuntu): $DEB_FILENAME
  RHEL family (rhel, centos, rocky, almalinux, fedora): $RPM_FILENAME
EOF
}

log() {
    printf '%s\n' "$*"
}

warn() {
    printf 'WARNING: %s\n' "$*" >&2
}

die() {
    printf 'ERROR: %s\n' "$*" >&2
    exit 1
}

is_uint() {
    case "$1" in
        ''|*[!0-9]*) return 1 ;;
        *) return 0 ;;
    esac
}

strip_zeros() {
    _stz_val=$1
    while :; do
        case "$_stz_val" in
            0?*) _stz_val=${_stz_val#0} ;;
            *) break ;;
        esac
    done
    printf '%s' "$_stz_val"
}

strip_quotes() {
    _sq_val=$1
    case "$_sq_val" in
        \"*\") _sq_val=${_sq_val#\"}; _sq_val=${_sq_val%\"} ;;
        \'*\') _sq_val=${_sq_val#\'}; _sq_val=${_sq_val%\'} ;;
    esac
    printf '%s' "$_sq_val"
}

validate_url() {
    case "$1" in
        http://?*|https://?*|file://?*) ;;
        *) die "invalid URL (must start with http://, https:// or file://): $1" ;;
    esac
}

validate_inputs() {
    [ -n "$repo_base_url" ] || die "--repo-base-url is required (see --help)"
    validate_url "$repo_base_url"
    [ -z "$deb_url" ] || validate_url "$deb_url"
    [ -z "$rpm_url" ] || validate_url "$rpm_url"

    is_uint "$day" || die "--day must be an integer between 1 and 31"
    day=$(strip_zeros "$day")
    [ "$day" -ge 1 ] && [ "$day" -le 31 ] || die "--day must be between 1 and 31"

    case "$time" in
        [01][0-9]:[0-5][0-9]|2[0-3]:[0-5][0-9]) ;;
        *) die "--time must use 24-hour HH:MM format (00:00-23:59)" ;;
    esac

    is_uint "$months" || die "--months must be an integer between 1 and 12"
    months=$(strip_zeros "$months")
    [ "$months" -ge 1 ] && [ "$months" -le 12 ] || die "--months must be between 1 and 12"

    if [ "$anchor_given" = "0" ]; then
        anchor=$(date +%Y-%m)
    fi
    if [ -n "$anchor" ]; then
        case "$anchor" in
            [0-9][0-9][0-9][0-9]-[0-9][0-9]) ;;
            *) die "--anchor must be YYYY-MM or empty (every month)" ;;
        esac
        _ay=${anchor%-*}
        _am=${anchor#*-}
        _ay=$(strip_zeros "$_ay")
        _am=$(strip_zeros "$_am")
        is_uint "$_ay" && is_uint "$_am" || die "--anchor must be YYYY-MM"
        [ "$_ay" -ge 1 ] && [ "$_ay" -le 9999 ] || die "--anchor year out of range"
        [ "$_am" -ge 1 ] && [ "$_am" -le 12 ] || die "--anchor month must be 01-12"
        anchor=$(printf '%04d-%02d' "$_ay" "$_am")
    fi
}

detect_package_type() {
    [ -r "$OS_RELEASE_FILE" ] || die "cannot read $OS_RELEASE_FILE"
    _cr=$(printf '\r')
    _os_id=""
    _os_id_like=""
    while IFS= read -r _line || [ -n "$_line" ]; do
        _line=${_line%"$_cr"}
        case "$_line" in
            ID=*) _os_id=${_line#ID=} ;;
            ID_LIKE=*) _os_id_like=${_line#ID_LIKE=} ;;
        esac
    done < "$OS_RELEASE_FILE"
    _os_id=$(strip_quotes "$_os_id")
    _os_id_like=$(strip_quotes "$_os_id_like")
    _tokens=$(printf '%s %s' "$_os_id" "$_os_id_like" | tr '[:upper:]' '[:lower:]')
    pkg_type=""
    for _tok in $_tokens; do
        case "$_tok" in
            debian|ubuntu)
                pkg_type="deb"
                break
                ;;
            rhel|centos|rocky|almalinux|fedora)
                pkg_type="rpm"
                break
                ;;
        esac
    done
    if [ -z "$pkg_type" ]; then
        die "unsupported distribution (ID=$_os_id ID_LIKE=$_os_id_like); supported: debian, ubuntu, rhel, centos, rocky, almalinux, fedora"
    fi
    if [ "$pkg_type" = "deb" ]; then
        filename=$DEB_FILENAME
        pkg_url=${deb_url:-${repo_base_url%/}/$filename}
    else
        filename=$RPM_FILENAME
        pkg_url=${rpm_url:-${repo_base_url%/}/$filename}
    fi
    validate_url "$pkg_url"
}

fetch_url() {
    _fu_url=$1
    _fu_dest=$2
    if command -v curl >/dev/null 2>&1; then
        curl -fsSL --connect-timeout 15 --retry 2 -o "$_fu_dest" "$_fu_url" 2>/dev/null
        return $?
    fi
    if command -v wget >/dev/null 2>&1; then
        wget -q -T 15 -t 2 -O "$_fu_dest" "$_fu_url" 2>/dev/null
        return $?
    fi
    return 127
}

compute_sha256() {
    if command -v sha256sum >/dev/null 2>&1; then
        sha256sum "$1" | awk '{print $1}'
    elif command -v shasum >/dev/null 2>&1; then
        shasum -a 256 "$1" | awk '{print $1}'
    elif command -v openssl >/dev/null 2>&1; then
        openssl dgst -sha256 "$1" | awk '{print $NF}'
    else
        return 1
    fi
}

update_key() {
    _uk_file=$1
    _uk_key=$2
    _uk_val=$3
    _uk_out="${_uk_file}.next"
    awk -v key="$_uk_key" -v val="$_uk_val" '
        BEGIN { done = 0 }
        {
            line = $0
            sub(/\r$/, "", line)
            probe = line
            sub(/^[[:space:]]*/, "", probe)
            if (index(probe, key) == 1) {
                rest = substr(probe, length(key) + 1)
                sub(/^[[:space:]]*/, "", rest)
                if (substr(rest, 1, 1) == "=") {
                    if (!done) {
                        printf "%s=%s\n", key, val
                        done = 1
                    }
                    next
                }
            }
            print line
        }
        END {
            if (!done) printf "%s=%s\n", key, val
        }
    ' "$_uk_file" > "$_uk_out" || return 1
    mv -f "$_uk_out" "$_uk_file"
}

write_schedule_config() {
    _cfg_dir=${CONFIG_FILE%/*}
    [ -n "$_cfg_dir" ] || _cfg_dir="/"
    if [ "$dry_run" = "1" ]; then
        log "[dry-run] update $CONFIG_FILE: SCHEDULE_DAY=$day SCHEDULE_TIME=$time SCHEDULE_MONTHS=$months SCHEDULE_ANCHOR=$anchor (other keys preserved)"
        return 0
    fi
    [ -d "$_cfg_dir" ] || mkdir -p "$_cfg_dir" || die "cannot create config directory: $_cfg_dir"
    cfg_tmp=$(mktemp "${CONFIG_FILE}.tmp.XXXXXX") || die "cannot create temporary config file in $_cfg_dir"
    if [ -f "$CONFIG_FILE" ]; then
        cat "$CONFIG_FILE" > "$cfg_tmp" || die "cannot read $CONFIG_FILE"
        if [ -s "$cfg_tmp" ] && [ "$(tail -c 1 "$cfg_tmp" | wc -l)" -eq 0 ]; then
            printf '\n' >> "$cfg_tmp"
        fi
    else
        {
            printf '# SPDX-License-Identifier: GPL-2.0-only\n'
            printf '# Documentary inventory schedule (monthly recurrence)\n'
            printf 'COLLECT_ENABLED=1\n'
            printf 'HOSTNAME_OVERRIDE=\n'
        } > "$cfg_tmp"
    fi
    update_key "$cfg_tmp" SCHEDULE_DAY "$day" || die "failed to update SCHEDULE_DAY"
    update_key "$cfg_tmp" SCHEDULE_TIME "$time" || die "failed to update SCHEDULE_TIME"
    update_key "$cfg_tmp" SCHEDULE_MONTHS "$months" || die "failed to update SCHEDULE_MONTHS"
    update_key "$cfg_tmp" SCHEDULE_ANCHOR "$anchor" || die "failed to update SCHEDULE_ANCHOR"
    if [ -f "$CONFIG_FILE" ]; then
        cat "$cfg_tmp" > "$CONFIG_FILE" || die "cannot write $CONFIG_FILE"
    else
        install -m 0644 "$cfg_tmp" "$CONFIG_FILE" || die "cannot create $CONFIG_FILE"
    fi
    rm -f -- "$cfg_tmp"
    cfg_tmp=""
    log "Updated schedule config: $CONFIG_FILE"
}

check_root() {
    if [ "$dry_run" = "1" ]; then
        if [ "$(id -u 2>/dev/null || echo 1)" -ne 0 ]; then
            log "[dry-run] note: real installation requires root"
        fi
        return 0
    fi
    _uid=$(id -u 2>/dev/null || echo 1)
    [ "$_uid" -eq 0 ] || die "must be run as root (use sudo)"
}

confirm() {
    if [ "$dry_run" = "1" ] || [ "$assume_yes" = "1" ]; then
        return 0
    fi
    printf 'Install %s and configure schedule (day=%s time=%s months=%s anchor=%s)? [y/N] ' \
        "$filename" "$day" "$time" "$months" "${anchor:-every-month}"
    _reply=""
    IFS= read -r _reply || _reply=""
    case "$_reply" in
        y|Y|yes|YES) return 0 ;;
        *) log "Aborted."; exit 1 ;;
    esac
}

download_package() {
    pkg_path="$tmp_dir/$filename"
    if [ "$dry_run" = "1" ]; then
        if command -v curl >/dev/null 2>&1; then
            log "[dry-run] curl -fsSL $pkg_url -o $pkg_path"
        elif command -v wget >/dev/null 2>&1; then
            log "[dry-run] wget -q -O $pkg_path $pkg_url"
        else
            log "[dry-run] download $pkg_url -> $pkg_path (curl or wget required)"
        fi
        log "[dry-run] optional checksum check: $pkg_url.sha256 (warning only if unavailable)"
        return 0
    fi
    if ! command -v curl >/dev/null 2>&1 && ! command -v wget >/dev/null 2>&1; then
        die "curl or wget is required to download packages"
    fi
    log "Downloading $pkg_url"
    if ! fetch_url "$pkg_url" "$pkg_path"; then
        die "failed to download package: $pkg_url"
    fi
    [ -s "$pkg_path" ] || die "downloaded package is empty: $pkg_url"

    sum_url="${pkg_url}.sha256"
    sum_file="$tmp_dir/${filename}.sha256"
    if fetch_url "$sum_url" "$sum_file" && [ -s "$sum_file" ]; then
        expected=$(awk 'NR == 1 { print tolower($1); exit }' "$sum_file")
        actual=$(compute_sha256 "$pkg_path") || die "no sha256 tool available (sha256sum, shasum or openssl)"
        if [ -z "$expected" ] || [ "$expected" != "$actual" ]; then
            die "sha256 mismatch for $filename (expected '$expected', got '$actual')"
        fi
        log "SHA256 verified: $actual"
    else
        warn "checksum file not available at $sum_url; skipping verification"
    fi
}

install_package() {
    pkg_path="$tmp_dir/$filename"
    if [ "$pkg_type" = "deb" ]; then
        if [ "$dry_run" = "1" ]; then
            log "[dry-run] DEBIAN_FRONTEND=noninteractive dpkg --force-confdef --force-confold -i $pkg_path"
            return 0
        fi
        command -v dpkg >/dev/null 2>&1 || die "dpkg not found"
        log "Installing .deb package"
        DEBIAN_FRONTEND=noninteractive dpkg --force-confdef --force-confold -i "$pkg_path" || \
            die "dpkg installation failed"
    else
        if [ "$dry_run" = "1" ]; then
            log "[dry-run] rpm -Uvh $pkg_path"
            return 0
        fi
        command -v rpm >/dev/null 2>&1 || die "rpm not found"
        log "Installing .rpm package"
        rpm -Uvh "$pkg_path" || die "rpm installation failed"
    fi
}

configure_timer() {
    if [ "$dry_run" = "1" ]; then
        log "[dry-run] systemctl daemon-reload"
        log "[dry-run] systemctl enable documentary-inventory-collect.timer"
        log "[dry-run] systemctl restart documentary-inventory-collect.timer"
        log "[dry-run] print timer status and next occurrence hint"
        return 0
    fi
    if [ -d /run/systemd/system ] && command -v systemctl >/dev/null 2>&1; then
        systemctl daemon-reload || die "systemctl daemon-reload failed"
        systemctl enable documentary-inventory-collect.timer >/dev/null 2>&1 || \
            die "systemctl enable documentary-inventory-collect.timer failed"
        systemctl restart documentary-inventory-collect.timer || \
            die "systemctl restart documentary-inventory-collect.timer failed"
        log "Timer enabled and restarted."
    else
        warn "systemd is not running; enable the timer manually: systemctl enable --now documentary-inventory-collect.timer"
    fi
}

print_status() {
    if [ "$dry_run" = "1" ]; then
        log "[dry-run] package: $pkg_type ($filename)"
        log "[dry-run] config: $CONFIG_FILE day=$day time=$time months=$months anchor=${anchor:-every-month}"
        log "[dry-run] next occurrence hint: /usr/local/bin/documentary-inventory-schedule next"
        return 0
    fi
    log "Installed $PACKAGE $PACKAGE_VERSION"
    log "Schedule: day=$day time=$time months=$months anchor=${anchor:-every-month}"
    if [ -x /usr/local/bin/documentary-inventory-schedule ]; then
        _next=$(/usr/local/bin/documentary-inventory-schedule next 2>/dev/null || true)
        if [ -n "$_next" ]; then
            log "Next occurrence: $_next"
        fi
    fi
    if [ -d /run/systemd/system ] && command -v systemctl >/dev/null 2>&1; then
        systemctl --no-pager --lines=0 status documentary-inventory-collect.timer 2>/dev/null | head -n 6 || true
    fi
}

main() {
    while [ $# -gt 0 ]; do
        case "$1" in
            --repo-base-url)
                [ $# -ge 2 ] || die "--repo-base-url requires a value"
                repo_base_url=$2
                shift 2
                ;;
            --day)
                [ $# -ge 2 ] || die "--day requires a value"
                day=$2
                shift 2
                ;;
            --time)
                [ $# -ge 2 ] || die "--time requires a value"
                time=$2
                shift 2
                ;;
            --months)
                [ $# -ge 2 ] || die "--months requires a value"
                months=$2
                shift 2
                ;;
            --anchor)
                [ $# -ge 2 ] || die "--anchor requires a value (use \"\" for every month)"
                anchor=$2
                anchor_given=1
                shift 2
                ;;
            --deb-url)
                [ $# -ge 2 ] || die "--deb-url requires a value"
                deb_url=$2
                shift 2
                ;;
            --rpm-url)
                [ $# -ge 2 ] || die "--rpm-url requires a value"
                rpm_url=$2
                shift 2
                ;;
            --dry-run)
                dry_run=1
                shift
                ;;
            --yes)
                assume_yes=1
                shift
                ;;
            -h|--help)
                usage
                exit 0
                ;;
            *)
                usage >&2
                die "unknown option: $1"
                ;;
        esac
    done

    validate_inputs
    detect_package_type
    check_root

    if [ "$dry_run" = "1" ]; then
        log "Plan (dry-run, no changes will be made):"
        log "  os-release: $OS_RELEASE_FILE"
        log "  package type: $pkg_type ($filename)"
        log "  package URL: $pkg_url"
        log "  install destination: $CONFIG_FILE"
        log "  schedule: day=$day time=$time months=$months anchor=${anchor:-every-month}"
    fi

    confirm
    tmp_dir=$(mktemp -d "${TMPDIR:-/tmp}/documentary-inventory-install.XXXXXX") || die "mktemp failed"

    download_package
    install_package
    write_schedule_config
    configure_timer
    print_status
    exit 0
}

main "$@"
