#!/bin/sh
#
# SPDX-License-Identifier: GPL-2.0-only
#
# Build script for the documentary inventory agent Linux packages (.deb/.rpm).
# Usage: ./build.sh [all|deb|rpm]
# Outputs packages into ./dist/.
#
# Requirements:
#   .deb: dpkg-deb (from dpkg)
#   .rpm: rpmbuild (from rpm-build / rpm)
#
# Source files expected two levels above this directory:
#   documentary_services_linux.sh
#   documentary_inventory_linux.sh
#   mk_inventory.linux.localtmp (upstream reference)
# The packaged mk_inventory is the patched copy in payload/mk_inventory.

VERSION="0.3.0"
PACKAGE="documentary-inventory-agent"
RELEASE="1"
EXPECTED_MK_INVENTORY_MD5="6286f5d2dc9c2f2080dad153262dbb1f"
EXPECTED_MK_INVENTORY_SIZE="6512"

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
SOURCE_DIR=$(CDPATH= cd -- "$SCRIPT_DIR/../.." && pwd)
DIST_DIR="$SCRIPT_DIR/dist"
WORK_DIR=""

usage() {
    cat <<EOF
Usage: $0 [all|deb|rpm]

Build the Linux packages into:
  $DIST_DIR

Targets:
  all   Build both .deb and .rpm when the required tools are available (default)
  deb   Build only the .deb package (requires dpkg-deb)
  rpm   Build only the .rpm package (requires rpmbuild)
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
    SERVICES_SRC="$SOURCE_DIR/documentary_services_linux.sh"
    INVENTORY_SRC="$SOURCE_DIR/documentary_inventory_linux.sh"
    MK_INVENTORY_SRC="$SOURCE_DIR/mk_inventory.linux.localtmp"

    require_file "$SERVICES_SRC"
    require_file "$INVENTORY_SRC"
    require_file "$MK_INVENTORY_SRC"
    require_file "$SCRIPT_DIR/debian/control"
    require_file "$SCRIPT_DIR/debian/conffiles"
    require_file "$SCRIPT_DIR/debian/postinst"
    require_file "$SCRIPT_DIR/debian/prerm"
    require_file "$SCRIPT_DIR/debian/postrm"
    require_file "$SCRIPT_DIR/documentary-inventory-agent.spec"
    require_file "$SCRIPT_DIR/config/documentary_services.cfg"
    require_file "$SCRIPT_DIR/config/mk_inventory.cfg"
    require_file "$SCRIPT_DIR/config/documentary-inventory-agent.conf"
    require_file "$SCRIPT_DIR/payload/mk_inventory"
    require_file "$SCRIPT_DIR/lib/schedule.sh"
    require_file "$SCRIPT_DIR/bin/documentary-inventory-schedule"
    require_file "$SCRIPT_DIR/systemd/documentary-inventory-collect.service"
    require_file "$SCRIPT_DIR/systemd/documentary-inventory-collect.timer"
    require_file "$SCRIPT_DIR/collector/collect.sh"

    size=$(wc -c < "$MK_INVENTORY_SRC" | tr -d ' ')
    [ "$size" = "$EXPECTED_MK_INVENTORY_SIZE" ] || \
        die "mk_inventory source size mismatch: got $size, expected $EXPECTED_MK_INVENTORY_SIZE ($MK_INVENTORY_SRC)"

    if command -v md5sum >/dev/null 2>&1; then
        sum=$(md5sum "$MK_INVENTORY_SRC" | awk '{print $1}')
        [ "$sum" = "$EXPECTED_MK_INVENTORY_MD5" ] || \
            die "mk_inventory source checksum mismatch: got $sum, expected $EXPECTED_MK_INVENTORY_MD5 ($MK_INVENTORY_SRC)"
    else
        log "WARNING: md5sum not available; skipping mk_inventory checksum verification"
    fi

    ctrl_version=$(awk '/^Version:/ { print $2; exit }' "$SCRIPT_DIR/debian/control")
    [ "$ctrl_version" = "$VERSION" ] || \
        die "debian/control Version ($ctrl_version) does not match build.sh VERSION ($VERSION)"

    spec_version=$(awk '/^Version:/ { print $2; exit }' "$SCRIPT_DIR/documentary-inventory-agent.spec")
    [ "$spec_version" = "$VERSION" ] || \
        die "rpm spec Version ($spec_version) does not match build.sh VERSION ($VERSION)"
}

stage_payload() {
    dest="$1"

    install -d -m 0755 "$dest/usr/lib/check_mk_agent/plugins"
    install -m 0755 "$SERVICES_SRC" "$dest/usr/lib/check_mk_agent/plugins/documentary_services"
    install -m 0755 "$SCRIPT_DIR/payload/mk_inventory" "$dest/usr/lib/check_mk_agent/plugins/mk_inventory"

    install -d -m 0755 "$dest/usr/local/lib/documentary-inventory"
    install -m 0755 "$INVENTORY_SRC" "$dest/usr/local/lib/documentary-inventory/documentary_inventory_linux.sh"
    install -m 0755 "$SCRIPT_DIR/collector/collect.sh" "$dest/usr/local/lib/documentary-inventory/collect.sh"
    install -m 0755 "$SCRIPT_DIR/lib/schedule.sh" "$dest/usr/local/lib/documentary-inventory/schedule.sh"

    install -d -m 0755 "$dest/usr/local/bin"
    install -m 0755 "$SCRIPT_DIR/bin/documentary-inventory-schedule" "$dest/usr/local/bin/documentary-inventory-schedule"

    install -d -m 0755 "$dest/etc/check_mk"
    install -m 0644 "$SCRIPT_DIR/config/documentary_services.cfg" "$dest/etc/check_mk/documentary_services.cfg"
    install -m 0644 "$SCRIPT_DIR/config/mk_inventory.cfg" "$dest/etc/check_mk/mk_inventory.cfg"
    install -m 0644 "$SCRIPT_DIR/config/documentary-inventory-agent.conf" "$dest/etc/documentary-inventory-agent.conf"

    install -d -m 0755 "$dest/systemd"
    install -m 0644 "$SCRIPT_DIR/systemd/documentary-inventory-collect.service" "$dest/systemd/documentary-inventory-collect.service"
    install -m 0644 "$SCRIPT_DIR/systemd/documentary-inventory-collect.timer" "$dest/systemd/documentary-inventory-collect.timer"
}

