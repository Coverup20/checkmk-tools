#!/bin/sh
#
# SPDX-License-Identifier: GPL-2.0-only
#
# documentary-inventory-agent APK pre-deinstall and post-deinstall script
# (NethSecurity 8, apk-tools 3, BusyBox).
# Removes the managed cron polling entry from /etc/crontabs/root and restarts
# busybox crond. Configuration and collected data are intentionally kept.
# Safe to run repeatedly.

PATH=/usr/sbin:/usr/bin:/sbin:/bin
export PATH

ROOT="${IPKG_INSTROOT:-}"
if [ -z "$ROOT" ]; then
    _cwd=$(pwd 2>/dev/null || true)
    if [ -n "$_cwd" ] && [ "$_cwd" != "/" ]; then
        ROOT="$_cwd"
    fi
fi
ROOT="${ROOT%/}"

CRONTAB="$ROOT/etc/crontabs/root"
BEGIN_MARK="# BEGIN documentary-inventory"
END_MARK="# END documentary-inventory"
CRON_LINE="* * * * * /usr/local/lib/documentary-inventory/collect.sh >/dev/null 2>&1"

if [ -f "$CRONTAB" ]; then
    tmp="$CRONTAB.documentary-inventory.$$"
    if awk -v begin="$BEGIN_MARK" -v end="$END_MARK" -v line="$CRON_LINE" '
        $0 == begin { skip = 1; next }
        $0 == end { skip = 0; next }
        skip { next }
        $0 == line { next }
        { print }
    ' "$CRONTAB" > "$tmp" 2>/dev/null; then
        chmod 0600 "$tmp" 2>/dev/null || true
        mv -f "$tmp" "$CRONTAB" || rm -f "$tmp"
    else
        rm -f "$tmp"
    fi
fi

if [ -z "$ROOT" ] && [ -x /etc/init.d/cron ]; then
    /etc/init.d/cron restart >/dev/null 2>&1 || true
fi

exit 0
