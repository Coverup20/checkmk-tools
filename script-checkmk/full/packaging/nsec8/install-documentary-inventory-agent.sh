#!/bin/sh
#
# SPDX-License-Identifier: GPL-2.0-only
#
# Install documentary-inventory-agent on NethSecurity 8 from a signed
# apk-tools 3 feed (packages.adb index + PEM public key) and configure the
# device so the package survives major upgrades:
#   - public key in /etc/apk/keys/<key-name> (previous key backed up in /etc)
#   - key path in /etc/sysupgrade.conf
#   - feed URL in /etc/apk/repositories.d/customfeeds.list
# Offline mode installs a local .apk with --allow-untrusted and skips the feed
# configuration (a local key can still be installed with --key-file).
# POSIX sh / BusyBox ash compatible (no install, hostname, stat, od or
# readlink -f).

set -eu

VERSION="0.1.0"
PACKAGE="documentary-inventory-agent"

KEYS_DIR="/etc/apk/keys"
SYSUPGRADE_CONF="/etc/sysupgrade.conf"
FEED_LIST="/etc/apk/repositories.d/customfeeds.list"
COLLECT_SCRIPT="/usr/local/lib/documentary-inventory/collect.sh"
CONFIG_FILE="/etc/documentary-inventory-agent.conf"
CRONTAB_FILE="/etc/crontabs/root"
SCHEDULE_CLI="/usr/local/bin/documentary-inventory-schedule"
DEFAULT_KEY_NAME="documentary-inventory-feed-ecdsa.pem"
CRON_MARK="# BEGIN documentary-inventory"

feed_url=""
key_url=""
key_file=""
key_name="$DEFAULT_KEY_NAME"
offline_apk=""
dry_run=0
no_sysupgrade=0
ts=""
tmp_dir=""
key_tmp=""
key_src=""
feed_tmp=""

usage() {
    cat <<EOF
Usage: $0 --feed-url URL [OPTIONS]
       $0 --offline PATH [--key-file PATH] [OPTIONS]

Install $PACKAGE on NethSecurity 8 from a signed apk-tools 3
feed and configure the device so the package is reinstalled after a major
upgrade. Use --offline to install a local .apk without feed configuration.

Feed options:
  --feed-url URL        Signed feed index URL, must end in packages.adb
                        (or DOC_INV_FEED_URL). Required unless --offline.
  --key-url URL         Public key PEM URL (or DOC_INV_FEED_KEY_URL).
                        Default: feed URL directory +
                        /$DEFAULT_KEY_NAME
  --key-file PATH       Use a local public key PEM instead of downloading it
  --key-name NAME       Key file name in $KEYS_DIR
                        (default: $DEFAULT_KEY_NAME, must end in .pem)
  --no-sysupgrade       Do not add the key path to $SYSUPGRADE_CONF

Offline options:
  --offline PATH        Install PATH with apk add --allow-untrusted;
                        no feed configuration is written. If --key-file is
                        given the key is installed in $KEYS_DIR and its path
                        is added to $SYSUPGRADE_CONF.

Common options:
  --dry-run             Print actions and commands, change nothing
  -h, --help            Show this help
  --version             Show the script version

Environment:
  DOC_INV_FEED_URL      Default for --feed-url
  DOC_INV_FEED_KEY_URL  Default for --key-url
  TMPDIR                Temporary directory (default: /tmp)

Examples:
  sudo sh $0 --feed-url <feed-packages-adb-url>
  sudo sh $0 --feed-url <feed-packages-adb-url> \\
      --key-url <feed-public-key-url>
  sudo sh $0 --feed-url <feed-packages-adb-url> \\
      --key-file /path/to/<feed-public-key>.pem
  sudo sh $0 --offline /path/to/$PACKAGE-<version>.apk

Log lines are prefixed with "doc-inv-install:". The script exits non-zero
on any failure.
EOF
}

log() {
    printf 'doc-inv-install: %s\n' "$*"
}

warn() {
    printf 'doc-inv-install: WARNING: %s\n' "$*" >&2
}

die() {
    printf 'doc-inv-install: ERROR: %s\n' "$*" >&2
    exit 1
}

