#!/bin/sh
#
# SPDX-License-Identifier: GPL-2.0-only
#
# Build script for the documentary inventory agent APK package
# (NethSecurity 8 / OpenWrt, apk-tools 3, ADB package format v3).
# Usage: ./build.sh
# Outputs:
#   dist/documentary-inventory-agent-0.5.0.apk
#   dist/documentary-inventory-agent-0.5.0.apk.sha256
#
# Requirements:
#   - apk-tools >= 3.0 with the mkpkg applet. Set APK_BIN to the binary path
#     (e.g. the sbin/apk.static extracted from Alpine apk-tools-static), or
#     have apk/apk.static in PATH. The apk binary shipped on NethSecurity does
#     not include the mkpkg applet.
#   - sha256sum, awk, sed, sort, find, install
#   - root:root ownership of the staged files: run as root, or let build.sh
#     re-exec itself under `unshare -r` (unprivileged user namespace) when
#     available.

VERSION="0.5.0"
PACKAGE="documentary-inventory-agent"
ARCH="noarch"

SCRIPT_DIR=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
SOURCE_DIR=$(CDPATH='' cd -- "$SCRIPT_DIR/../.." && pwd)
LINUX_PACKAGING_DIR=$(CDPATH='' cd -- "$SCRIPT_DIR/../linux" && pwd)
DIST_DIR="$SCRIPT_DIR/dist"
WORK_DIR=""
APK_BIN_RESOLVED=""

usage() {
    cat <<EOF
Usage: $0

Build the NethSecurity 8 APK package into:
  $DIST_DIR/$PACKAGE-$VERSION.apk
  $DIST_DIR/$PACKAGE-$VERSION.apk.sha256

Environment:
  APK_BIN    Path to an apk-tools 3 binary that provides the mkpkg applet
             (default: apk or apk.static from PATH)
EOF
}

log() {
    printf '%s\n' "$*"
}

die() {
    printf 'ERROR: %s\n' "$*" >&2
    exit 1
}

cleanup() {
    if [ -n "$WORK_DIR" ] && [ -d "$WORK_DIR" ]; then
        find "$WORK_DIR" -depth -delete 2>/dev/null || :
    fi
}

require_file() {
    [ -f "$1" ] || die "missing required file: $1"
}

verify_sources() {
    INVENTORY_SRC="$SOURCE_DIR/documentary_inventory_linux.sh"
    SCHEDULE_SRC="$LINUX_PACKAGING_DIR/lib/schedule.sh"
    CLI_SRC="$LINUX_PACKAGING_DIR/bin/documentary-inventory-schedule"
    COLLECT_SRC="$SCRIPT_DIR/collector/collect.sh"
    CONFIG_SRC="$SCRIPT_DIR/config/documentary-inventory-agent.conf"
    POST_INSTALL_SRC="$SCRIPT_DIR/scripts/post-install.sh"
    PRE_DEINSTALL_SRC="$SCRIPT_DIR/scripts/pre-deinstall.sh"
    KEEP_SRC="$SCRIPT_DIR/apk/keep.d/documentary-inventory"

    require_file "$INVENTORY_SRC"
    require_file "$SCHEDULE_SRC"
    require_file "$CLI_SRC"
    require_file "$COLLECT_SRC"
    require_file "$CONFIG_SRC"
    require_file "$POST_INSTALL_SRC"
    require_file "$PRE_DEINSTALL_SRC"
    require_file "$KEEP_SRC"
}

detect_apk() {
    if [ -n "${APK_BIN:-}" ]; then
        [ -x "$APK_BIN" ] || die "APK_BIN is not executable: $APK_BIN"
        APK_BIN_RESOLVED="$APK_BIN"
        return 0
    fi
    for cand in apk apk.static; do
        if command -v "$cand" >/dev/null 2>&1; then
            APK_BIN_RESOLVED=$(command -v "$cand")
            return 0
        fi
    done
    die "apk-tools 3 binary not found; set APK_BIN to an apk build with the mkpkg applet"
}

check_mkpkg() {
    _out="$("$APK_BIN_RESOLVED" mkpkg 2>&1 || true)"
    case "$_out" in
        *"required info field"*|*"failed to create package"*)
            return 0
            ;;
    esac
    die "apk binary does not provide the mkpkg applet: $APK_BIN_RESOLVED"
}

ensure_root() {
    [ "$(id -u)" -eq 0 ] && return 0
    [ "${DOC_INV_NSEC8_IN_USERNS:-0}" = "1" ] && return 0
    if command -v unshare >/dev/null 2>&1 && unshare -r true >/dev/null 2>&1; then
        log "Re-executing under unshare -r for root:root package ownership..."
        DOC_INV_NSEC8_IN_USERNS=1
        export DOC_INV_NSEC8_IN_USERNS
        exec unshare -r sh "$SCRIPT_DIR/$(basename -- "$0")" "$@"
    fi
    die "root privileges or unshare -r are required to build root:root owned files"
}

