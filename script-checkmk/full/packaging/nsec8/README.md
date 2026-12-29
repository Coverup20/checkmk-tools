# Documentary Inventory Agent - NethSecurity 8 APK Packaging

APK package for the standalone documentary inventory collector on NethSecurity
8 (OpenWrt-based, BusyBox userland, apk-tools 3 / ADB v3 package format).

## Package overview

| Field | Value |
| --- | --- |
| Package name | `documentary-inventory-agent` |
| Version | `0.5.0` |
| Architecture | `noarch` |
| Format | apk-tools 3 ADB package (`.apk`, `ADBd` header) |
| License | `GPL-2.0-only` |
| Output | `dist/documentary-inventory-agent-0.5.0.apk` + `.sha256` |
| Signing | Unsigned (`--allow-untrusted` for tests; see Production feed) |

## Package contents

- `/usr/local/lib/documentary-inventory/documentary_inventory_linux.sh`
  (0755, from `../../documentary_inventory_linux.sh`): read-only JSON
  collector (`documentary-direct-collection-1`).
- `/usr/local/lib/documentary-inventory/schedule.sh` (0755, from
  `../linux/lib/schedule.sh`): POSIX schedule parser and occurrence
  calculator.
- `/usr/local/lib/documentary-inventory/collect.sh` (0755, from
  `collector/collect.sh`): NSec8 collector wrapper and schedule poll.
- `/usr/local/bin/documentary-inventory-schedule` (0755, from
  `../linux/bin/documentary-inventory-schedule`): administrative CLI
  (`show`, `validate`, `latest`, `next`, `set`).
- `/etc/documentary-inventory-agent.conf` (0644, from
  `config/documentary-inventory-agent.conf`): schedule configuration
  (conffile).
- `/lib/upgrade/keep.d/documentary-inventory` (0644, from
  `apk/keep.d/documentary-inventory`): paths kept/backed up by sysupgrade.
- `/lib/apk/packages/documentary-inventory-agent.conffiles` (0644,
  generated): declares `/etc/documentary-inventory-agent.conf` as conffile.
- `/lib/apk/packages/documentary-inventory-agent.conffiles_static` (0644,
  generated): conffile path with shipped sha256 (read by `sysupgrade`).
- `/lib/apk/packages/documentary-inventory-agent.list` (0644, generated):
  payload file list (overlay package detection).

APK maintainer scripts embedded in the package:

- `post-install` and `post-upgrade` (same script, `scripts/post-install.sh`):
  create the state directory, add the cron entry to `/etc/crontabs/root`
  idempotently and restart cron.
- `pre-deinstall` and `post-deinstall` (same script,
  `scripts/pre-deinstall.sh`): remove the cron entry and restart cron;
  configuration and collected data are kept.

## Schedule configuration

`/etc/documentary-inventory-agent.conf` is a `key=value` file with English
comments; inline comments after `#` are accepted.

```ini
SCHEDULE_DAY=2          # 1-31 (clamped to last day of shorter months)
SCHEDULE_TIME=06:00     # HH:MM local time
SCHEDULE_MONTHS=1       # every N months (1-12)
SCHEDULE_ANCHOR=        # YYYY-MM anchor month; empty = every month
COLLECT_ENABLED=1       # local collector JSON snapshot enable
HOSTNAME_OVERRIDE=
# PUSH_ENABLED=1       # 1 = push the snapshot after collection
# PUSH_DESTINATION=    # user@host ssh destination (empty = no push)
# PUSH_PORT=22         # ssh TCP port
# PUSH_KEY=/mnt/data/documentary-inventory/ssh/id_ed25519
```

Semantics are identical to the Linux package: a new collection runs once per
scheduled occurrence (`.last_success` stamp), the day is clamped to the last
day of shorter months, and an invalid/missing schedule falls back to a 30-day
interval. `COLLECT_ENABLED=0` disables the local snapshot.

### Snapshot push over SSH

The push settings are disabled by default. When `PUSH_ENABLED=1` and
`PUSH_DESTINATION` is non-empty, after a successful collection and
`.last_success` update `collect.sh` sends the JSON snapshot to the remote
host with the Dropbear/BusyBox `ssh` client:

```sh
timeout 120 ssh -y -i "$PUSH_KEY" -p "$PUSH_PORT" \
    "$PUSH_DESTINATION" < <hostname>.json
```

- `PUSH_ENABLED`: `1` enables the push, default `0`.
- `PUSH_DESTINATION`: ssh destination, for example `user@host`; empty
  disables the push.