cleanup() {
    if [ -n "$feed_tmp" ]; then
        rm -f "$feed_tmp" 2>/dev/null || true
    fi
    if [ -n "$key_tmp" ]; then
        rm -f "$key_tmp" 2>/dev/null || true
    fi
    if [ -n "$tmp_dir" ]; then
        rm -f "$tmp_dir/apk-add.log" 2>/dev/null || true
        rmdir "$tmp_dir" 2>/dev/null || true
    fi
}

validate_url() {
    case "$1" in
        http://?*|https://?*|file://?*)
            ;;
        *)
            die "invalid URL (must start with http://, https:// or file://): $1"
            ;;
    esac
}

validate_inputs() {
    if [ -n "$offline_apk" ]; then
        if [ -n "$feed_url" ]; then
            die "--offline cannot be combined with --feed-url"
        fi
        if [ -n "$key_url" ]; then
            die "--key-url cannot be used with --offline (use --key-file)"
        fi
        [ -f "$offline_apk" ] || die "offline package not found: $offline_apk"
        [ -r "$offline_apk" ] || die "offline package not readable: $offline_apk"
        [ -s "$offline_apk" ] || die "offline package is empty: $offline_apk"
    else
        if [ -z "$feed_url" ]; then
            feed_url="${DOC_INV_FEED_URL:-}"
        fi
        [ -n "$feed_url" ] || \
            die "--feed-url (or DOC_INV_FEED_URL) is required unless --offline is used"
        validate_url "$feed_url"
        case "$feed_url" in
            */packages.adb)
                ;;
            *)
                die "--feed-url must end with packages.adb: $feed_url"
                ;;
        esac
        if [ -z "$key_file" ]; then
            if [ -z "$key_url" ]; then
                key_url="${DOC_INV_FEED_KEY_URL:-}"
            fi
            if [ -z "$key_url" ]; then
                key_url="${feed_url%/packages.adb}/$DEFAULT_KEY_NAME"
            fi
            validate_url "$key_url"
        fi
    fi

    case "$key_name" in
        *.pem)
            ;;
        *)
            die "--key-name must end with .pem: $key_name"
            ;;
    esac
    case "$key_name" in
        */*|*\\*)
            die "--key-name must not contain slashes: $key_name"
            ;;
    esac
    [ "$key_name" != ".pem" ] || die "--key-name is invalid: $key_name"

    if [ -n "$key_file" ]; then
        [ -f "$key_file" ] || die "key file not found: $key_file"
        [ -r "$key_file" ] || die "key file not readable: $key_file"
        [ -s "$key_file" ] || die "key file is empty: $key_file"
        if ! grep -q 'BEGIN PUBLIC KEY' "$key_file"; then
            die "key file is not a PEM public key (missing BEGIN PUBLIC KEY): $key_file"
        fi
    fi
}

check_root() {
    _uid=$(id -u 2>/dev/null || echo 1)
    if [ "$dry_run" = "1" ]; then
        if [ "$_uid" -ne 0 ]; then
            log "[dry-run] note: a real installation requires root"
        fi
        return 0
    fi
    [ "$_uid" -eq 0 ] || die "must be run as root (use sudo)"
}

check_apk() {
    if command -v apk >/dev/null 2>&1; then
        return 0
    fi
    if [ "$dry_run" = "1" ]; then
        warn "apk not found in PATH (required on the target NethSecurity 8 device)"
        return 0
    fi
    die "apk not found in PATH (run this script on a NethSecurity 8 device)"
}

make_tmp_dir() {
    _base="${TMPDIR:-/tmp}"
    if tmp_dir=$(mktemp -d "$_base/doc-inv-install.XXXXXX" 2>/dev/null); then
        return 0
    fi
    if [ "$_base" != "/tmp" ] && \
        tmp_dir=$(mktemp -d "/tmp/doc-inv-install.XXXXXX" 2>/dev/null); then
        return 0
    fi
    tmp_dir="/tmp/doc-inv-install.$$"
    mkdir -p "$tmp_dir" || die "cannot create temporary directory: $tmp_dir"
}

run_with_timeout() {
    if command -v timeout >/dev/null 2>&1; then
        timeout 60 "$@"
    else
        "$@"
    fi
}

download_tool_available() {
    if command -v curl >/dev/null 2>&1; then
        return 0
    fi
    if command -v wget >/dev/null 2>&1; then
        return 0
    fi
    if command -v uclient-fetch >/dev/null 2>&1; then
        return 0
    fi
    return 1
}

download_file() {
    _dl_url=$1
    _dl_dest=$2
    if command -v curl >/dev/null 2>&1; then
        if run_with_timeout curl -fsSL -o "$_dl_dest" "$_dl_url"; then
            return 0
        fi
        return 1
    fi
    if command -v wget >/dev/null 2>&1; then
        if run_with_timeout wget -q -O "$_dl_dest" "$_dl_url"; then
            return 0
        fi
        return 1
    fi
    if command -v uclient-fetch >/dev/null 2>&1; then
        if run_with_timeout uclient-fetch -q -O "$_dl_dest" "$_dl_url"; then
            return 0
        fi
        return 1
    fi
    return 127
}

select_key_source() {
    if [ -n "$key_file" ]; then
        key_src="$key_file"
        log "Using local public key: $key_src"
        return 0
    fi
    if [ "$dry_run" = "1" ]; then
        if command -v curl >/dev/null 2>&1; then
            log "[dry-run] curl -fsSL -o <temp-key> $key_url"
        elif command -v wget >/dev/null 2>&1; then
            log "[dry-run] wget -q -O <temp-key> $key_url"
        elif command -v uclient-fetch >/dev/null 2>&1; then
            log "[dry-run] uclient-fetch -q -O <temp-key> $key_url"
        else
            log "[dry-run] download $key_url -> <temp-key> (curl, wget or uclient-fetch required)"
        fi
        return 0
    fi
    if ! download_tool_available; then
        die "no download tool found (need curl, wget or uclient-fetch) to fetch the public key"
    fi
    key_tmp="$tmp_dir/feed-key.pem"
    key_src="$key_tmp"
    log "Downloading public key: $key_url"
    if ! download_file "$key_url" "$key_tmp"; then
        die "failed to download public key: $key_url"
    fi
    [ -s "$key_tmp" ] || die "downloaded public key is empty: $key_url"
    if ! grep -q 'BEGIN PUBLIC KEY' "$key_tmp"; then
        die "downloaded file is not a PEM public key (missing BEGIN PUBLIC KEY): $key_url"
    fi
    log "Public key sanity check OK (PEM public key)"
}

install_feed_key() {
    _ik_src=$key_src
    _ik_dest="$KEYS_DIR/$key_name"
    _ik_backup="/etc/${key_name}.bak-$ts"
    if [ "$dry_run" = "1" ]; then
        if [ -n "$_ik_src" ] && [ -f "$_ik_dest" ] && \
            cmp -s "$_ik_src" "$_ik_dest" 2>/dev/null; then
            log "[dry-run] public key already installed and unchanged: $_ik_dest"
            return 0
        fi
        if [ -f "$_ik_dest" ]; then
            log "[dry-run] cp $_ik_dest $_ik_backup"
        fi
        _ik_new=${_ik_src:-<downloaded-key>}
        log "[dry-run] cp $_ik_new $_ik_dest && chmod 0644 $_ik_dest"
        return 0
    fi
    [ -n "$_ik_src" ] || die "internal error: public key source is not set"
    if [ -f "$_ik_dest" ] && cmp -s "$_ik_src" "$_ik_dest" 2>/dev/null; then
        log "Public key already installed and unchanged: $_ik_dest"
        return 0
    fi
    mkdir -p "$KEYS_DIR" || die "cannot create key directory: $KEYS_DIR"
    if [ -f "$_ik_dest" ]; then
        cp "$_ik_dest" "$_ik_backup" || \
            die "cannot back up existing key to $_ik_backup"
        chmod 0644 "$_ik_backup" 2>/dev/null || true
        log "Backed up existing key: $_ik_backup"
    fi
    cp "$_ik_src" "$_ik_dest" || die "cannot install public key: $_ik_dest"
    chmod 0644 "$_ik_dest" || die "cannot set permissions on $_ik_dest"
    log "Installed public key: $_ik_dest"
}

sysupgrade_has_line() {
    [ -f "$SYSUPGRADE_CONF" ] || return 1
    awk -v want="$1" '
        {
            t = $0
            sub(/\r$/, "", t)
            if (t == want) found = 1
        }
        END { exit(found ? 0 : 1) }
    ' "$SYSUPGRADE_CONF"
}

configure_sysupgrade() {
    _cs_line="$KEYS_DIR/$key_name"
    _cs_backup="${SYSUPGRADE_CONF}.bak-$ts"
    if [ "$no_sysupgrade" = "1" ]; then
        log "Skipping $SYSUPGRADE_CONF entry (--no-sysupgrade)"
        return 0
    fi
    if sysupgrade_has_line "$_cs_line"; then
        log "$SYSUPGRADE_CONF already lists: $_cs_line"
        return 0
    fi
    if [ "$dry_run" = "1" ]; then
        if [ -f "$SYSUPGRADE_CONF" ]; then
            log "[dry-run] cp $SYSUPGRADE_CONF $_cs_backup"
        fi
        log "[dry-run] append '$_cs_line' to $SYSUPGRADE_CONF"
        return 0
    fi
    if [ -f "$SYSUPGRADE_CONF" ]; then
        cp "$SYSUPGRADE_CONF" "$_cs_backup" || \
            die "cannot back up $SYSUPGRADE_CONF to $_cs_backup"
        log "Backed up: $_cs_backup"
        if [ -s "$SYSUPGRADE_CONF" ]; then
            _cs_last=$(tail -c 1 "$SYSUPGRADE_CONF" | wc -l | tr -d ' ')
            if [ "$_cs_last" -eq 0 ]; then
                printf '\n' >> "$SYSUPGRADE_CONF" || \
                    die "cannot write $SYSUPGRADE_CONF"
            fi
        fi
    fi
    printf '%s\n' "$_cs_line" >> "$SYSUPGRADE_CONF" || \
        die "cannot write $SYSUPGRADE_CONF"
    log "Added $SYSUPGRADE_CONF entry: $_cs_line"
}

feed_list_has_url() {
    [ -f "$FEED_LIST" ] || return 1
    awk -v want="$1" '
        {
            t = $0
            sub(/\r$/, "", t)
            sub(/^[[:space:]]+/, "", t)
            sub(/[[:space:]]+$/, "", t)
            if (t == want) found = 1
        }
        END { exit(found ? 0 : 1) }
    ' "$FEED_LIST"
}

feed_list_removed_entries() {
    [ -f "$FEED_LIST" ] || return 0
    awk '
        {
            t = $0
            sub(/\r$/, "", t)
            sub(/^[[:space:]]+/, "", t)
            sub(/[[:space:]]+$/, "", t)
            if (t == "" || substr(t, 1, 1) == "#") next
            if (t ~ /(packages\.adb|feed-ecdsa)$/ &&
                t ~ /(documentary-inventory|feed-ecdsa)/) {
                print t
            }
        }
    ' "$FEED_LIST"
}

configure_feed_list() {
    _cf_dir=${FEED_LIST%/*}
    _cf_backup="${FEED_LIST}.bak-$ts"
    if feed_list_has_url "$feed_url"; then
        log "Feed already configured in $FEED_LIST: $feed_url"
        return 0
    fi
    if [ "$dry_run" = "1" ]; then
        if [ -f "$FEED_LIST" ]; then
            log "[dry-run] cp $FEED_LIST $_cf_backup"
        fi
        _cf_removed=$(feed_list_removed_entries)
        if [ -n "$_cf_removed" ]; then
            printf '%s\n' "$_cf_removed" | while IFS= read -r _cf_r; do
                log "[dry-run] remove previous feed entry: $_cf_r"
            done
        fi
        log "[dry-run] append feed URL to $FEED_LIST: $feed_url"
        return 0
    fi
    mkdir -p "$_cf_dir" || die "cannot create feed directory: $_cf_dir"
    if [ -f "$FEED_LIST" ]; then
        cp "$FEED_LIST" "$_cf_backup" || \
            die "cannot back up $FEED_LIST to $_cf_backup"
        log "Backed up: $_cf_backup"
    fi
    feed_tmp=$(mktemp "$_cf_dir/.customfeeds.list.tmp.XXXXXX" 2>/dev/null) || \
        feed_tmp=""
    if [ -z "$feed_tmp" ]; then
        feed_tmp="$_cf_dir/.customfeeds.list.tmp.$$"
        if ! : > "$feed_tmp"; then
            die "cannot create temporary file in $_cf_dir"
        fi
    fi
    if [ -f "$FEED_LIST" ]; then
        _cf_removed=$(feed_list_removed_entries)
        if [ -n "$_cf_removed" ]; then
            printf '%s\n' "$_cf_removed" | while IFS= read -r _cf_r; do
                log "Removing previous feed entry: $_cf_r"
            done
        fi
        awk '
            {
                raw = $0
                sub(/\r$/, "", raw)
                t = raw
                sub(/^[[:space:]]+/, "", t)
                sub(/[[:space:]]+$/, "", t)
                if (t != "" && substr(t, 1, 1) != "#" &&
                    t ~ /(packages\.adb|feed-ecdsa)$/ &&
                    t ~ /(documentary-inventory|feed-ecdsa)/) {
                    next
                }
                print raw
            }
        ' "$FEED_LIST" > "$feed_tmp" || die "failed to rewrite $FEED_LIST"
    fi
    printf '%s\n' "$feed_url" >> "$feed_tmp" || \
        die "cannot write temporary feed list: $feed_tmp"
    chmod 0644 "$feed_tmp" 2>/dev/null || true
    mv -f "$feed_tmp" "$FEED_LIST" || die "cannot update $FEED_LIST"
    feed_tmp=""
    log "Feed configured in $FEED_LIST: $feed_url"
}

run_apk_update() {
    if [ "$dry_run" = "1" ]; then
        log "[dry-run] apk update"
        return 0
    fi
    log "Running: apk update"
    if ! apk update; then
        die "apk update failed"
    fi
}

run_apk_add() {
    if [ "$dry_run" = "1" ]; then
        log "[dry-run] apk $*"
        return 0
    fi
    # apk add is idempotent: when the installed version matches the feed it
    # succeeds without changes, and when the feed has a newer version it
    # upgrades the package. Report the previous state, then run it anyway.
    if apk info -e "$PACKAGE" >/dev/null 2>&1; then
        _ra_before=$(apk info -e "$PACKAGE" 2>/dev/null | tr '\n' ' ' || true)
        log "$PACKAGE already installed: $_ra_before"
    fi
    _ra_log="$tmp_dir/apk-add.log"
    log "Running: apk $*"
    if apk "$@" >"$_ra_log" 2>&1; then
        _ra_rc=0
    else
        _ra_rc=$?
    fi
    if [ -s "$_ra_log" ]; then
        cat "$_ra_log"
    fi
    if [ "$_ra_rc" -ne 0 ]; then
        # Tolerate an apk-tools "already installed" refusal only when the
        # package is still present after the call.
        if apk info -e "$PACKAGE" >/dev/null 2>&1 && \
            grep -qi 'already installed' "$_ra_log"; then
            warn "apk reported $PACKAGE already installed; treating as success"
        else
            die "apk $* failed (exit $_ra_rc)"
        fi
    fi
}

verify_install() {
    if [ "$dry_run" = "1" ]; then
        log "[dry-run] verify: apk info -e $PACKAGE"
        log "[dry-run] verify: $COLLECT_SCRIPT"
        log "[dry-run] verify: $CONFIG_FILE"
        log "[dry-run] verify: '$CRON_MARK' block in $CRONTAB_FILE"
        log "[dry-run] schedule CLI hint: $SCHEDULE_CLI show"
        return 0
    fi
    _vf_fail=0
    log "Post-install verification:"
    if apk info -e "$PACKAGE" >/dev/null 2>&1; then
        log "  OK   package installed: $PACKAGE"
    else
        warn "  FAIL package not installed: $PACKAGE"
        _vf_fail=$((_vf_fail + 1))
    fi
    if [ -x "$COLLECT_SCRIPT" ]; then
        log "  OK   collector: $COLLECT_SCRIPT"
    else
        warn "  FAIL collector missing or not executable: $COLLECT_SCRIPT"
        _vf_fail=$((_vf_fail + 1))
    fi
    if [ -f "$CONFIG_FILE" ]; then
        log "  OK   config: $CONFIG_FILE"
    else
        warn "  FAIL config missing: $CONFIG_FILE"
        _vf_fail=$((_vf_fail + 1))
    fi
    if [ -f "$CRONTAB_FILE" ] && grep -q "$CRON_MARK" "$CRONTAB_FILE"; then
        log "  OK   cron block present in $CRONTAB_FILE"
    else
        warn "  FAIL cron block missing in $CRONTAB_FILE"
        _vf_fail=$((_vf_fail + 1))
    fi
    if [ -x "$SCHEDULE_CLI" ]; then
        log "Schedule status:"
        _vf_show=$("$SCHEDULE_CLI" show 2>/dev/null || true)
        if [ -n "$_vf_show" ]; then
            printf '%s\n' "$_vf_show"
        else
            log "  (no output; run: $SCHEDULE_CLI show)"
        fi
        _vf_next=$("$SCHEDULE_CLI" next 2>/dev/null || true)
        if [ -n "$_vf_next" ]; then
            log "Next occurrence: $_vf_next"
        fi
    else
        log "Schedule CLI hint: $SCHEDULE_CLI show (CLI not found)"
    fi
    if [ "$_vf_fail" -gt 0 ]; then
        die "post-install verification failed ($_vf_fail check(s))"
    fi
    log "Installed $PACKAGE successfully."
}

main() {
    while [ $# -gt 0 ]; do
        case "$1" in
            --feed-url)
                [ $# -ge 2 ] || die "--feed-url requires a value"
                feed_url=$2
                shift 2
                ;;
            --key-url)
                [ $# -ge 2 ] || die "--key-url requires a value"
                key_url=$2
                shift 2
                ;;
            --key-file)
                [ $# -ge 2 ] || die "--key-file requires a value"
                key_file=$2
                shift 2
                ;;
            --key-name)
                [ $# -ge 2 ] || die "--key-name requires a value"
                key_name=$2
                shift 2
                ;;
            --offline)
                [ $# -ge 2 ] || die "--offline requires a value"
                offline_apk=$2
                shift 2
                ;;
            --dry-run)
                dry_run=1
                shift
                ;;
            --no-sysupgrade)
                no_sysupgrade=1
                shift
                ;;
            -h|--help)
                usage
                exit 0
                ;;
            --version)
                printf 'install-documentary-inventory-agent.sh %s\n' "$VERSION"
                exit 0
                ;;
            *)
                usage >&2
                die "unknown option: $1"
                ;;
        esac
    done

    validate_inputs
    check_root
    check_apk

    ts=$(date +%Y%m%d-%H%M%S 2>/dev/null || true)
    [ -n "$ts" ] || die "cannot determine timestamp with date"

    if [ "$dry_run" = "1" ]; then
        log "Plan (dry-run, no changes will be made):"
    fi

    if [ -n "$offline_apk" ]; then
        log "Mode: offline package $offline_apk"
        if [ "$dry_run" != "1" ]; then
            make_tmp_dir
        fi
        if [ -n "$key_file" ]; then
            select_key_source
            install_feed_key
            configure_sysupgrade
        else
            log "Offline mode: skipping feed and key configuration"
        fi
        run_apk_add add --allow-untrusted "$offline_apk"
    else
        log "Mode: signed feed $feed_url"
        if [ "$dry_run" != "1" ]; then
            make_tmp_dir
        fi
        select_key_source
        install_feed_key
        configure_sysupgrade
        configure_feed_list
        run_apk_update
        run_apk_add add "$PACKAGE"
    fi

    verify_install
}

trap cleanup EXIT
trap 'exit 1' HUP INT TERM

main "$@"
