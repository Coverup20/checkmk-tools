#!/bin/sh
#
# SPDX-License-Identifier: GPL-2.0-only
#
# Build a signed apk-tools 3 ADB feed for documentary-inventory-agent.
#
# Outputs into dist/feed/ (override with FEED_DIR):
#   documentary-inventory-agent-0.4.0.apk  packaged signed with adbsign
#   packages.adb                           signed ADB index (mkndx)
#   documentary-inventory-feed.pem         PEM public key for /etc/apk/keys
#
# The RSA private key is generated on first run with openssl and kept outside
# the repository (default: ${XDG_CONFIG_HOME:-$HOME/.config}/documentary-inventory-feed,
# override with DOC_INV_FEED_KEY_DIR). Never commit or distribute the private
# key; only the public *.pem file goes to devices.
#
# Usage:
#   APK_BIN=/path/to/apk.static ./make-feed.sh
#
# Requirements:
#   - apk-tools >= 3.0 with the mkndx, adbsign and adbdump applets
#   - openssl (key generation and public key derivation)
#   - sha256sum, awk

VERSION="0.4.0"
PACKAGE="documentary-inventory-agent"
KEY_NAME="${DOC_INV_FEED_KEY_NAME:-documentary-inventory-feed}"
FEED_DESCRIPTION="${FEED_DESCRIPTION:-Documentary inventory agent feed}"

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
DIST_DIR="$SCRIPT_DIR/dist"
FEED_DIR="${FEED_DIR:-$DIST_DIR/feed}"
SRC_APK="${SRC_APK:-$DIST_DIR/$PACKAGE-$VERSION.apk}"
KEY_DIR="${DOC_INV_FEED_KEY_DIR:-${XDG_CONFIG_HOME:-$HOME/.config}/documentary-inventory-feed}"
KEY_FILE="$KEY_DIR/$KEY_NAME.rsa"
PUB_KEY_FILE="$KEY_DIR/$KEY_NAME.pem"
APK_BIN_RESOLVED=""
WORK_DIR=""

usage() {
    cat <<EOF
Usage: $0

Build a signed apk-tools 3 feed from:
  $SRC_APK

Outputs into:
  $FEED_DIR/$PACKAGE-$VERSION.apk
  $FEED_DIR/packages.adb
  $FEED_DIR/$KEY_NAME.pem

Environment:
  APK_BIN                 apk-tools 3 binary (default: apk or apk.static in PATH)
  DOC_INV_FEED_KEY_DIR    Directory for the RSA signing key
                          (default: \$HOME/.config/documentary-inventory-feed)
  DOC_INV_FEED_KEY_NAME   Key basename (default: documentary-inventory-feed)
  SRC_APK                 Package to publish (default: dist/$PACKAGE-$VERSION.apk)
  FEED_DIR                Output feed directory (default: dist/feed)
  FEED_DESCRIPTION        Index description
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
    die "apk-tools 3 binary not found; set APK_BIN to an apk build with mkndx and adbsign"
}

check_apk_applets() {
    _out="$("$APK_BIN_RESOLVED" mkndx 2>&1 || true)"
    case "$_out" in
        *"--output"*) ;;
        *) die "apk binary does not provide the mkndx applet: $APK_BIN_RESOLVED" ;;
    esac
    _out="$("$APK_BIN_RESOLVED" adbsign /nonexistent-documentary-inventory.apk 2>&1 || true)"
    case "$_out" in
        *"No such file"*|*"ENOENT"*|*"not found"*) ;;
        *) die "apk binary does not provide the adbsign applet: $APK_BIN_RESOLVED" ;;
    esac
}