- `PUSH_PORT`: ssh TCP port, default `22` (must be numeric, 1-65535).
- `PUSH_KEY`: private key path, default
  `/mnt/data/documentary-inventory/ssh/id_ed25519`; must be readable by
  root.
- `timeout 120` is used when the `timeout` applet is available.
- `-y` accepts an unknown host key (Dropbear/BusyBox `ssh`).

On success the current epoch is written to `.last_push` and any previous
`.last_push_error` is removed. Push failures (unreadable key, invalid port,
ssh error or timeout) write the error message to `.last_push_error` and do
not change the collector exit status (collection already succeeded). The
cron line redirects output to `/dev/null`, and push paths print nothing.

The administrative CLI is installed at
`/usr/local/bin/documentary-inventory-schedule`:

```sh
documentary-inventory-schedule show
documentary-inventory-schedule validate
documentary-inventory-schedule next
documentary-inventory-schedule set --day 31 --time 04:30 --months 2 \
    --anchor 2026-01
```

## State and output directory

`collect.sh` writes `<hostname>.json` (mode 0640, atomic rename) and the
`.last_success` stamp to the persistent ext4 data partition:

- `/mnt/data/documentary-inventory` when `/mnt/data` exists (standard
  NethSecurity 8 layout: separate ext4 data partition mounted on `/mnt/data`),
- `/etc/documentary-inventory` as fallback when `/mnt/data` is missing.

The root filesystem is an overlay and `/var` is a symlink to tmpfs (`/tmp`),
so `/var/lib/documentary-inventory` would not survive a reboot; it is not used.

## Cron integration

NethSecurity 8 runs BusyBox `crond` through `/etc/init.d/cron` (procd). The
post-install/post-upgrade script appends this marked block to
`/etc/crontabs/root` (existing lines are preserved, duplicates are removed
before appending):

```cron
# BEGIN documentary-inventory
* * * * * /usr/local/lib/documentary-inventory/collect.sh >/dev/null 2>&1
# END documentary-inventory
```

`collect.sh` exits silently when the schedule is not due, so polling every
minute only spawns a short-lived shell (same cadence as the systemd timer on
Linux). The pre-deinstall/post-deinstall script removes the marked block.
`/etc/crontabs/root` has mode 0600 and is preserved across sysupgrade by
BusyBox's `/lib/upgrade/keep.d/busybox` (`/etc/crontabs/`).

## Upgrade survival mechanism

The package uses the NethSecurity/OpenWrt apk-tools 3 mechanisms:

1. **Conffile metadata**: `build.sh` generates
   `/lib/apk/packages/documentary-inventory-agent.conffiles` and
   `.conffiles_static` (path + sha256 of the shipped configuration).
   `sysupgrade` reads all `*.conffiles_static` files to detect modified
   configuration files and include them in the configuration backup.
2. **apk protected path**: apk-tools 3 protects `/etc` by default (`+etc`), so
   a modified `/etc/documentary-inventory-agent.conf` is not overwritten on
   package upgrade; the new version is stored as `.apk-new`.
3. **Overlay package tracking**: `sysupgrade -k` (called by `ns-upgrade`)
   scans `/lib/apk/packages/*.list` and records the package as `overlay` in
   `/etc/backup/installed_packages.txt`. After a major upgrade
   `/usr/sbin/ns-restore-extra-packages` runs `apk update` and
   `apk add documentary-inventory-agent`, which reinstalls the package and
   re-runs the post-install script.
4. **keep.d**: `/lib/upgrade/keep.d/documentary-inventory` lists
   `/etc/documentary-inventory-agent.conf`, `/mnt/data/documentary-inventory`
   and the fallback `/etc/documentary-inventory`, so sysupgrade keeps/backs up
   these paths.
5. **Persistent partition**: `/mnt/data` is a separate ext4 partition and is
   not touched by sysupgrade, so collected snapshots survive independently.
6. **Cron**: `/etc/crontabs/root` is preserved by the BusyBox keep.d; the
   post-upgrade/post-install script is idempotent and re-adds the entry if it
   is missing.

## Build

Requirements:

- apk-tools >= 3.0 with the `mkpkg` applet. Alpine's `apk-tools-static`
  package provides a static binary with `mkpkg`, `adbdump`, `mkndx`, `adbsign`
  (the `apk` binary installed on NethSecurity does not expose `mkpkg`).