build_deb() {
    if ! command -v dpkg-deb >/dev/null 2>&1; then
        log "SKIP deb: dpkg-deb not found (install the dpkg package)"
        return 1
    fi

    log "Building .deb package..."
    payload_dir="$WORK_DIR/payload"
    deb_root="$WORK_DIR/deb/${PACKAGE}_${VERSION}_all"

    install -d -m 0755 "$deb_root/DEBIAN" "$deb_root/usr" "$deb_root/etc"
    cp -Rp "$payload_dir/usr/." "$deb_root/usr/"
    cp -Rp "$payload_dir/etc/." "$deb_root/etc/"

    install -d -m 0755 "$deb_root/lib/systemd/system"
    install -m 0644 "$payload_dir/systemd/documentary-inventory-collect.service" \
        "$deb_root/lib/systemd/system/documentary-inventory-collect.service"
    install -m 0644 "$payload_dir/systemd/documentary-inventory-collect.timer" \
        "$deb_root/lib/systemd/system/documentary-inventory-collect.timer"

    installed_kb=$(du -sk "$deb_root" | awk '{print $1}')
    awk -v sz="$installed_kb" '
        /^Description:/ && !done { print "Installed-Size: " sz; done = 1 }
        { print }
        END { if (!done) print "Installed-Size: " sz }
    ' "$SCRIPT_DIR/debian/control" > "$deb_root/DEBIAN/control"
    chmod 0644 "$deb_root/DEBIAN/control"

    install -m 0644 "$SCRIPT_DIR/debian/conffiles" "$deb_root/DEBIAN/conffiles"
    install -m 0755 "$SCRIPT_DIR/debian/postinst" "$deb_root/DEBIAN/postinst"
    install -m 0755 "$SCRIPT_DIR/debian/prerm" "$deb_root/DEBIAN/prerm"
    install -m 0755 "$SCRIPT_DIR/debian/postrm" "$deb_root/DEBIAN/postrm"

    mkdir -p "$DIST_DIR"
    out_deb="$DIST_DIR/${PACKAGE}_${VERSION}_all.deb"
    if dpkg-deb --help 2>&1 | grep -q -- '--root-owner-group'; then
        dpkg-deb --root-owner-group --build "$deb_root" "$out_deb" >/dev/null
    else
        dpkg-deb --build "$deb_root" "$out_deb" >/dev/null
    fi
    log "Created: $out_deb"
}

build_rpm() {
    if ! command -v rpmbuild >/dev/null 2>&1; then
        log "SKIP rpm: rpmbuild not found (install the rpm-build or rpm package)"
        return 1
    fi

    log "Building .rpm package..."
    payload_dir="$WORK_DIR/payload"
    rpm_top="$WORK_DIR/rpmbuild"
    tar_root="$WORK_DIR/rpm-src/$PACKAGE-$VERSION"

    install -d -m 0755 "$rpm_top/BUILD" "$rpm_top/BUILDROOT" "$rpm_top/RPMS" \
        "$rpm_top/SOURCES" "$rpm_top/SPECS" "$rpm_top/SRPMS"
    install -d -m 0755 "$tar_root"
    cp -Rp "$payload_dir" "$tar_root/payload"
    cp "$SCRIPT_DIR/documentary-inventory-agent.spec" "$rpm_top/SPECS/$PACKAGE.spec"
    tar -czf "$rpm_top/SOURCES/$PACKAGE-$VERSION.tar.gz" -C "$WORK_DIR/rpm-src" "$PACKAGE-$VERSION"

    rpmbuild --define "_topdir $rpm_top" -bb "$rpm_top/SPECS/$PACKAGE.spec"

    built_rpm=$(find "$rpm_top/RPMS" -type f -name "$PACKAGE-$VERSION-$RELEASE*.rpm" | head -n 1)
    [ -n "$built_rpm" ] || die "rpmbuild completed but no .rpm was found under $rpm_top/RPMS"

    mkdir -p "$DIST_DIR"
    cp -p "$built_rpm" "$DIST_DIR/"
    log "Created: $DIST_DIR/$(basename "$built_rpm")"
}

main() {
    target="${1:-all}"
    case "$target" in
        all|deb|rpm) ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            usage >&2
            exit 2
            ;;
    esac

    verify_sources
    WORK_DIR=$(mktemp -d "${TMPDIR:-/tmp}/$PACKAGE.XXXXXX") || die "mktemp failed"
    stage_payload "$WORK_DIR/payload"

    status=0
    case "$target" in
        deb)
            build_deb || status=1
            ;;
        rpm)
            build_rpm || status=1
            ;;
        all)
            build_deb || status=1
            build_rpm || status=1
            ;;
    esac
    exit "$status"
}

trap cleanup EXIT
trap 'exit 1' HUP INT TERM

main "$@"