ensure_key() {
    command -v openssl >/dev/null 2>&1 || die "openssl not found (needed for feed key handling)"
    case "$KEY_DIR" in
        /*) ;;
        *) KEY_DIR="$(pwd)/$KEY_DIR" ;;
    esac
    KEY_FILE="$KEY_DIR/$KEY_NAME.rsa"
    PUB_KEY_FILE="$KEY_DIR/$KEY_NAME.pem"
    case "$KEY_FILE" in
        "$SCRIPT_DIR"/*|"$SCRIPT_DIR")
            die "private key must not be stored inside the repository: $KEY_FILE"
            ;;
    esac

    if [ ! -f "$KEY_FILE" ]; then
        log "Generating RSA feed signing key: $KEY_FILE"
        install -d -m 0700 "$KEY_DIR" || die "cannot create key directory: $KEY_DIR"
        _keygen_log=$(mktemp "${TMPDIR:-/tmp}/$PACKAGE-keygen.XXXXXX") || \
            die "mktemp failed"
        if ! (umask 077 && openssl genpkey -algorithm RSA \
            -pkeyopt rsa_keygen_bits:3072 -out "$KEY_FILE") >"$_keygen_log" 2>&1; then
            cat "$_keygen_log" >&2
            rm -f "$_keygen_log"
            die "failed to generate RSA key: $KEY_FILE"
        fi
        rm -f "$_keygen_log"
        chmod 0600 "$KEY_FILE" || die "cannot set permissions on $KEY_FILE"
    else
        log "Using existing private signing key: $KEY_FILE"
    fi

    install -d -m 0755 "$KEY_DIR" 2>/dev/null || true
    openssl pkey -in "$KEY_FILE" -pubout -out "$PUB_KEY_FILE" || \
        die "failed to derive public key from $KEY_FILE"
    chmod 0644 "$PUB_KEY_FILE" 2>/dev/null || true
}

verify_signed() {
    _keys="$1"
    _file="$2"
    "$APK_BIN_RESOLVED" --keys-dir "$_keys" verify "$_file" >/dev/null 2>&1 || \
        die "signature verification failed for $_file"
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

    [ -f "$SRC_APK" ] || die "package not found: $SRC_APK (run build.sh first)"
    detect_apk
    check_apk_applets
    ensure_key

    WORK_DIR=$(mktemp -d "${TMPDIR:-/tmp}/$PACKAGE-feed.XXXXXX") || die "mktemp failed"
    pkg_file="$PACKAGE-$VERSION.apk"
    cp "$SRC_APK" "$WORK_DIR/$pkg_file" || die "cannot copy $SRC_APK"

    # adbsign/mkndx verify existing signatures while reading; --allow-untrusted
    # lets them read the unsigned input, --sign-key adds a new signature.
    log "Signing package with $KEY_FILE ..."
    "$APK_BIN_RESOLVED" --allow-untrusted --sign-key "$KEY_FILE" \
        adbsign "$WORK_DIR/$pkg_file" || die "adbsign failed"

    log "Creating signed index packages.adb ..."
    "$APK_BIN_RESOLVED" --allow-untrusted --sign-key "$KEY_FILE" \
        mkndx -d "$FEED_DESCRIPTION" \
        -o "$WORK_DIR/packages.adb" "$WORK_DIR/$pkg_file" || die "mkndx failed"

    cp "$PUB_KEY_FILE" "$WORK_DIR/$KEY_NAME.pem" || die "cannot stage public key"

    # Self-check both files against the public key with apk verify.
    install -d -m 0755 "$WORK_DIR/verify-keys"
    cp "$WORK_DIR/$KEY_NAME.pem" "$WORK_DIR/verify-keys/$KEY_NAME.pem"
    verify_signed "$WORK_DIR/verify-keys" "$WORK_DIR/$pkg_file"
    verify_signed "$WORK_DIR/verify-keys" "$WORK_DIR/packages.adb"
    log "Signature verification OK (package and index)"

    mkdir -p "$FEED_DIR" || die "cannot create feed directory: $FEED_DIR"
    rm -f "$FEED_DIR/$pkg_file" "$FEED_DIR/packages.adb" "$FEED_DIR/$KEY_NAME.pem"
    cp "$WORK_DIR/$pkg_file" "$WORK_DIR/packages.adb" "$WORK_DIR/$KEY_NAME.pem" "$FEED_DIR/" || \
        die "cannot write feed files into $FEED_DIR"
    chmod 0644 "$FEED_DIR/$pkg_file" "$FEED_DIR/packages.adb" "$FEED_DIR/$KEY_NAME.pem" 2>/dev/null || true

    log "Created signed feed in: $FEED_DIR"
    for f in "$pkg_file" "packages.adb" "$KEY_NAME.pem"; do
        _hash=$(sha256sum "$FEED_DIR/$f" | awk '{print $1}')
        _size=$(wc -c < "$FEED_DIR/$f" | tr -d ' ')
        log "  $f  $_size bytes  sha256 $_hash"
    done
    log "Public key for /etc/apk/keys (any non-hidden *.pem name works): $FEED_DIR/$KEY_NAME.pem"
    log "Feed URL for /etc/apk/repositories.d/customfeeds.list: <base-url>/packages.adb"
    log "On the device: apk update && apk add $PACKAGE"
    log "Private key kept outside the repository: $KEY_FILE"
}

trap cleanup EXIT
trap 'exit 1' HUP INT TERM

main "$@"
