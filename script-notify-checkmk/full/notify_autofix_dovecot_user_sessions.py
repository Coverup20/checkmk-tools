#!/usr/bin/env python3
#
# Copyright (C) 2026 Nethesis S.r.l.
# SPDX-License-Identifier: GPL-2.0-only
#

"""notify_autofix_dovecot_user_sessions.py - CheckMK notification autofix for
check_dovecot_user_sessions (Dovecot-User-sessions.webtop.<user> / .client.<user>@<ip>)

When a user reaches mail_max_userip_connections for a given IP (common cause
of generic WebTop login failures; WebTop account sharing makes the aggregate
per-user count misleading), this notification plugin frees the sessions with
`doveadm kick <user> <ip>` for direct client IPs or `doveadm kick <user>`
(all sessions, no IP) for WebTop sessions (WebTop connects from 127.0.0.1),
up to AUTOFIX_ATTEMPTS times
(default 3) with AUTOFIX_RETRY_DELAY (30s) between attempts.

Real mode also opens a Ydea ticket with private notes: first note says the
autofix is starting (max 3 attempts, 30s, max 1 cycle/day), the final note
reports success with the resolution or failure with the commands used. The
ticket is NEVER closed (left to support). NEVER creates tickets in dry-run.

DRY-RUN is the default (AUTOFIX_DRY_RUN=1): no command is executed and no
ticket is created/modified; the planned attempts are only logged.

Environment (optional):
  AUTOFIX_DRY_RUN             1 (default) = log only, no changes, no ticket
  AUTOFIX_ATTEMPTS            3
  AUTOFIX_RETRY_DELAY         30 (seconds)
  AUTOFIX_SSH_USER            root
  AUTOFIX_LOCAL               1 = run host commands locally (lab), default ssh
  AUTOFIX_LOG                 $OMD_ROOT/var/log/autofix.log or /tmp/...
  AUTOFIX_STATE_DIR           $OMD_ROOT/var/lib/autofix or /tmp/autofix-state
  AUTOFIX_CONFIG              optional KEY=VALUE file
  AUTOFIX_STATES              default CRITICAL,WARNING
  AUTOFIX_COOLDOWN_SECONDS    default 86400 (1 day)
  AUTOFIX_YDEA_ENV            default /opt/ydea-toolkit/.env.ag
  AUTOFIX_YDEA_TOOLKIT        default /opt/ydea-toolkit/ydea-toolkit.py
  AUTOFIX_YDEA_SLA_ID         default 147
  AUTOFIX_YDEA_USER_ID        default 4675
  AUTOFIX_YDEA_TIPO           default Server

Install:
  cp notify_autofix_dovecot_user_sessions.py /omd/sites/monitoring/local/share/check_mk/notifications/notify_autofix_dovecot_user_sessions
  chmod 755 /omd/sites/monitoring/local/share/check_mk/notifications/notify_autofix_dovecot_user_sessions
  chown monitoring:monitoring /omd/sites/monitoring/local/share/check_mk/notifications/notify_autofix_dovecot_user_sessions

Version: 1.5.0
"""

import json
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime

VERSION = "1.5.0"
DEFAULT_ATTEMPTS = 3
DEFAULT_RETRY_DELAY = 30
WEBTOP_RE = re.compile(r"^Dovecot-User-sessions\.webtop\.(.+)$")
CLIENT_RE = re.compile(r"^Dovecot-User-sessions\.client\.(.+)@([0-9A-Fa-f:.]+)$")
SUMMARY_SERVICE = "Dovecot-User-sessions"
SUMMARY_WORST_RE = re.compile(r"user=(\S+)\s+ip=([0-9A-Fa-f:.]+)")
SUMMARY_LOGIN_RE = re.compile(r"login=([0-9A-Fa-f:.,]+)")
WEB_LOGIN_RE = re.compile(r"login da ([0-9A-Fa-f:.,]+)")


def _now_iso():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def env_bool(name, default):
    v = os.environ.get(name)
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def env_int(name, default):
    try:
        v = os.environ.get(name)
        return int(v) if v is not None and v.strip() != "" else default
    except ValueError:
        return default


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
    return "/tmp/checkmk-autofix-dovecot-sessions.log"


def state_dir():
    path = os.environ.get("AUTOFIX_STATE_DIR")
    if path:
        return path
    omd = os.environ.get("OMD_ROOT")
    if omd:
        return os.path.join(omd, "var", "lib", "autofix")
    return "/tmp/autofix-state"


def log(line):
    text = "%s autofix-dovecot-sessions %s" % (_now_iso(), line)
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


def load_state():
    path = os.path.join(state_dir(), "dovecot_sessions_state.json")
    try:
        with open(path, "r") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {"runs": {}}