- `sha256sum`, `awk`, `sed`, `sort`, `find`, `install`.
- Root or unprivileged user namespaces: when run as a non-root user,
  `build.sh` re-executes itself under `unshare -r` so staged files are recorded
  as `root:root` inside the package.

Example (Linux or WSL Ubuntu):

```sh
# Extract apk-tools-static from Alpine (once), then:
cd full/packaging/nsec8
APK_BIN=/path/to/apktools/sbin/apk.static ./build.sh
```

`build.sh` packages the shared collector `../../documentary_inventory_linux.sh`,
the schedule library and CLI from `../linux/`, the NSec8 `collect.sh`, the
configuration, keep.d entry, generated APK metadata and the maintainer
scripts. It writes `dist/documentary-inventory-agent-0.5.0.apk` and
`dist/documentary-inventory-agent-0.5.0.apk.sha256` (format
`<sha256> *<filename>`). The build is offline once the apk-tools binary is
available. Note: WSL does not see the Windows `V:` drive by default, so run the
build from a copy of the tree on a Linux filesystem and copy `dist/` back.

## Local install test

On a disposable NethSecurity 8 VM (never on a production host), as root:

```sh
apk add --allow-untrusted /path/to/documentary-inventory-agent-0.5.0.apk

apk info -a documentary-inventory-agent
ls -l /usr/local/lib/documentary-inventory/ \
      /usr/local/bin/documentary-inventory-schedule \
      /etc/documentary-inventory-agent.conf \
      /lib/upgrade/keep.d/documentary-inventory
cat /etc/crontabs/root
documentary-inventory-schedule show
documentary-inventory-schedule next

# Force one collection now (bypasses the schedule) and validate output:
/usr/local/lib/documentary-inventory/documentary_inventory_linux.sh \
    > /tmp/inv.json
python3 -m json.tool /tmp/inv.json >/dev/null && echo "snapshot valid"
```

Check that the cron entry is unique after reinstall/upgrade, and that
`ls /etc/crontabs/root` still shows mode 0600. To simulate a scheduled run,
remove the `.last_success` stamp or wait for the next occurrence.

## Production feed and signing

The built package is **unsigned**. `apk add --allow-untrusted <file>` works for
manual testing only. For production and for automatic reinstall after a major
upgrade (`ns-restore-extra-packages` runs plain `apk add` without
`--allow-untrusted`), the package must be published in an apk-tools 3 feed:

- generate the ADB index (`packages.adb`, e.g. with `apk mkndx`) in a directory
  containing the `.apk`,
- sign the index with the operator's key (`apk adbsign`) and install the
  matching public key in `/etc/apk/keys` (or configure the feed trust
  accordingly),
- add the feed URL to `/etc/apk/repositories.d/customfeeds.list` (already an
  APK conffile of `apk-openssl`, preserved by sysupgrade).

`make-feed.sh` (next section) automates signing/index generation for testing.

Without a trusted feed the manual install still works, but after a major
release upgrade the package will not be reinstalled automatically by
`ns-restore-extra-packages` and must be reinstalled manually with
`--allow-untrusted`.

## Signed feed build (make-feed.sh)

`make-feed.sh` creates a signed apk-tools 3 ADB feed from the built package.
The signing key is generated on first run with `openssl` and kept outside the
repository (default
`${XDG_CONFIG_HOME:-$HOME/.config}/documentary-inventory-feed`; override with
`DOC_INV_FEED_KEY_DIR`). Never commit the private key or copy it into the
feed directory.

Key type is selected with `DOC_INV_FEED_KEY_TYPE` (default `rsa`):

- `rsa`: RSA-3072 key; private `<KEY_NAME>.rsa`, public `<KEY_NAME>.pem`,
  output directory `dist/feed/`.
- `ecdsa`: ECDSA P-256 (`prime256v1`, OpenWrt-style) key; private
  `<KEY_NAME>-ecdsa.key`, public `<KEY_NAME>-ecdsa.pem`, output directory
  `dist/feed-ecdsa/`.

`<KEY_NAME>` is `documentary-inventory-feed` unless `DOC_INV_FEED_KEY_NAME`
is set. `FEED_DIR` overrides the output directory. The separate ECDSA names
and directory keep an existing RSA feed untouched. Development test feeds
live in `dist/feed/` (RSA) and `dist/feed-ecdsa/` (ECDSA); their private keys
are kept outside the repository.

