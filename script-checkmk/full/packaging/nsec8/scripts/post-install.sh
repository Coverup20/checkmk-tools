#!/bin/sh
#
# SPDX-License-Identifier: GPL-2.0-only
#
# documentary-inventory-agent APK post-install and post-upgrade script
# (NethSecurity 8, apk-tools 3, BusyBox).
# Idempotently creates the state directory, adds the cron polling entry to
# /etc/crontabs/root (with marker comments) and restarts busybox crond through
# the OpenWrt init script. Existing crontab lines are preserved.
# Safe to run repeatedly (install, upgrade, reinstall).

PATH=/usr/sbin:/usr/bin:/sbin:/bin
export PATH

ROOT="${IPKG_INSTROOT:-}"
if [ -z "$ROOT" ]; then
    # apk chdirs to the target root before running scripts. When it is not
    # chrooted (e.g. --force-no-chroot image builds) the cwd is the target
    # root instead of "/".
    _cwd=$(pwd 2>/dev/null || true)
    if [ -n "$_cwd" ] && [ "$_cwd" != "/" ]; then
        ROOT="$_cwd"
    fi
fi
ROOT="${ROOT%/}"

CRONTAB_DIR="$ROOT/etc/crontabs"
CRONTAB="$CRONTAB_DIR/root"
BEGIN_MARK="# BEGIN documentary-inventory"
END_MARK="# END documentary-inventory"
CRON_LINE="* * * * * /usr/local/lib/documentary-inventory/collect.sh >/dev/null 2>&1"

if [ -d "$ROOT/mnt/data" ]; then
    STATE_DIR="$ROOT/mnt/data/documentary-inventory"
else
    STATE_DIR="$ROOT/etc/documentary-inventory"
fi

mkdir -p "$STATE_DIR" 2>/dev/null || true
chmod 0755 "$STATE_DIR" 2>/dev/null || true

mkdir -p "$CRONTAB_DIR" 2>/dev/null || true
[ -f "$CRONTAB" ] || : > "$CRONTAB"
chmod 0600 "$CRONTAB" 2>/dev/null || true

tmp="$CRONTAB.documentary-inventory.$$"
if awk -v begin="$BEGIN_MARK" -v end="$END_MARK" -v line="$CRON_LINE" '
    $0 == begin { skip = 1; next }
    $0 == end { skip = 0; next }
    skip { next }
    $0 == line { next }
    { print }
' "$CRONTAB" > "$tmp" 2>/dev/null; then
    {
        printf '%s\n' "$BEGIN_MARK"
        printf '%s\n' "$CRON_LINE"
        printf '%s\n' "$END_MARK"
    } >> "$tmp"
    chmod 0600 "$tmp" 2>/dev/null || true
    mv -f "$tmp" "$CRONTAB" || rm -f "$tmp"
else
    rm -f "$tmp"
fi

if [ -z "$ROOT" ] && [ -x /etc/init.d/cron ]; then
    /etc/init.d/cron restart >/dev/null 2>&1 || true
fi

exit 0
