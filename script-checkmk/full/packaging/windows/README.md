# Checkmk Windows inventory deployment (native executables)

This directory contains the Windows payload for the documentary inventory
feature. The installed payload is made of native `.exe` files only: no `.ps1`
or `.bat` scripts are copied to the monitored host, so endpoint security
products do not intercept script execution.

## Contents

- `documentary_services.cs` / `documentary_services.exe`: Checkmk agent plugin
  emitting the `<<<documentary_services:sep(124)>>>` section (Windows
  services, monthly schedule or 30-day interval cache).
- `mk_inventory.cs` / `mk_inventory.exe`: native C# equivalent of the official
  Checkmk 2.5.0p24 `mk_inventory.ps1` hardware/software inventory plugin,
  with the same monthly schedule support.
- `mk_inventory.ps1`: upstream Checkmk plugin kept as reference for
  validation; not embedded nor installed by the deployer.
- `deploy_inventory.cs` / `deploy_inventory.exe`: WinForms GUI installer
  (`admin.manifest`, `requireAdministrator`) with `documentary_services.exe`
  and `mk_inventory.exe` embedded as resources.
- `admin.manifest`: Win32 manifest requesting administrator privileges.

## Shared schedule configuration

Both agent plugins read `documentary_inventory_schedule.json` from
`%MK_CONFDIR%` (environment variable, falling back to
`C:\ProgramData\checkmk\agent\config`). Format:

```json
{"day": 2, "time": "06:00", "months": 1, "anchor": "2026-12"}
```

- `day`: day of the month, 1-31. If the day exceeds the length of an
  occurrence month, the last day of that month is used (for example day 31
  fires on Feb 28/29 and on Apr 30).
- `time`: local time `HH:MM` (24h).
- `months` (optional, default `1`): periodicity, every N months, 1-12.
- `anchor` (optional, `YYYY-MM`): year-month of the first cycle. Occurrences
  happen in anchor month + k*N months for any integer k, on `day` clamped to
  the month length, at `time`. When `anchor` is missing, the schedule repeats
  every month (backward compatible with old `{"day", "time"}` files; missing
  `months` means 1). Old files with days 1-28 behave exactly as before.

Semantics when the file is present and valid:

- Occurrences are computed as described above. The most recent local
  occurrence at or before now is the "current" occurrence; the next
  occurrence is the first one strictly after now. A collection is due at the
  first agent poll at or after the current occurrence unless a successful
  collection already happened since then (last collection timestamp >=
  occurrence).
- `documentary_services.exe` stores the epoch of the last successful
  collection in `documentary_services.last` and the output in
  `documentary_services.txt` (same files and format as before). When not due,
  the cached output is printed unchanged.
- `mk_inventory.exe` uses the existing `mk_inventory.<REMOTE_HOST or local>`
  timestamp file: its last-write time is the last collection time and is
  compared with the occurrence. When not due, it exits silently with no
  output.
- Section headers use `persist(<epoch of next occurrence + 1 day>)`, capped
  at now + 400 days, so Checkmk keeps the persisted inventory sections until
  after the next collection even with long periodicities (up to 12 months).
- If the schedule file is missing or invalid (day outside 1-31, months outside
  1-12, malformed anchor, bad time, malformed JSON), both plugins fall back to
  the previous interval behavior: `delay` from `mk_inventory_cfg.json` for
  `mk_inventory.exe`, `DOCUMENTARY_SERVICES_INTERVAL` (default `2592000`) for
  `documentary_services.exe`.
- On first install with a schedule and no state file, the first agent poll
  collects immediately, because no collection has happened since the latest
  occurrence.

## `mk_inventory.exe`

Native rewrite of the official `mk_inventory.ps1` (Checkmk 2.5.0p24). It
produces the same agent sections and formats:

- `win_cpuinfo`, `win_os`, `win_bios`, `win_system`, `win_computersystem`,
  `win_computersystemproduct`, `win_disks`, `win_video`
- `win_networkadapter` (including the `Parameters:` line from
  `MSFT_NetIPAddress`)
- `win_ip_r`
- `win_wmi_software` (Windows Installer products, `sep(31)`)
- `win_wmi_updates` (hotfixes)
- `win_reg_uninstall` (Uninstall registry keys, `sep(0)`)
- `win_exefiles` (configured `exePaths`, `sep(124)`)