```sh
# RSA feed (default) -> dist/feed/
APK_BIN=/path/to/apktools/sbin/apk.static \
DOC_INV_FEED_KEY_DIR=/path/to/private-keys \
    ./make-feed.sh

# ECDSA P-256 feed -> dist/feed-ecdsa/
DOC_INV_FEED_KEY_TYPE=ecdsa \
APK_BIN=/path/to/apktools/sbin/apk.static \
DOC_INV_FEED_KEY_DIR=/path/to/private-keys \
    ./make-feed.sh
```

Outputs in the selected feed directory:

- `documentary-inventory-agent-0.5.0.apk` - package with an ADB SHA-512
  signature block added by `adbsign`.
- `packages.adb` - signed ADB v3 index (schema `indx`, description,
  packages with name/version/hashes/arch).
- RSA: `documentary-inventory-feed.pem`; ECDSA:
  `documentary-inventory-feed-ecdsa.pem` - PEM public key
  (SubjectPublicKeyInfo) to install in `/etc/apk/keys/`.

Signature format (apk-tools 3 ADB, both key types): signature block
`sig v00 h04` = version 0, SHA-512 hash, 16-byte public key identity followed
by the signature. RSA-3072 produces a 384-byte signature; ECDSA P-256
produces a DER-encoded ECDSA signature (~70-72 bytes). NethSecurity 8 stock
keys (`openwrt-25.12.pem`, `public-key.pem`) are ECDSA P-256, and the same
apk-tools 3 parser on NethSecurity 3.0.5 accepts both key types.

Commands used by the script:

```sh
# key generation (rsa or ecdsa)
openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:3072 -out KEY
openssl genpkey -algorithm EC -pkeyopt ec_paramgen_curve:P-256 -out KEY
openssl pkey -in KEY -pubout -out PUBLIC.pem
# signing and verification (both key types)
apk --allow-untrusted --sign-key KEY adbsign PKG.apk
apk --allow-untrusted --sign-key KEY mkndx -d DESCRIPTION \
    -o packages.adb PKG.apk
apk --keys-dir KEYS_DIR verify FILE
```

`--allow-untrusted` is needed on `adbsign`/`mkndx` so apk can read the
unsigned input; `--sign-key` adds the new signature. The script finishes by
verifying package and index with `apk --keys-dir` (fails on error).

Using a feed on a NethSecurity 8 device:

1. Copy the feed public key (`dist/feed/documentary-inventory-feed.pem` or
   `dist/feed-ecdsa/documentary-inventory-feed-ecdsa.pem`) into
   `/etc/apk/keys/`. APKv3 verifies signatures by public key identity, not
   by filename, so any non-hidden `*.pem` filename works. Existing
   NethSecurity keys are named `openwrt-25.12.pem` and `public-key.pem`;
   keys are loaded from `/etc/apk/keys` and `/lib/apk/keys`.
2. Add the feed index URL to `/etc/apk/repositories.d/customfeeds.list`, for
   example `http://<feed-host>/nsec8/packages.adb`. A local absolute path or
   `file://` URL is also accepted by apk.
3. Run `apk update` then `apk add documentary-inventory-agent` (without
   `--allow-untrusted`).

With the feed URL in `customfeeds.list` and the public key installed,
`ns-restore-extra-packages` (`apk update; apk add <pkg>`) can reinstall the
package automatically after a major release upgrade.

Local verification in a test root: copy the feed directory into the root (for
example as `/feed`), copy its public key into `etc/apk/keys/`, set
`etc/apk/repositories` to `/feed/packages.adb`, then run `apk update` and
`apk add documentary-inventory-agent` without `--allow-untrusted`.

## Installer (install-documentary-inventory-agent.sh)

`install-documentary-inventory-agent.sh` (version `0.1.0`) installs the
package on NethSecurity 8 from the signed feed and configures the device so
the install survives major upgrades. It is POSIX `sh` / BusyBox ash
compatible (no GNU-only tools) and must be run as root on the firewall.

Feed mode:

1. downloads the feed public key (PEM) from `--key-url` or from the feed URL
   directory with the default name `documentary-inventory-feed-ecdsa.pem`,
   validates it contains `BEGIN PUBLIC KEY`, backs up a different existing
   `/etc/apk/keys/<key-name>` to `/etc/<key-name>.bak-<YYYYMMDD-HHMMSS>` and
   installs it with mode 0644,
2. appends the key path to `/etc/sysupgrade.conf` (backing it up to
   `/etc/sysupgrade.conf.bak-<YYYYMMDD-HHMMSS>` before changing it),
