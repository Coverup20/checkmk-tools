# Documentary Inventory Agent - Linux Packaging

Build scripts and package metadata for the Linux documentary inventory agent
stack. The same payload is assembled into a Debian package (`.deb`) and an RPM
package (`.rpm`).

## Package overview

| Field | Value |
| --- | --- |
| Package name | `documentary-inventory-agent` |
| Version | `0.3.0` |
| Architecture | `all` (Debian) / `noarch` (RPM) |
| License | `GPL-2.0-only` |
| Checkmk agent package | `Recommends: check-mk-agent` |

The Checkmk agent package is a recommendation rather than a hard dependency, so
the package can be installed before or without it. The agent plugins are picked
up by the Checkmk Linux agent on its next poll.

## Shared schedule configuration

`/etc/documentary-inventory-agent.conf` controls when the inventory plugins and
the local collector run. It is a `key=value` file with English comments; inline
comments after `#` are accepted by the parser.

```ini
# Documentary inventory schedule (monthly recurrence)
SCHEDULE_DAY=2          # 1-31 (clamped to last day of shorter months)
SCHEDULE_TIME=06:00     # HH:MM local time
SCHEDULE_MONTHS=1       # every N months (1-12)
SCHEDULE_ANCHOR=        # YYYY-MM anchor month; empty = every month
COLLECT_ENABLED=1       # local collector JSON snapshot enable
HOSTNAME_OVERRIDE=
```

- `SCHEDULE_DAY` (1-31): day of month, clamped to the last day of shorter
  months (for example 31 becomes 30 in April and 28/29 in February).
- `SCHEDULE_TIME` (`HH:MM`, 00:00-23:59): local time of the occurrence.
- `SCHEDULE_MONTHS` (1-12, default 1): repeat every N months.
- `SCHEDULE_ANCHOR` (`YYYY-MM` or empty): anchor month of the recurrence cycle.
  Occurrences fall in the anchor month plus `k * SCHEDULE_MONTHS` months for any
  integer `k`. When empty every month is an occurrence month.
- `COLLECT_ENABLED` (`1`/`0`): enable the local JSON snapshot collector.
- `HOSTNAME_OVERRIDE`: optional hostname used for the snapshot filename and
  JSON hostname.

When the schedule is missing or invalid (day outside 1-31, bad time, months
outside 1-12, malformed anchor), the agent plugins fall back to the collection
intervals in `/etc/check_mk/documentary_services.cfg` and
`/etc/check_mk/mk_inventory.cfg`; the local collector falls back to a 30-day
interval.

The previous `/etc/default/documentary-inventory-collect` file is no longer
shipped. If it still exists on an upgraded host and the new configuration file
is absent, the collector reads `ENABLED` and `HOSTNAME_OVERRIDE` from it as a
fallback. When the new configuration file exists it is authoritative.

Administrative CLI (installed at `/usr/local/bin/documentary-inventory-schedule`):

```bash
sudo documentary-inventory-schedule show
sudo documentary-inventory-schedule validate
sudo documentary-inventory-schedule next
sudo documentary-inventory-schedule set --day 31 --time 04:30 \
    --months 2 --anchor 2026-01
sudo documentary-inventory-schedule set --clear-anchor
```

`set` updates only the schedule keys and preserves the other keys and comments.
All values are validated before writing.

## Package contents

- `/usr/lib/check_mk_agent/plugins/documentary_services` (mode 0755)
  - Source: `documentary_services_linux.sh`
  - Checkmk agent plugin collecting systemd service state. When the schedule
    is valid, a new collection runs only once per scheduled occurrence and the
    cached output is printed in between.
- `/usr/lib/check_mk_agent/plugins/mk_inventory` (mode 0755)
  - Source: `payload/mk_inventory`, derived from the official
    `mk_inventory.linux` (Checkmk 2.5.0p24, GPL header retained) and modified
    for scheduled collection.
  - With a valid schedule, sections are emitted only once per scheduled
    occurrence; `persist()` hints cover one day after the next occurrence.
- `/etc/check_mk/documentary_services.cfg` (mode 0644)
  - Source: `config/documentary_services.cfg`
  - Fallback `DOCUMENTARY_SERVICES_INTERVAL=2592000` (30 days).
- `/etc/check_mk/mk_inventory.cfg` (mode 0644)
  - Source: `config/mk_inventory.cfg`
  - Fallback `INVENTORY_INTERVAL=2592000` (30 days).