Without a schedule config each section header carries
`persist(<epoch + delay + 300>)`; with the schedule config it carries
`persist(<next occurrence + 1 day>)` (capped at 400 days). The section header
timestamps are the only difference from the original script within the same
second-level clock, because the epoch reflects the run time.

Configuration and environment variables match the upstream plugin:

- `%MK_CONFDIR%\mk_inventory_cfg.json` keys: `delay` (default `14400`),
  `exePaths` (default `[]`), `regPaths` (default:
  `Software\Microsoft\Windows\CurrentVersion\Uninstall` and
  `Software\Wow6432Node\Microsoft\Windows\CurrentVersion\Uninstall`).
- `%MK_STATEDIR%` (falls back to `%MK_CONFDIR%`): throttle timestamp
  `mk_inventory.<REMOTE_HOST or local>`; without a schedule config the plugin
  exits silently without output while the timestamp is younger than `delay`
  seconds. With a schedule config it exits silently while the timestamp is
  at or after the most recent occurrence of (day, time).
- `%MK_CONFDIR%\documentary_inventory_schedule.json`: optional monthly
  schedule (see "Shared schedule configuration").
- `REMOTE_HOST`: timestamp suffix, `local` when unset.
- Always exits with code `0`.

Local validation (same PC, same temp `MK_CONFDIR` with `delay: 2592000`,
separate temp `MK_STATEDIR`): 573 lines, 14 sections, 48259 bytes; the output
is byte-identical to `mk_inventory.ps1` after normalizing the `persist()`
epoch. A second run with fresh timestamp returns 0 bytes. With `exePaths`
pointing at a folder, `win_exefiles` rows also match the script exactly.

Local schedule validation (temp `MK_CONFDIR`/`MK_STATEDIR`, schedule day/time
two hours in the past, no state file): first run collects 14 sections with
`persist()` exactly next occurrence + 1 day; second run returns 0 bytes;
setting the timestamp file 40 days back makes the next run collect again.
A schedule whose day is later today (most recent occurrence in the previous
month) also collects once and then stays quiet. Day 31 clamps to the last day
of shorter months (Nov 30 / Apr 30 / Feb 28-29). Periodicity/anchor schedules
(for example `{"day": 1, "time": "00:00", "months": 2, "anchor": "2026-01"}`
gives occurrences Jan 1, Mar 1, May 1, ...) are handled the same way, and the
`persist()` epoch covers the real next occurrence (up to 12 months ahead).
Invalid schedules (for example `{"day": 32, ...}` or `months` outside 1-12)
fall back to the `delay` interval; old files without `months`/`anchor` behave
as monthly schedules.

## `documentary_services.exe`

Emits `<<<documentary_services:sep(124)>>>` followed by one line per Windows
service. State files in `%MK_STATEDIR%` (fallback `%MK_CONFDIR%`, then
`C:\ProgramData\checkmk\agent\state`): `documentary_services.txt` (cached
output) and `documentary_services.last` (epoch of the last successful
collection).

- Without a schedule config: cache is reused while
  `now - last < DOCUMENTARY_SERVICES_INTERVAL` (default `2592000` seconds).
- With a valid schedule config: cache is reused while `last >= most recent
  occurrence`, otherwise services are collected again and the stamp updated.

Local schedule validation: with a schedule two hours in the past and no
state, the first run collected 332 services (333 lines); the second run
returned byte-identical cached output with the same stamp; a stamp 40 days
old triggered a new collection with the current epoch; the following run was
served from cache. Without schedule (interval 3600) and with an invalid
schedule the interval behavior and the cache were confirmed.

## `deploy_inventory.exe`

WinForms GUI installer (`/target:winexe`, `admin.manifest`
`requireAdministrator`, single file) with only the native resources
`documentary_services.exe` and `mk_inventory.exe` embedded.

Window title: "Documentary inventory agent setup". Controls:

- "Giorno del mese (clicca sul calendario):": month calendar
  (`MonthCalendar`, single selection, today button shown); the operator clicks
  the day (1-31). Default `2` of the current month (or the existing schedule
  day). If the stored day is greater than the length of the selected month,
  the initial calendar selection is clamped to the last day of that month;
  the schedule keeps the clicked day number. The click also selects the
  anchor month (`YYYY-MM`) written to the schedule.