3. backs up `/etc/apk/repositories.d/customfeeds.list` once to
   `<file>.bak-<YYYYMMDD-HHMMSS>`, keeps comments and other feeds, removes
   previous documentary-inventory feed lines ending in `packages.adb` or
   `feed-ecdsa`, appends the new feed URL atomically and leaves the file
   unchanged if the same URL is already present,
4. runs `apk update` and `apk add documentary-inventory-agent`,
5. verifies the package, `/usr/local/lib/documentary-inventory/collect.sh`,
   `/etc/documentary-inventory-agent.conf` and the cron block in
   `/etc/crontabs/root`, then prints the schedule CLI summary
   (`documentary-inventory-schedule show`).

Options:

- `--feed-url URL`: signed feed index URL ending in `packages.adb`
  (env `DOC_INV_FEED_URL`); required unless `--offline`.
- `--key-url URL`: public key PEM URL (env `DOC_INV_FEED_KEY_URL`);
  default is the feed URL directory plus
  `/documentary-inventory-feed-ecdsa.pem`.
- `--key-file PATH`: use a local PEM public key instead of downloading it.
- `--key-name NAME`: key file name in `/etc/apk/keys` (default
  `documentary-inventory-feed-ecdsa.pem`, must end in `.pem`, no slashes).
- `--offline PATH`: install a local `.apk` with
  `apk add --allow-untrusted PATH`; no feed configuration. With
  `--key-file` the key is installed and added to `/etc/sysupgrade.conf`
  unless `--no-sysupgrade`.
- `--no-sysupgrade`: do not add the key path to `/etc/sysupgrade.conf`.
- `--dry-run`: print the resolved actions and commands without changing
  anything.
- `-h`, `--help`: show the help text.
- `--version`: show the script version.

Feed mode example (the key URL is derived from the feed URL directory):

```sh
sudo sh install-documentary-inventory-agent.sh \
    --feed-url <feed-packages-adb-url>
```

Explicit key URL or local key file, and offline install:

```sh
sudo sh install-documentary-inventory-agent.sh \
    --feed-url <feed-packages-adb-url> \
    --key-url <feed-public-key-url>

sudo sh install-documentary-inventory-agent.sh \
    --feed-url <feed-packages-adb-url> \
    --key-file /path/to/<feed-public-key>.pem

sudo sh install-documentary-inventory-agent.sh \
    --offline /path/to/documentary-inventory-agent-<version>.apk
```

Use `--dry-run` first to preview backups and commands. The script exits
non-zero on failure, never uses `rm -rf` and cleans temporary files with
`rm -f`.

## Uninstall

```sh
apk del documentary-inventory-agent
```

The pre-deinstall/post-deinstall script removes the cron block and restarts
cron; it never deletes configuration or data. apk-tools keeps a modified
`/etc/documentary-inventory-agent.conf` (`/etc` is a protected path), while an
unmodified shipped config is removed by `apk del` with the package files.
Snapshots under `/mnt/data/documentary-inventory` are always kept; remove
leftovers manually with `find <dir> -depth -delete` if no longer needed.

## BusyBox / NethSecurity compatibility notes

Verified read-only on NethSecurity 8.8.0 and 8.9.0:

- `apk-tools 3.0.5` (x86_64), packages are ADB v3 (`ADBd` magic), arch
  `noarch` is supported.
- `/var` is a symlink to tmpfs `/tmp`; `/mnt/data` is ext4.
- BusyBox `crond` is managed by `/etc/init.d/cron` (procd), crontab
  `/etc/crontabs/root` mode 0600.
- `date` on a standard NethSecurity install is GNU coreutils
  (`coreutils-date`), and BusyBox `date -d` also accepts both
  `YYYY-MM-DD HH:MM:SS` and `@epoch`, so `schedule.sh` works either way.
- `install`, `stat`, `hostname`, `od` are missing on NethSecurity:
  `collect.sh` uses `mkdir`/`chmod`/`uname -n`, the CLI uses `cp`/`chmod`, and
  the APK scripts only use BusyBox applets available there (`awk`, `mkdir`,
  `chmod`, `mv`, `rm`, `printf`, `cat`).
- BusyBox `df` does not support `-x`; `documentary_inventory_linux.sh` falls
  back to `df -PkT` (which supplies the fstype column) before the plain
  `df -Pk` fallback.
- The collector runs read-only and prints JSON on stdout; `collect.sh`
  validates the `documentary-direct-collection-1` schema before atomically
  replacing the snapshot.