- `/etc/documentary-inventory-agent.conf` (mode 0644)
  - Source: `config/documentary-inventory-agent.conf`
  - Shared schedule configuration (day, time, months, anchor, collector and
    hostname settings).
- `/usr/local/lib/documentary-inventory/documentary_inventory_linux.sh`
  (mode 0755)
  - Source: `documentary_inventory_linux.sh`
  - Standalone JSON collector (`documentary-direct-collection-1`).
- `/usr/local/lib/documentary-inventory/collect.sh` (mode 0755)
  - Source: `collector/collect.sh`
  - Service wrapper writing the atomic local JSON snapshot. Exits silently when
    `COLLECT_ENABLED=0` or when the latest scheduled occurrence has already been
    collected (`.last_success` stamp), then updates the stamp on success.
- `/usr/local/lib/documentary-inventory/schedule.sh` (mode 0755)
  - Source: `lib/schedule.sh`
  - POSIX sh schedule parser, validator and occurrence calculator shared by
    the collector, the plugins and the CLI.
- `/usr/local/bin/documentary-inventory-schedule` (mode 0755)
  - Source: `bin/documentary-inventory-schedule`
  - Administrative CLI to show, validate and update the schedule config.
- `documentary-inventory-collect.service` (mode 0644)
  - Source: `systemd/documentary-inventory-collect.service`
  - Runs the standalone collector wrapper as a oneshot unit.
- `documentary-inventory-collect.timer` (mode 0644)
  - Source: `systemd/documentary-inventory-collect.timer`
  - Schedule poll every minute (`OnCalendar=minutely`, `AccuracySec=1m`,
    `Persistent=true`); `collect.sh` decides whether the configured schedule is
    due.

The systemd unit directory is `/lib/systemd/system` on Debian/Ubuntu and
`%{_unitdir}` (by default `/usr/lib/systemd/system`) on RPM packages.

Config files are registered as Debian conffiles (`debian/conffiles`) and as
`%config(noreplace)` in the RPM spec, so local edits survive package upgrades.

The maintainer scripts create these runtime directories if missing:

- `/var/lib/check_mk_agent/documentary_services` - cache for the
  `documentary_services` agent plugin.
- `/var/lib/documentary-inventory` - destination directory for snapshots named
  `<hostname>.json` (mode 0640, written atomically) and the `.last_success`
  stamp.

## Build

Build requirements:

- Debian/Ubuntu: `dpkg-deb` (from the `dpkg` package).
- RPM-based distributions or build hosts with RPM tooling: `rpmbuild` (from the
  `rpm-build` or `rpm` package).

Run from this directory:

```bash
cd script-checkmk/full/packaging/linux
./build.sh
```

Targets:

```bash
./build.sh deb   # build only the .deb
./build.sh rpm   # build only the .rpm
./build.sh all   # build both when the required tools are available (default)
```

Outputs are written to `dist/`:

- `dist/documentary-inventory-agent_0.3.0_all.deb`
- `dist/documentary-inventory-agent-0.3.0-1.noarch.rpm`

`build.sh` validates that the `Version` fields in `debian/control` and
`documentary-inventory-agent.spec` match its `VERSION` constant, and that the
upstream `../../mk_inventory.linux.localtmp` reference still matches the
expected size and md5 checksum. The packaged plugin is the patched copy in
`payload/mk_inventory`. If a requested build tool is missing, the script
reports `SKIP` for that format and exits non-zero after building any available
format.

## Install from repository

`install-documentary-inventory-agent.sh` downloads the package matching the
local distribution from a repository base URL (the directory serving the
contents of `dist/`), verifies its `.sha256` sidecar when available, installs
it, writes the schedule configuration and enables/restarts the timer.

The repository URL must be provided by the operator; no URL is hardcoded:

```bash
sudo sh install-documentary-inventory-agent.sh \
    --repo-base-url https://<repo-base-url>/dist \
    --day 2 --time 06:00 --months 1 --anchor 2026-12
```

The script detects the distribution family from `/etc/os-release`:

- Debian family (`debian`, `ubuntu`): downloads
  `documentary-inventory-agent_0.3.0_all.deb` and installs it with
  `dpkg --force-confdef --force-confold -i`.
- RHEL family (`rhel`, `centos`, `rocky`, `almalinux`, `fedora`): downloads
  `documentary-inventory-agent-0.3.0-1.noarch.rpm` and installs it with
  `rpm -Uvh`.

Options:

| Option | Description |
| --- | --- |
| `--repo-base-url URL` | Required. Base URL serving the package files. |
| `--day N` | Day of month 1-31 (default `2`). |
| `--time HH:MM` | Local time (default `06:00`). |
| `--months N` | Repeat every N months 1-12 (default `1`). |
| `--anchor YYYY-MM` | Anchor month (default current; empty = every month). |
| `--deb-url URL` / `--rpm-url URL` | Override the computed package URL. |
| `--dry-run` | Show the resolved plan and commands without changing anything. |
| `--yes` | Skip the confirmation prompt. |

Example checksum sidecar through the same URL as `<file>.sha256`:

```bash
cd dist
sha256sum documentary-inventory-agent_0.3.0_all.deb \
    > documentary-inventory-agent_0.3.0_all.deb.sha256
```

If the `.sha256` file cannot be downloaded the installer prints a warning and
continues; if it is present and the digest does not match, installation is
aborted. The script requires root for a real run (`--dry-run` works as a normal
user). After installation it updates `/etc/documentary-inventory-agent.conf`
(preserving other keys), runs `systemctl daemon-reload` and enables/restarts
`documentary-inventory-collect.timer`, then prints the timer status and the
next scheduled occurrence.

## Install with the package manager

### Install on Debian / Ubuntu

```bash
sudo dpkg -i dist/documentary-inventory-agent_0.3.0_all.deb
# Only if dpkg reports unmet dependencies:
sudo apt-get -f install
```

### Install on RPM

```bash
sudo rpm -Uvh dist/documentary-inventory-agent-0.3.0-1.noarch.rpm
# or:
sudo dnf install ./dist/documentary-inventory-agent-0.3.0-1.noarch.rpm
```

The systemd timer is enabled on first install when systemd is running. The
collector only writes a local JSON file under `/var/lib/documentary-inventory/`
and performs no network access. To disable the collector while leaving the
timer in place, set `COLLECT_ENABLED=0` in
`/etc/documentary-inventory-agent.conf`:

```bash
sudo sed -i 's/^COLLECT_ENABLED=.*/COLLECT_ENABLED=0/' \
    /etc/documentary-inventory-agent.conf
```

## Verify

```bash
# Package files
dpkg -L documentary-inventory-agent       # Debian/Ubuntu
rpm -ql documentary-inventory-agent       # RPM

# Schedule configuration and occurrences
sudo documentary-inventory-schedule show
sudo documentary-inventory-schedule validate
sudo documentary-inventory-schedule next

# Plugin and config permissions
ls -l /usr/lib/check_mk_agent/plugins/documentary_services \
      /usr/lib/check_mk_agent/plugins/mk_inventory \
      /usr/local/lib/documentary-inventory/documentary_inventory_linux.sh \
      /usr/local/lib/documentary-inventory/collect.sh \
      /usr/local/lib/documentary-inventory/schedule.sh \
      /usr/local/bin/documentary-inventory-schedule \
      /etc/documentary-inventory-agent.conf \
      /etc/check_mk/documentary_services.cfg \
      /etc/check_mk/mk_inventory.cfg

# Timer and local snapshot (run the service once to test immediately)
systemctl status documentary-inventory-collect.timer
systemctl list-timers --all | grep documentary-inventory
sudo systemctl start documentary-inventory-collect.service
ls -la /var/lib/documentary-inventory/
python3 -m json.tool \
    "/var/lib/documentary-inventory/$(hostname).json" >/dev/null \
    && echo "snapshot valid"

# Checkmk agent output
check_mk_agent | grep -A 5 '^<<<documentary_services'
check_mk_agent | grep '^<<<lnx_'
```

The Checkmk agent runs its plugins on every poll; no agent service restart is
required after installation. If the schedule or a plugin interval is changed
and an immediate recollection is needed, clear the cache/state files:

```bash
sudo find /var/lib/check_mk_agent/documentary_services -type f -delete
sudo rm -f /var/lib/documentary-inventory/.last_success
```

To stop and disable the timer without removing the package:

```bash
sudo systemctl disable --now documentary-inventory-collect.timer
```

## Uninstall

### Uninstall on Debian / Ubuntu

```bash
sudo dpkg -r documentary-inventory-agent
# Or remove including conffiles:
sudo dpkg -P documentary-inventory-agent
```

### Uninstall on RPM

```bash
sudo rpm -e documentary-inventory-agent
# or:
sudo dnf remove documentary-inventory-agent
```

Maintainer scripts disable and stop the timer on removal. Runtime state under
`/var/lib/check_mk_agent/documentary_services` and local snapshots under
`/var/lib/documentary-inventory` are intentionally left in place; remove them
manually if the data is no longer needed.