def save_state(state):
    path = os.path.join(state_dir(), "dovecot_sessions_state.json")
    try:
        parent = os.path.dirname(path)
        if parent and not os.path.isdir(parent):
            os.makedirs(parent)
        tmp = path + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(state, fh)
        os.replace(tmp, path)
    except Exception as exc:
        log("WARN state save failed: %s" % exc)


def run_host(addr, cmd, timeout=25):
    if env_bool("AUTOFIX_LOCAL", False):
        args = ["/bin/bash", "-c", cmd]
    else:
        user = os.environ.get("AUTOFIX_SSH_USER", "root")
        args = [
            "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
            "%s@%s" % (user, addr), cmd,
        ]
    try:
        proc = subprocess.run(
            args,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            timeout=timeout,
        )
        return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip()
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"
    except FileNotFoundError:
        return 127, "", "command not found"
    except Exception as exc:
        return 1, "", str(exc)


# Ydea helpers (real mode only)

def toolkit_cmd(args, timeout=25):
    env = os.environ.copy()
    env_file = os.environ.get("AUTOFIX_YDEA_ENV", "/opt/ydea-toolkit/.env.ag")
    if os.path.exists(env_file):
        try:
            with open(env_file, "r") as fh:
                for line in fh:
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        line = line.replace("export ", "", 1).strip()
                        k, v = line.split("=", 1)
                        v = v.strip().strip('"').strip("'").replace("${HOME}", os.path.expanduser("~"))
                        env[k.strip()] = v
        except Exception as exc:
            log("WARN cannot read ydea env: %s" % exc)
    toolkit = os.environ.get("AUTOFIX_YDEA_TOOLKIT", "/opt/ydea-toolkit/ydea-toolkit.py")
    try:
        proc = subprocess.run(
            ["python3", toolkit] + list(args),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            universal_newlines=True, timeout=timeout, env=env,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"
    except Exception as exc:
        return 1, "", str(exc)


def create_ydea_ticket(host):
    title = "[CheckMK - Dovecot-User-sessions] %s - autofix sessioni Dovecot" % host
    description = (
        "Ticket aperto automaticamente da CheckMK autofix per sessioni Dovecot "
        "al limite su %s. I dettagli (utente e comandi) sono nelle note private."
        % host
    )
    rc, out, err = toolkit_cmd([
        "create", title, description, "low",
        os.environ.get("AUTOFIX_YDEA_SLA_ID", "147"),
        os.environ.get("AUTOFIX_YDEA_TIPO", "Server"),
        os.environ.get("AUTOFIX_YDEA_USER_ID", "4675"),
    ])
    if rc != 0:
        log("ERROR ydea create failed rc=%d: %s" % (rc, (err or out)[:200]))
        return None
    try:
        data = json.loads(out[out.find("{"):out.rfind("}") + 1])
        tid = data.get("ticket_id") or data.get("id") or (data.get("data") or {}).get("id")
        if tid:
            return int(tid)
    except Exception:
        pass
    log("ERROR ydea ticket id not parsed: %s" % out[:200])
    return None


def add_private_note(ticket_id, text):
    rc, out, err = toolkit_cmd(["comment", str(ticket_id), text])
    if rc != 0:
        log("ERROR ydea note failed rc=%d: %s" % (rc, (err or out)[:200]))
        return False
    return True


def main():
    load_config_file()

    what = os.environ.get("NOTIFY_WHAT", "SERVICE").upper()
    notif_type = (os.environ.get("NOTIFY_NOTIFICATIONTYPE", "") or "").upper()
    host = os.environ.get("NOTIFY_HOSTNAME", "")
    addr = os.environ.get("NOTIFY_HOSTADDRESS", "") or host
    service = os.environ.get("NOTIFY_SERVICEDESC", "")
    state_raw = (os.environ.get("NOTIFY_SERVICESTATE", "") or "").strip().upper()
    state = {"1": "WARNING", "2": "CRITICAL", "3": "UNKNOWN"}.get(state_raw, state_raw)
    output = (os.environ.get("NOTIFY_SERVICEOUTPUT", "") or "")[:200]

    dry_run = env_bool("AUTOFIX_DRY_RUN", True)
    attempts = env_int("AUTOFIX_ATTEMPTS", DEFAULT_ATTEMPTS) or DEFAULT_ATTEMPTS
    delay = env_int("AUTOFIX_RETRY_DELAY", DEFAULT_RETRY_DELAY)
    trigger_states = set(
        s.strip().upper() for s in os.environ.get("AUTOFIX_STATES", "CRITICAL,WARNING").split(",")
    )
    cooldown = env_int("AUTOFIX_COOLDOWN_SECONDS", 86400)

    if what not in ("SERVICE", "HOST") or notif_type != "PROBLEM":
        return 0
    if state not in trigger_states:
        return 0
    mw = WEBTOP_RE.match(service or "")
    mc = CLIENT_RE.match(service or "")
    if mw:
        kind = "webtop"
        user = mw.group(1)
        ip = "127.0.0.1"
    elif mc:
        kind = "client"
        user = mc.group(1)
        ip = mc.group(2)
    elif (service or "") == SUMMARY_SERVICE:
        ms = SUMMARY_WORST_RE.search(output)
        if not ms:
            return 0
        user = ms.group(1)
        ip = ms.group(2)
        kind = "webtop" if ip in ("127.0.0.1", "::1", "::ffff:127.0.0.1") else "client"
    else:
        return 0

    now = time.time()
    st = load_state()
    key = "%s/%s@%s" % (host, user, ip)
    last_run = (st.get("runs", {}).get(key, {}) or {}).get("last_run", 0)
    if last_run and (now - last_run) < cooldown and not env_bool("AUTOFIX_IGNORE_COOLDOWN", False):
        log("SKIP cooldown host=%s user=%s ip=%s last_run=%s" % (
            host, user, ip, datetime.fromtimestamp(last_run).strftime("%Y-%m-%d %H:%M:%S")))
        return 0

    if kind == "webtop":
        command = "doveadm kick %s" % user
    else:
        command = "doveadm kick %s %s" % (user, ip)
    login_ip = ""
    if kind == "webtop":
        ml = WEB_LOGIN_RE.search(output) or SUMMARY_LOGIN_RE.search(output)
        if ml:
            cand = ml.group(1).strip()
            if cand and cand != "-":
                login_ip = cand
        origin = "WebTop" + ((" (login da %s)" % login_ip) if login_ip else "")
    else:
        origin = "client da %s" % ip
    mode = "DRY-RUN" if dry_run else "APPLY"
    log("START mode=%s host=%s addr=%s kind=%s user=%s ip=%s login=%s state=%s attempts=%d delay=%ds output=%r" % (
        mode, host, addr, kind, user, ip, login_ip or "-", state, attempts, delay, output))

    first_note = (
        "Autofix CheckMK Dovecot-User-sessions (%s) su %s per l'utente %s: sta per partire "
        "il tentativo di autofix (fino a %d tentativi, %d secondi tra i tentativi, "
        "1 ciclo al giorno). Azione pianificata: %s."
        % (origin, host, user, attempts, delay, command)
    )
    ticket_id = None
    if dry_run:
        log("DRY-RUN would create Ydea ticket: [CheckMK - Dovecot-User-sessions] %s - autofix sessioni Dovecot" % host)
        log("DRY-RUN first private note: %s" % first_note)
    else:
        ticket_id = create_ydea_ticket(host)
        if ticket_id:
            log("TICKET created #%d" % ticket_id)
            add_private_note(ticket_id, first_note)
        else:
            log("ERROR no ticket created; continuing")

    success = False
    last_detail = ""
    for attempt in range(1, attempts + 1):
        if dry_run:
            ok, detail = False, "would run on %s: %s" % (addr, command)
        else:
            rc, out, err = run_host(addr, command, timeout=30)
            detail = "%s -> rc=%d %s" % (command, rc, ((out or err or "").strip())[:120])
            ok = (rc == 0)
        last_detail = detail
        log("ATTEMPT %d/%d mode=%s host=%s kind=%s user=%s ip=%s %s" % (
            attempt, attempts, mode, host, kind, user, ip, detail))
        if ok:
            success = True
            break
        if attempt < attempts:
            if dry_run:
                if env_bool("AUTOFIX_DRY_RUN_SLEEP", False):
                    time.sleep(delay)
            else:
                time.sleep(delay)

    if dry_run:
        outcome = "DRY-RUN"
        final_note = (
            "DRY-RUN: autofix non eseguito per l'utente %s (%s). Azione pianificata=%s; "
            "tentativi=%d." % (user, origin, command, attempts)
        )
    elif success:
        outcome = "FIXED"
        final_note = (
            "Autofix riuscito per l'utente %s (%s): sessioni Dovecot azzerate (%s). "
            "Risoluzione applicata; ticket lasciato aperto per gestione del supporto."
            % (user, origin, last_detail)
        )
    else:
        outcome = "FAILED"
        final_note = (
            "Autofix NON riuscito per l'utente %s (%s) dopo %d tentativi. Comandi usati: %s. "
            "Ticket lasciato aperto per gestione del supporto."
            % (user, origin, attempts, last_detail)
        )
    log("RESULT mode=%s outcome=%s host=%s user=%s ip=%s attempts=%d detail=%s" % (
        mode, outcome, host, user, ip, attempts, last_detail[:250]))

    if dry_run:
        log("DRY-RUN final private note: %s" % final_note)
    elif ticket_id:
        add_private_note(ticket_id, final_note)

    if not dry_run:
        st.setdefault("runs", {})[key] = {
            "last_run": now, "last_outcome": outcome,
        }
        save_state(st)
    return 0


def self_test():
    failures = 0
    mc = CLIENT_RE.match("Dovecot-User-sessions.client.alice@example.com@93.184.216.5")
    if mc and mc.group(1) == "alice@example.com" and mc.group(2) == "93.184.216.5":
        print("PASS match service client user+ip")
    else:
        print("FAIL match service client user+ip")
        failures += 1
    mw = WEBTOP_RE.match("Dovecot-User-sessions.webtop.alice@example.com")
    if mw and mw.group(1) == "alice@example.com":
        print("PASS match service webtop user")
    else:
        print("FAIL match service webtop user")
        failures += 1
    if SUMMARY_SERVICE == "Dovecot-User-sessions" and SUMMARY_WORST_RE.search(
            "WARNING: 6 users, max 41/50 worst user=alice@example.com ip=93.184.216.5 sessions=41/50 login=93.184.216.5"):
        print("PASS parse summary worst user/ip")
    else:
        print("FAIL parse summary worst user/ip")
        failures += 1
    if WEB_LOGIN_RE.search("per u@example.com login da 93.184.216.34") is not None:
        print("PASS parse webtop login ip")
    else:
        print("FAIL parse webtop login ip")
        failures += 1
    if CLIENT_RE.match("Mail.Flow") is None and WEBTOP_RE.match("Mail.Flow") is None:
        print("PASS ignore non-matching service")
    else:
        print("FAIL non-matching service matched")
        failures += 1

    saved = dict(os.environ)
    tmp = tempfile.NamedTemporaryFile(suffix=".log", delete=False)
    tmp_path = tmp.name
    tmp.close()
    tmpdir = tempfile.mkdtemp()
    try:
        os.environ.update({
            "NOTIFY_WHAT": "SERVICE",
            "NOTIFY_NOTIFICATIONTYPE": "PROBLEM",
            "NOTIFY_HOSTNAME": "mail-test",
            "NOTIFY_HOSTADDRESS": "127.0.0.1",
            "NOTIFY_SERVICEDESC": "Dovecot-User-sessions.client.alice@example.com@93.184.216.5",
            "NOTIFY_SERVICESTATE": "CRITICAL",
            "NOTIFY_SERVICEOUTPUT": "CRITICAL: 50/50 sessioni Dovecot",
            "AUTOFIX_DRY_RUN": "1",
            "AUTOFIX_ATTEMPTS": "3",
            "AUTOFIX_RETRY_DELAY": "0",
            "AUTOFIX_LOG": tmp_path,
            "AUTOFIX_STATE_DIR": tmpdir,
        })
        main()
        content = open(tmp_path).read()
        if content.count("ATTEMPT ") == 3 and "outcome=DRY-RUN" in content:
            print("PASS dry-run 3 attempts logged")
        else:
            print("FAIL dry-run log: %r" % content[:300])
            failures += 1
        if "would run on 127.0.0.1: doveadm kick alice@example.com 93.184.216.5" in content:
            print("PASS dry-run plan content")
        else:
            print("FAIL dry-run plan content")
            failures += 1
        if not os.path.exists(os.path.join(tmpdir, "dovecot_sessions_state.json")):
            print("PASS dry-run does not write state")
        else:
            print("FAIL dry-run wrote state")
            failures += 1
        # WebTop case: kick all sessions without IP, login IP shown in note
        open(tmp_path, "w").close()
        os.environ.update({
            "NOTIFY_SERVICEDESC": "Dovecot-User-sessions.webtop.alice@example.com",
            "NOTIFY_SERVICEOUTPUT": "OK: 5/250 sessioni Dovecot WebTop per alice@example.com login da 93.184.216.34",
        })
        main()
        content = open(tmp_path).read()
        if "would run on 127.0.0.1: doveadm kick alice@example.com\n" in content or "would run on 127.0.0.1: doveadm kick alice@example.com" in content:
            if "doveadm kick alice@example.com 127.0.0.1" not in content:
                print("PASS webtop kick all sessions (no 127.0.0.1)")
            else:
                print("FAIL webtop kick includes 127.0.0.1")
                failures += 1
        else:
            print("FAIL webtop kick command: %r" % content[:300])
            failures += 1
        if "WebTop (login da 93.184.216.34)" in content:
            print("PASS webtop login ip in note")
        else:
            print("FAIL webtop login ip in note")
            failures += 1
    finally:
        os.environ.clear()
        os.environ.update(saved)
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        try:
            os.rmdir(tmpdir)
        except OSError:
            pass
    return 1 if failures else 0


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        sys.exit(self_test())
    sys.exit(main())
