#!/usr/bin/env python3
#
# Copyright (C) 2026 Nethesis S.r.l.
# SPDX-License-Identifier: GPL-2.0-only
#

"""notify_autofix_nv7_services.py - CheckMK notification plugin: restart a
NethVoice NS7 service that check_nv7_services.py reports as down.

Receives a CheckMK notification for a service named `NV7.Service.<unit>`
(emitted by check_nv7_services.py on NethServer 7), tries to restart the
systemd unit up to AUTOFIX_ATTEMPTS times (default 3), and logs the outcome.
NEVER creates tickets (Ydea/Freshdesk).

DRY-RUN is the default (AUTOFIX_DRY_RUN=1): no command is executed and no SSH
connection is opened; the plugin only logs the planned attempts and result.

Environment (optional):
  AUTOFIX_DRY_RUN        1 (default) = only log what would be executed
  AUTOFIX_ATTEMPTS       max attempts (default 3)
  AUTOFIX_RETRY_DELAY    seconds between attempts (default 30; skipped in dry-run)
  AUTOFIX_SSH_USER       remote user for real execution (default root)
  AUTOFIX_LOG            log file (default $OMD_ROOT/var/log/autofix.log or /tmp/...)
  AUTOFIX_CONFIG         optional KEY=VALUE file to load defaults from
  AUTOFIX_STATES         states that trigger the fix (default CRITICAL,WARNING)
  AUTOFIX_DRY_RUN_SLEEP  set to 1 to also wait the delay in dry-run

Install:
  cp notify_autofix_nv7_services.py /omd/sites/monitoring/local/share/check_mk/notifications/notify_autofix_nv7_services
  chmod 755 /omd/sites/monitoring/local/share/check_mk/notifications/notify_autofix_nv7_services
  chown monitoring:monitoring /omd/sites/monitoring/local/share/check_mk/notifications/notify_autofix_nv7_services

Version: 1.0.0
"""

import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime

VERSION = "1.0.0"
DEFAULT_ATTEMPTS = 3
DEFAULT_RETRY_DELAY = 30
SERVICE_RE = re.compile(r"^NV7\.Service\.([A-Za-z0-9_.-]+)$")


def _now_iso():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def env_bool(name, default):
    v = os.environ.get(name)
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def load_config_file():
    path = os.environ.get("AUTOFIX_CONFIG")
    if not path or not os.path.isfile(path):
        return
    try:
        with open(path, "r") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())
    except OSError:
        pass


def log_path():
    path = os.environ.get("AUTOFIX_LOG")
    if path:
        return path
    omd = os.environ.get("OMD_ROOT")
    if omd:
        return os.path.join(omd, "var", "log", "autofix.log")
    return "/tmp/checkmk-autofix.log"


def log(line):
    text = "%s autofix-nv7-services %s" % (_now_iso(), line)
    try:
        path = log_path()
        parent = os.path.dirname(path)
        if parent and not os.path.isdir(parent):
            os.makedirs(parent)
        with open(path, "a") as fh:
            fh.write(text + "\n")
    except Exception:
        pass
    print(text)


def remote_command(addr, cmd):
    user = os.environ.get("AUTOFIX_SSH_USER", "root")
    return [
        "ssh",
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=10",
        "%s@%s" % (user, addr),
        cmd,
    ]


def run_attempt(addr, command, dry_run):
    """Run one restart attempt. Returns (ok, detail)."""
    if dry_run:
        return False, "would run on %s: %s" % (addr, command)
    try:
        proc = subprocess.run(
            remote_command(addr, command),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            timeout=30,
        )
        rc = proc.returncode
        out = (proc.stdout or "") + (proc.stderr or "")
    except subprocess.TimeoutExpired:
        rc, out = 124, "timeout"
    except Exception as exc:
        rc, out = 1, str(exc)
    return rc == 0, "%s -> rc=%d %s" % (command, rc, out.strip()[:120])


def normalize_state(raw):
    s = (raw or "").strip().upper()
    return {"1": "WARNING", "2": "CRITICAL", "3": "UNKNOWN"}.get(s, s)


