#!/bin/sh
#
# SPDX-License-Identifier: GPL-2.0-only
#
# Build script for the Checkmk agent auto-deploy Linux packages (.deb/.rpm).
# Usage: ./build.sh [all|deb|rpm]
# Outputs packages into ./dist/.
#
# Requirements:
#   .deb: dpkg-deb (from dpkg)
#   .rpm: rpmbuild (from rpm-build / rpm)
#

VERSION="0.2.0"
PACKAGE="checkmk-agent-auto-deploy"
RELEASE="1"

SCRIPT_DIR=$(unset CDPATH; cd -- "$(dirname -- "$0")" && pwd)
SRC_SCRIPT="$SCRIPT_DIR/../../auto-deploy-checks.py"
REPO_ROOT=$(cd -- "$SCRIPT_DIR/../../../../.." && pwd)
INVENTORY_ROOT="${DOCUMENTARY_INVENTORY_ROOT:-$REPO_ROOT/script-checkmk/full}"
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

# shellcheck disable=SC2329
cleanup() {
    if [ -n "$WORK_DIR" ] && [ -d "$WORK_DIR" ]; then
        find "$WORK_DIR" -depth -delete 2>/dev/null || :
    fi
}

require_file() {
    [ -f "$1" ] || die "missing required file: $1"
}

verify_sources() {
    require_file "$SRC_SCRIPT"
    require_file "$SCRIPT_DIR/debian/control"
    require_file "$SCRIPT_DIR/debian/conffiles"
    require_file "$SCRIPT_DIR/debian/postinst"
    require_file "$SCRIPT_DIR/debian/prerm"
    require_file "$SCRIPT_DIR/debian/postrm"
    require_file "$SCRIPT_DIR/checkmk-agent-auto-deploy.spec"
    require_file "$SCRIPT_DIR/config/checkmk-agent-auto-deploy.conf"
    require_file "$SCRIPT_DIR/bin/checkmk-agent-auto-deploy"
    require_file "$SCRIPT_DIR/plugins/documentary_inventory_json"
    require_file "$INVENTORY_ROOT/documentary_services_linux.sh"
    require_file "$INVENTORY_ROOT/documentary_inventory_linux.sh"
    require_file "$INVENTORY_ROOT/packaging/linux/payload/mk_inventory"
    require_file "$INVENTORY_ROOT/packaging/linux/collector/collect.sh"
    require_file "$INVENTORY_ROOT/packaging/linux/lib/schedule.sh"
    require_file "$INVENTORY_ROOT/packaging/linux/bin/documentary-inventory-schedule"
    require_file "$INVENTORY_ROOT/packaging/linux/config/documentary_services.cfg"
    require_file "$INVENTORY_ROOT/packaging/linux/config/mk_inventory.cfg"
    require_file "$INVENTORY_ROOT/packaging/linux/config/documentary-inventory-agent.conf"
    require_file "$INVENTORY_ROOT/packaging/linux/systemd/documentary-inventory-collect.service"
    require_file "$INVENTORY_ROOT/packaging/linux/systemd/documentary-inventory-collect.timer"

    ctrl_version=$(awk '/^Version:/ { print $2; exit }' "$SCRIPT_DIR/debian/control")
    [ "$ctrl_version" = "$VERSION" ] || \
        die "debian/control Version ($ctrl_version) does not match build.sh VERSION ($VERSION)"

    spec_version=$(awk '/^Version:/ { print $2; exit }' "$SCRIPT_DIR/checkmk-agent-auto-deploy.spec")
    [ "$spec_version" = "$VERSION" ] || \
        die "rpm spec Version ($spec_version) does not match build.sh VERSION ($VERSION)"
}

stage_payload() {
    dest="$1"

    install -d -m 0755 "$dest/usr/local/bin"
    install -m 0755 "$SCRIPT_DIR/bin/checkmk-agent-auto-deploy" "$dest/usr/local/bin/checkmk-agent-auto-deploy"
    install -m 0755 "$INVENTORY_ROOT/packaging/linux/bin/documentary-inventory-schedule" "$dest/usr/local/bin/documentary-inventory-schedule"

    install -d -m 0755 "$dest/usr/local/lib/checkmk-agent-auto-deploy"
    install -m 0644 "$SRC_SCRIPT" "$dest/usr/local/lib/checkmk-agent-auto-deploy/auto-deploy-checks.py"

    install -d -m 0755 "$dest/usr/local/lib/documentary-inventory"
    install -m 0755 "$INVENTORY_ROOT/documentary_inventory_linux.sh" "$dest/usr/local/lib/documentary-inventory/documentary_inventory_linux.sh"
    install -m 0755 "$INVENTORY_ROOT/packaging/linux/collector/collect.sh" "$dest/usr/local/lib/documentary-inventory/collect.sh"
    install -m 0755 "$INVENTORY_ROOT/packaging/linux/lib/schedule.sh" "$dest/usr/local/lib/documentary-inventory/schedule.sh"

    install -d -m 0755 "$dest/usr/lib/check_mk_agent/plugins"
    install -m 0755 "$INVENTORY_ROOT/documentary_services_linux.sh" "$dest/usr/lib/check_mk_agent/plugins/documentary_services"
    install -m 0755 "$INVENTORY_ROOT/packaging/linux/payload/mk_inventory" "$dest/usr/lib/check_mk_agent/plugins/mk_inventory"
    install -m 0755 "$SCRIPT_DIR/plugins/documentary_inventory_json" "$dest/usr/lib/check_mk_agent/plugins/documentary_inventory_json"

    install -d -m 0755 "$dest/etc/check_mk"
    install -m 0644 "$SCRIPT_DIR/config/checkmk-agent-auto-deploy.conf" "$dest/etc/checkmk-agent-auto-deploy.conf"
    install -m 0644 "$INVENTORY_ROOT/packaging/linux/config/documentary_services.cfg" "$dest/etc/check_mk/documentary_services.cfg"
    install -m 0644 "$INVENTORY_ROOT/packaging/linux/config/mk_inventory.cfg" "$dest/etc/check_mk/mk_inventory.cfg"
    install -m 0644 "$INVENTORY_ROOT/packaging/linux/config/documentary-inventory-agent.conf" "$dest/etc/documentary-inventory-agent.conf"

    install -d -m 0755 "$dest/systemd"
    install -m 0644 "$INVENTORY_ROOT/packaging/linux/systemd/documentary-inventory-collect.service" "$dest/systemd/documentary-inventory-collect.service"
    install -m 0644 "$INVENTORY_ROOT/packaging/linux/systemd/documentary-inventory-collect.timer" "$dest/systemd/documentary-inventory-collect.timer"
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
    cp "$SCRIPT_DIR/checkmk-agent-auto-deploy.spec" "$rpm_top/SPECS/$PACKAGE.spec"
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