stage_payload() {
    root="$1"

    install -d -m 0755 "$root/usr/local/lib/documentary-inventory"
    install -m 0755 "$INVENTORY_SRC" "$root/usr/local/lib/documentary-inventory/documentary_inventory_linux.sh"
    install -m 0755 "$SCHEDULE_SRC" "$root/usr/local/lib/documentary-inventory/schedule.sh"
    install -m 0755 "$COLLECT_SRC" "$root/usr/local/lib/documentary-inventory/collect.sh"

    install -d -m 0755 "$root/usr/local/bin"
    install -m 0755 "$CLI_SRC" "$root/usr/local/bin/documentary-inventory-schedule"

    install -d -m 0755 "$root/etc"
    install -m 0644 "$CONFIG_SRC" "$root/etc/documentary-inventory-agent.conf"

    install -d -m 0755 "$root/lib/upgrade/keep.d"
    install -m 0644 "$KEEP_SRC" "$root/lib/upgrade/keep.d/documentary-inventory"

    install -d -m 0755 "$root/lib/apk/packages"
    cfg_hash=$(sha256sum "$root/etc/documentary-inventory-agent.conf" | awk '{print $1}')
    [ -n "$cfg_hash" ] || die "cannot compute checksum of /etc/documentary-inventory-agent.conf"

    # NethSecurity/OpenWrt metadata consumed by /sbin/sysupgrade:
    #   *.conffiles        list of configuration paths
    #   *.conffiles_static configuration paths with the shipped sha256
    #   *.list             payload file list (used to detect overlay packages)
    printf '%s\n' "/etc/documentary-inventory-agent.conf" > "$root/lib/apk/packages/$PACKAGE.conffiles"
    printf '%s %s\n' "/etc/documentary-inventory-agent.conf" "$cfg_hash" > "$root/lib/apk/packages/$PACKAGE.conffiles_static"
    (
        cd "$root" || exit 1
        find . -type f ! -path './lib/apk/packages/*' | sed 's,^\./,,' | sort | sed 's,^,/,' \
            > "$root/lib/apk/packages/$PACKAGE.list"
    ) || die "cannot generate $PACKAGE.list"
    [ -s "$root/lib/apk/packages/$PACKAGE.list" ] || die "generated $PACKAGE.list is empty"

    chmod 0644 "$root/lib/apk/packages/$PACKAGE.conffiles" \
        "$root/lib/apk/packages/$PACKAGE.conffiles_static" \
        "$root/lib/apk/packages/$PACKAGE.list"
}

build_apk() {
    log "Building APK package with $APK_BIN_RESOLVED ..."
    umask 022
    root="$WORK_DIR/rootfs"
    out_apk="$DIST_DIR/$PACKAGE-$VERSION.apk"

    install -d -m 0755 "$root"
    stage_payload "$root"

    mkdir -p "$DIST_DIR" || die "cannot create $DIST_DIR"
    rm -f "$out_apk" "$out_apk.sha256"

    "$APK_BIN_RESOLVED" mkpkg \
        -I "name:$PACKAGE" \
        -I "version:$VERSION" \
        -I "arch:$ARCH" \
        -I "description:Documentary inventory collector and schedule for NethSecurity 8" \
        -I "license:GPL-2.0-only" \
        -I "maintainer:Checkmk Tools Maintainers <maintainers@example.invalid>" \
        -I "origin:nsec8/$PACKAGE" \
        -F "$root" \
        -s "post-install:$POST_INSTALL_SRC" \
        -s "post-upgrade:$POST_INSTALL_SRC" \
        -s "pre-deinstall:$PRE_DEINSTALL_SRC" \
        -s "post-deinstall:$PRE_DEINSTALL_SRC" \
        -o "$out_apk" || die "apk mkpkg failed"

    [ -s "$out_apk" ] || die "apk mkpkg produced no output: $out_apk"

    if "$APK_BIN_RESOLVED" adbdump "$out_apk" > "$WORK_DIR/adbdump.txt" 2>&1; then
        if grep -q '^info:' "$WORK_DIR/adbdump.txt"; then
            log "Verified ADB package structure with adbdump"
        fi
    else
        log "WARNING: could not verify package with apk adbdump"
    fi

    hash=$(sha256sum "$out_apk" | awk '{print $1}')
    [ -n "$hash" ] || die "cannot compute sha256 of $out_apk"
    printf '%s *%s\n' "$hash" "$(basename "$out_apk")" > "$out_apk.sha256"

    log "Created: $out_apk"
    log "Created: $out_apk.sha256"
    log "SHA256:  $hash"
}

main() {
    case "${1:-}" in
        -h|--help)
            usage
            exit 0
            ;;
        "")
            ;;
        *)
            usage >&2
            exit 2
            ;;
    esac

    verify_sources
    ensure_root "$@"
    detect_apk
    check_mkpkg

    WORK_DIR=$(mktemp -d "${TMPDIR:-/tmp}/$PACKAGE.XXXXXX") || die "mktemp failed"
    build_apk
}

trap cleanup EXIT
trap 'exit 1' HUP INT TERM

main "$@"