def main():
    load_config_file()

    what = os.environ.get("NOTIFY_WHAT", "SERVICE").upper()
    notif_type = (os.environ.get("NOTIFY_NOTIFICATIONTYPE", "") or "").upper()
    host = os.environ.get("NOTIFY_HOSTNAME", "")
    addr = os.environ.get("NOTIFY_HOSTADDRESS", "") or host
    service = os.environ.get("NOTIFY_SERVICEDESC", "")
    state = normalize_state(os.environ.get("NOTIFY_SERVICESTATE", ""))
    output = (os.environ.get("NOTIFY_SERVICEOUTPUT", "") or "")[:200]

    dry_run = env_bool("AUTOFIX_DRY_RUN", True)
    attempts = int(os.environ.get("AUTOFIX_ATTEMPTS", DEFAULT_ATTEMPTS) or DEFAULT_ATTEMPTS)
    delay = int(os.environ.get("AUTOFIX_RETRY_DELAY", DEFAULT_RETRY_DELAY) or DEFAULT_RETRY_DELAY)
    trigger_states = set(
        s.strip().upper() for s in
        os.environ.get("AUTOFIX_STATES", "CRITICAL,WARNING").split(",")
    )
    dry_run_sleep = env_bool("AUTOFIX_DRY_RUN_SLEEP", False)

    if what not in ("SERVICE", "HOST") or notif_type != "PROBLEM":
        return 0
    if state not in trigger_states:
        return 0
    m = SERVICE_RE.match(service or "")
    if not m:
        return 0

    unit = m.group(1)
    command = "systemctl restart %s" % unit
    mode = "DRY-RUN" if dry_run else "APPLY"
    log("START mode=%s host=%s addr=%s unit=%s state=%s attempts=%d delay=%ds output=%r" % (
        mode, host, addr, unit, state, attempts, delay, output))

    success = False
    last_detail = ""
    for attempt in range(1, attempts + 1):
        ok, detail = run_attempt(addr, command, dry_run)
        last_detail = detail
        log("ATTEMPT %d/%d mode=%s host=%s unit=%s %s" % (
            attempt, attempts, mode, host, unit, detail))
        if ok:
            success = True
            break
        if attempt < attempts:
            if dry_run:
                if dry_run_sleep:
                    time.sleep(delay)
            else:
                time.sleep(delay)

    if dry_run:
        outcome = "DRY-RUN"
    elif success:
        outcome = "FIXED"
    else:
        outcome = "FAILED"
    log("RESULT mode=%s outcome=%s host=%s unit=%s attempts=%d detail=%s" % (
        mode, outcome, host, unit, attempts, last_detail[:200]))
    return 0


def self_test():
    failures = 0
    m = SERVICE_RE.match("NV7.Service.asterisk")
    if m and m.group(1) == "asterisk":
        print("PASS match NV7.Service.asterisk")
    else:
        print("FAIL match NV7.Service.asterisk")
        failures += 1
    if SERVICE_RE.match("Mail.Flow") is None:
        print("PASS ignore non NV7 service")
    else:
        print("FAIL non NV7 service matched")
        failures += 1

    tmp = tempfile.NamedTemporaryFile(suffix=".log", delete=False)
    tmp_path = tmp.name
    tmp.close()
    saved = dict(os.environ)
    try:
        os.environ.update({
            "NOTIFY_WHAT": "SERVICE",
            "NOTIFY_NOTIFICATIONTYPE": "PROBLEM",
            "NOTIFY_HOSTNAME": "mail",
            "NOTIFY_HOSTADDRESS": "93.184.216.1",
            "NOTIFY_SERVICEDESC": "NV7.Service.asterisk",
            "NOTIFY_SERVICESTATE": "CRITICAL",
            "NOTIFY_SERVICEOUTPUT": "not running",
            "AUTOFIX_DRY_RUN": "1",
            "AUTOFIX_ATTEMPTS": "3",
            "AUTOFIX_RETRY_DELAY": "0",
            "AUTOFIX_LOG": tmp_path,
        })
        main()
        content = open(tmp_path).read()
        if content.count("ATTEMPT ") == 3 and "outcome=DRY-RUN" in content:
            print("PASS dry-run 3 attempts logged")
        else:
            print("FAIL dry-run log: %r" % content[:300])
            failures += 1
        if "would run on 93.184.216.1: systemctl restart asterisk" in content:
            print("PASS dry-run plan content")
        else:
            print("FAIL dry-run plan content")
            failures += 1
    finally:
        os.environ.clear()
        os.environ.update(saved)
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
    return 1 if failures else 0


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        sys.exit(self_test())
    sys.exit(main())