- "Ora (HH:MM)": `DateTimePicker` time spinner, default `06:00`.
- "Periodicità (ogni N mesi)": `NumericUpDown` 1-12, default `1` (or the
  existing `months` value).
- Buttons: "Installa", "Stato", "Disinstalla".
- Read-only multiline log box (monospace).

On startup the form loads the current schedule file, if present, into the
calendar and time spinner. Every action appends timestamped lines to the log
box and to `%TEMP%\deploy_inventory.log` (truncated at window start). Success
and error dialogs are shown as message boxes; input is validated (day 1-31,
periodicity 1-12, time `^([01]\d|2[0-3]):[0-5]\d$`).

"Installa" (install / update):

1. Installs `documentary_services.exe` and `mk_inventory.exe` into
   `C:\ProgramData\checkmk\agent\plugins\`.
2. Renames legacy `documentary_services.ps1` and `mk_inventory.ps1` in the
   plugins directory to `.bak-YYYYMMDD-HHmmss-inventory-deploy` (never runs
   or deletes them). Existing `documentary_services.exe`, `mk_inventory.exe`,
   `mk_inventory_cfg.json` and the previous schedule file are copied to the
   same timestamped backup suffix before being replaced. If a backup name
   already exists (for example two operations in the same second), `-2`,
   `-3`, ... is appended to keep every backup unique instead of failing.
3. Writes `C:\ProgramData\checkmk\agent\config\mk_inventory_cfg.json` with
   this JSON structure (stored as a single line):

   ```json
   {
     "delay": 2592000,
     "exePaths": [],
     "regPaths": [
       "Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall",
       "Software\\Wow6432Node\\Microsoft\\Windows\\CurrentVersion\\Uninstall"
     ]
   }
   ```

4. Writes `C:\ProgramData\checkmk\agent\config\documentary_inventory_schedule.json`
   with the chosen day, time, periodicity and anchor month, for example
   `{"day": 31, "time": "04:30", "months": 2, "anchor": "2026-01"}`.
5. Renames spool files `900_inventory_spot_*.txt` to
   `.bak-YYYYMMDD-HHmmss-inventory-deploy` (unique `-2`, `-3`, ... fallback).

"Stato" (read-only, no message box, result in the log box): lists installed
plugins, configuration and schedule contents, legacy script presence, spool
files, and the SHA-256 of installed files compared with the embedded
resources. It does not modify the Checkmk agent tree.

"Disinstalla": moves `documentary_services.exe`, `mk_inventory.exe`,
`mk_inventory_cfg.json` and `documentary_inventory_schedule.json` to
`.bak-YYYYMMDD-HHmmss-inventory-removed` (unique `-2`, `-3`, ... fallback
when the name already exists). Configuration and schedule are preserved as
inactive dated backups. Legacy script backups and spool backups are left
untouched.

Installer file operations were validated locally with a temp-redirected
sandbox build (no real `ProgramData` writes): backups, installed hashes,
config/schedule contents, same-second backup collision fallback, status
output and uninstall moves all behaved as described.

## Build

Run from this directory. The C# compiler shipped with .NET Framework 4.x
supports C# 5 only; keep the sources C# 5 compatible.

```bash
CSC=/c/Windows/Microsoft.NET/Framework64/v4.0.30319/csc.exe
export MSYS2_ARG_CONV_EXCL='*'

"$CSC" /nologo /optimize+ /target:exe \
  /out:documentary_services.exe documentary_services.cs

"$CSC" /nologo /optimize+ /target:exe \
  /out:mk_inventory.exe /r:System.Management.dll mk_inventory.cs

"$CSC" /nologo /optimize+ /target:winexe \
  /out:deploy_inventory.exe \
  /win32manifest:admin.manifest \
  /r:System.Windows.Forms.dll /r:System.Drawing.dll \
  /resource:documentary_services.exe,documentary_services.exe \
  /resource:mk_inventory.exe,mk_inventory.exe deploy_inventory.cs
```

Build `documentary_services.exe` and `mk_inventory.exe` before
`deploy_inventory.exe`: the installer embeds the compiled executables.
`documentary_services.exe` and `mk_inventory.exe` are console-subsystem
agent plugins; `deploy_inventory.exe` is a Windows GUI subsystem executable
(subsystem 2).
