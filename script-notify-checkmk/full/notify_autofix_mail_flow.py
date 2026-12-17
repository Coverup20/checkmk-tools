#!/usr/bin/env python3
#
# Copyright (C) 2026 Nethesis S.r.l.
# SPDX-License-Identifier: GPL-2.0-only
#

"""notify_autofix_mail_flow.py - CheckMK notification autofix for check_mail_flow (Mail.Flow)

Flow (real mode):
  1. Opens a Ydea ticket and adds a FIRST private note saying the autofix is
     starting (up to 3 attempts, 30s between attempts, max 1 cycle per day).
  2. Diagnoses the Postfix queue on the mail host (read-only) and applies the
     scenario-specific remediation:
       - small queue + recipient server IP banned in fail2ban -> unban IP and
         force resend of the affected queued messages; if recurring, a private
         note suggests evaluating a fail2ban whitelist entry for that IP
       - compromised account suspicion (deferred > 100 and/or many distinct
         source IPs) -> ban the malicious public IP(s) in fail2ban (jail
         postfix-sasl-abuse) and disable email sending/access only for the
         involved accounts via NethServer prop MailStatus=disabled
         (+ signal-event mailbox-save); postfix stays running for everyone
         else; private note explains and suggests password change + 2FA
       - remaining queue with DNS MX/SPF issues and/or public IP in a blacklist
         -> verify records/public IP and add a private note explaining it
       - heavy attachments -> private note (rare case)
       - otherwise -> force queue retry
  3. Tries up to AUTOFIX_ATTEMPTS (3) with AUTOFIX_RETRY_DELAY (30s) between;
     on success adds a private note with the resolution, on failure a private
     note with the commands used. The ticket is NEVER closed (left to support).

DRY-RUN is the default (AUTOFIX_DRY_RUN=1): all diagnostics are read-only and
no command is executed, no ticket is created/modified, no state is written;
the planned ticket, notes and attempts are only logged.

Environment (optional):
  AUTOFIX_DRY_RUN             1 (default) = log only, no changes, no ticket
  AUTOFIX_ATTEMPTS            3
  AUTOFIX_RETRY_DELAY         30 (seconds)
  AUTOFIX_SSH_USER            root
  AUTOFIX_LOCAL               1 = run host commands locally (lab tests), default ssh
  AUTOFIX_LOG                 $OMD_ROOT/var/log/autofix.log or /tmp/...
  AUTOFIX_STATE_DIR           $OMD_ROOT/var/lib/autofix or /tmp/autofix-state
  AUTOFIX_CONFIG              optional KEY=VALUE file
  AUTOFIX_STATES              default CRITICAL,WARNING
  AUTOFIX_COMPROMISE_QUEUE    default 100
  AUTOFIX_COMPROMISE_IPS      default 3 (distinct source IPs)
  AUTOFIX_HEAVY_BYTES         default 20971520 (20 MB)
  AUTOFIX_RECURRENCE_SECONDS  default 604800 (7 days)
  AUTOFIX_COOLDOWN_SECONDS    default 86400 (1 day)
  AUTOFIX_MAIL_PUBLIC_IP      override public IP detection for blacklist checks
  AUTOFIX_BLACKLIST_ZONES     default zen.spamhaus.org,bl.spamcop.net
  AUTOFIX_BAN_JAIL            default postfix-sasl-abuse (jail for malicious IPs)
  AUTOFIX_YDEA_ENV            default /opt/ydea-toolkit/.env.ag
  AUTOFIX_YDEA_TOOLKIT        default /opt/ydea-toolkit/ydea-toolkit.py
  AUTOFIX_YDEA_SLA_ID         default 147
  AUTOFIX_YDEA_USER_ID        default 4675
  AUTOFIX_YDEA_TIPO           default Server

Install:
  cp notify_autofix_mail_flow.py /omd/sites/monitoring/local/share/check_mk/notifications/notify_autofix_mail_flow
  chmod 755 /omd/sites/monitoring/local/share/check_mk/notifications/notify_autofix_mail_flow
  chown monitoring:monitoring /omd/sites/monitoring/local/share/check_mk/notifications/notify_autofix_mail_flow

Version: 2.2.0
"""

import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections import Counter
from datetime import datetime

VERSION = "2.2.0"
DEFAULT_ATTEMPTS = 3
DEFAULT_RETRY_DELAY = 30
DEFAULT_COMPROMISE_QUEUE = 100
DEFAULT_COMPROMISE_IPS = 3
DEFAULT_HEAVY_BYTES = 20 * 1024 * 1024
DEFAULT_RECURRENCE_SECONDS = 7 * 86400
DEFAULT_COOLDOWN_SECONDS = 86400
DEFAULT_BLACKLIST_ZONES = ("zen.spamhaus.org", "bl.spamcop.net")

HEADER_RE = re.compile(
    r"^([0-9A-Za-z]+)([*!]?)\s+(\d+)\s+"
    r"([A-Z][a-z]{2}\s+[A-Z][a-z]{2}\s+\d+\s+\d{2}:\d{2}:\d{2})\s+(.*)$"
)
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+")
BRACKET_IP_RE = re.compile(r"\[([0-9A-Fa-f:.]+)\]")
CLIENT_RE = re.compile(r"client=(?:[^\s,\[]*)\[([0-9A-Fa-f:.]+)\]|client=([0-9A-Fa-f:.]+)")
SASL_RE = re.compile(r"sasl_username=([^,\s]+)")


# ---------------------------------------------------------------------------
# Env / logging
# ---------------------------------------------------------------------------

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
    return "/tmp/checkmk-autofix-mail-flow.log"


def state_dir():
    path = os.environ.get("AUTOFIX_STATE_DIR")
    if path:
        return path
    omd = os.environ.get("OMD_ROOT")
    if omd:
        return os.path.join(omd, "var", "lib", "autofix")
    return "/tmp/autofix-state"


def log(line):
    text = "%s autofix-mail-flow %s" % (_now_iso(), line)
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
    path = os.path.join(state_dir(), "mail_flow_state.json")
    try:
        with open(path, "r") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {"hosts": {}, "fail2ban": {}}


def save_state(state):
    path = os.path.join(state_dir(), "mail_flow_state.json")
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


# ---------------------------------------------------------------------------
# Command runner (ssh to mail host, or local for lab tests)
# ---------------------------------------------------------------------------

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


# ---------------------------------------------------------------------------
# Parsing and diagnostics
# ---------------------------------------------------------------------------

def parse_postqueue(output):
    """Parse `postqueue -p` output into message dicts."""
    msgs = []
    cur = None
    for line in (output or "").splitlines():
        if not line.strip():
            continue
        if line.startswith("-Queue ID-") or line.startswith("Mail queue is empty"):
            continue
        if line.startswith("postqueue:") or line.startswith("mailq:"):
            continue
        m = HEADER_RE.match(line)
        if m:
            rest = m.group(5).strip()
            em = EMAIL_RE.search(rest)
            sender = em.group(0) if em else (rest.split()[0] if rest else "")
            cur = {
                "id": m.group(1) + m.group(2),
                "size": int(m.group(3)),
                "sender": sender,
                "recipients": [],
                "status": [],
                "deferred": False,
            }
            msgs.append(cur)
            continue
        if cur is None:
            continue
        s = line.strip()
        if not s:
            continue
        if s.startswith("(") or "deferred" in s.lower():
            cur["deferred"] = True
            cur["status"].append(s)
        else:
            for em in EMAIL_RE.findall(s):
                if em not in cur["recipients"]:
                    cur["recipients"].append(em)
    return msgs


def _parse_notify_counts(output):
    total = deferred = None
    m = re.search(r"(\d+)\s+message\(s\)\s+in\s+queue", output or "")
    if m:
        total = int(m.group(1))
    m = re.search(r"(\d+)\s+deferred", output or "")
    if m:
        deferred = int(m.group(1))
    return total, deferred


def parse_fail2ban(output):
    """Parse the combined JAIL:/Banned IP list output into {jail: [ips]}."""
    banned = {}
    cur = None
    for line in (output or "").splitlines():
        line = line.strip()
        if line.startswith("JAIL:"):
            cur = line.split(":", 1)[1].strip()
            banned.setdefault(cur, [])
        elif cur and line:
            for ip in line.replace(",", " ").split():
                if re.match(r"^[0-9A-Fa-f:.]+$", ip):
                    banned[cur].append(ip)
    return banned


def collect_diagnostics(addr, notify_output, host=""):
    diag = {
        "queue_total": None,
        "deferred_count": None,
        "messages": [],
        "banned": {},
        "hit_ips": [],
        "hit_qids": [],
        "client_ips": [],
        "accounts": [],
        "dns": {},
        "blacklist": {},
        "public_ip": None,
        "errors": [],
    }
    total, deferred = _parse_notify_counts(notify_output)
    diag["queue_total"] = total
    diag["deferred_count"] = deferred
    if env_bool("AUTOFIX_SKIP_DIAG", False):
        return diag

    rc, out, err = run_host(addr, "postqueue -p")
    if rc == 0:
        msgs = parse_postqueue(out)
        diag["messages"] = msgs
        dmsg = [m for m in msgs if m["deferred"]]
        diag["queue_total"] = len(msgs)
        diag["deferred_count"] = len(dmsg)
    else:
        diag["errors"].append("postqueue failed: %s" % (err or out)[:120])
        msgs = []
        dmsg = []

    # fail2ban banned IPs
    cmd = (
        "fail2ban-client status 2>/dev/null | sed -n 's/.*Jail list:[[:space:]]*//p' "
        "| tr ',' '\\n' | while read j; do j=$(echo $j); [ -z \"$j\" ] && continue; "
        "echo \"JAIL:$j\"; fail2ban-client status \"$j\" 2>/dev/null "
        "| sed -n 's/.*Banned IP list:[[:space:]]*//p'; done"
    )
    rc, out, err = run_host(addr, cmd)
    if rc == 0 and out:
        diag["banned"] = parse_fail2ban(out)

    # IPs mentioned in deferred status lines (recipient MX IP)
    msg_ips = {}
    for m in dmsg:
        ips = []
        for s in m["status"]:
            for ip in BRACKET_IP_RE.findall(s):
                if ip not in ips:
                    ips.append(ip)
        msg_ips[m["id"]] = ips

    banned_ip_jail = {}
    for jail, ips in diag["banned"].items():
        for ip in ips:
            banned_ip_jail.setdefault(ip, jail)

    hit_ips = []
    hit_qids = []
    for qid, ips in msg_ips.items():
        for ip in ips:
            if ip in banned_ip_jail:
                if ip not in hit_ips:
                    hit_ips.append(ip)
                if qid not in hit_qids:
                    hit_qids.append(qid)
    diag["hit_ips"] = hit_ips
    diag["hit_qids"] = hit_qids
    diag["hit_jails"] = {ip: banned_ip_jail[ip] for ip in hit_ips}
    diag["msg_ips"] = msg_ips

    # source IPs / accounts from maillog for deferred queue ids
    ids = [m["id"] for m in dmsg if m.get("id")][:100]
    if ids:
        pat = "|".join(re.escape(qid) for qid in ids)
        rc, out, err = run_host(
            addr,
            "for f in $(ls -t /var/log/maillog* 2>/dev/null | head -3); do "
            "zgrep -hE '%s' \"$f\" 2>/dev/null; done | tail -n 500" % pat,
        )
        if rc == 0 and out:
            cips = set()
            accts = set()
            for line in out.splitlines():
                for m in CLIENT_RE.finditer(line):
                    ip = m.group(1) or m.group(2)
                    if ip and ip not in ("127.0.0.1", "::1"):
                        cips.add(ip)
                for m in SASL_RE.finditer(line):
                    accts.add(m.group(1))
            diag["client_ips"] = sorted(cips)
            diag["accounts"] = sorted(accts)

    # mail server domain DNS checks (MX/SPF/DMARC)
    rc, out, err = run_host(addr, "hostname -f 2>/dev/null | head -1")
    fqdn = out.strip() if rc == 0 and out else host
    domain = os.environ.get("AUTOFIX_MAIL_DOMAIN", "").strip()
    if not domain:
        labels = fqdn.split(".")
        if len(labels) >= 3 and labels[0].lower() in ("mail", "mx", "smtp", "mail01", "mail1"):
            domain = ".".join(labels[1:])
        elif len(labels) >= 2:
            domain = ".".join(labels[1:])
        else:
            domain = fqdn
    diag["mail_domain"] = domain
    if domain:
        shell = (
            "echo \"DOM:%s\"; "
            "echo \"MX:$(dig +short MX \"%s\" 2>/dev/null | head -3 | tr '\\n' ';')\"; "
            "echo \"SPF:$(dig +short TXT \"%s\" 2>/dev/null | grep -i 'v=spf1' | head -1)\"; "
            "echo \"DMARC:$(dig +short TXT \"_dmarc.%s\" 2>/dev/null | grep -i 'v=dmarc' | head -1)\";"
        ) % (domain, domain, domain, domain)
        rc, out, err = run_host(addr, shell, timeout=20)
        if rc == 0 and out:
            info = {"mx": "", "spf": "", "dmarc": ""}
            for line in out.splitlines():
                if line.startswith("MX:"):
                    info["mx"] = line[3:].strip()
                elif line.startswith("SPF:"):
                    info["spf"] = line[4:].strip()
                elif line.startswith("DMARC:"):
                    info["dmarc"] = line[6:].strip()
            diag["dns"][domain] = info

    # public IP (egress) + blacklist
    public_ip = os.environ.get("AUTOFIX_MAIL_PUBLIC_IP", "").strip()
    if not public_ip:
        rc, out, err = run_host(
            addr,
            "curl -s -m 6 https://api.ipify.org 2>/dev/null "
            "|| curl -s -m 6 https://ifconfig.me/ip 2>/dev/null",
            timeout=15,
        )
        cand = out.strip().splitlines()[0].strip() if out and out.strip() else ""
        if re.match(r"^\d+\.\d+\.\d+\.\d+$", cand) and not re.match(
            r"^(10\.|192\.168\.|172\.(1[6-9]|2[0-9]|3[01])\.|127\.)", cand
        ):
            public_ip = cand
    diag["public_ip"] = public_ip
    zones = [z.strip() for z in os.environ.get(
        "AUTOFIX_BLACKLIST_ZONES", ",".join(DEFAULT_BLACKLIST_ZONES)
    ).split(",") if z.strip()]
    if public_ip and re.match(r"^\d+\.\d+\.\d+\.\d+$", public_ip):
        rev = ".".join(reversed(public_ip.split(".")))
        shell = " ".join(
            "echo \"%s:$(dig +short \"%s.%s\" 2>/dev/null | head -1)\";" % (z, rev, z)
            for z in zones
        )
        rc, out, err = run_host(addr, shell, timeout=20)
        if rc == 0 and out:
            for line in out.splitlines():
                if ":" in line:
                    z, res = line.split(":", 1)
                    diag["blacklist"][z.strip()] = res.strip()
    return diag


# ---------------------------------------------------------------------------
# Scenario classification / plan
# ---------------------------------------------------------------------------

def is_private_ip(ip):
    """True for loopback/RFC1918/link-local IPv4/IPv6 addresses."""
    ip = (ip or "").strip().lower()
    if ip in ("::1", "", "localhost"):
        return True
    if ":" in ip:
        return ip.startswith(("fe80:", "fc", "fd"))
    if not re.match(r"^\d+\.\d+\.\d+\.\d+$", ip):
        return False
    a, b = int(ip.split(".")[0]), int(ip.split(".")[1])
    if a in (10, 127):
        return True
    if a == 192 and b == 168:
        return True
    if a == 172 and 16 <= b <= 31:
        return True
    if a == 169 and b == 254:
        return True
    return False

def build_plan(diag, state=None, now=None):
    """Return dict: case, actions, notes, explanation."""
    if now is None:
        now = time.time()
    state = state or {}
    deferred = diag.get("deferred_count") or 0
    msgs = diag.get("messages") or []
    dmsg = [m for m in msgs if m.get("deferred")]
    client_ips = diag.get("client_ips") or []
    accounts = diag.get("accounts") or []
    hit_ips = diag.get("hit_ips") or []
    hit_qids = diag.get("hit_qids") or []
    hit_jails = diag.get("hit_jails") or {}
    dns = diag.get("dns") or {}
    blacklist = diag.get("blacklist") or {}
    public_ip = diag.get("public_ip")

    compromise_queue = env_int("AUTOFIX_COMPROMISE_QUEUE", DEFAULT_COMPROMISE_QUEUE)
    compromise_ips = env_int("AUTOFIX_COMPROMISE_IPS", DEFAULT_COMPROMISE_IPS)
    heavy_bytes = env_int("AUTOFIX_HEAVY_BYTES", DEFAULT_HEAVY_BYTES)
    recurrence_s = env_int("AUTOFIX_RECURRENCE_SECONDS", DEFAULT_RECURRENCE_SECONDS)

    notes = []
    actions = []

    # Heavy attachments
    heavy = [m for m in msgs if m.get("size", 0) >= heavy_bytes]
    if heavy:
        notes.append(
            "Messaggi con allegati molto pesanti in coda: %s" % ", ".join(
                "%s (%d MB)" % (m["id"], int(m["size"] / (1024 * 1024))) for m in heavy[:10]
            )
        )

    # Case 1: suspected compromise
    if deferred > compromise_queue or len(client_ips) >= compromise_ips:
        accounts_str = ", ".join(accounts) if accounts else "non identificati con certezza"
        explanation = (
            "Possibile compromissione di account di posta: messaggi deferred=%d "
            "(soglia %d), IP sorgente distinti=%d (%s). Account coinvolti: %s."
            % (deferred, compromise_queue, len(client_ips),
               ", ".join(client_ips[:10]) or "n/d", accounts_str)
        )
        ban_jail = os.environ.get("AUTOFIX_BAN_JAIL", "postfix-sasl-abuse")
        public_ips = [ip for ip in client_ips if not is_private_ip(ip)]
        for ip in public_ips:
            actions.append("fail2ban-client set %s banip %s" % (ban_jail, ip))
        if public_ips:
            explanation += (
                " IP pubblico/i malevolo/i bannato/i in fail2ban (jail %s): %s."
                % (ban_jail, ", ".join(public_ips))
            )
        if accounts:
            for acct in accounts:
                actions.append(
                    "/sbin/e-smith/db accounts setprop %s MailStatus disabled" % acct
                )
            actions.append("/sbin/e-smith/signal-event mailbox-save")
            explanation += (
                " Invio/accesso email disabilitato per gli account coinvolti tramite "
                "prop NethServer MailStatus=disabled (senza disabilitare gli utenti "
                "di sistema e senza fermare postfix per tutti); si suggerisce al "
                "supporto cambio password immediato e attivazione 2FA."
            )
        else:
            explanation += (
                " Account sorgente non identificati con certezza: nessuna azione "
                "automatica di blocco invio; verificare manualmente nel supporto "
                "(suggerito cambio password immediato e attivazione 2FA)."
            )
        notes.append(explanation)
        return {"case": "compromissione", "actions": actions, "notes": notes,
                "explanation": explanation}

    # Case 2: recipient server IP banned in fail2ban
    if hit_ips:
        f2b_hist = state.get("fail2ban", {})
        for ip in hit_ips:
            jail = hit_jails.get(ip, "postfix")
            actions.append("fail2ban-client set %s unbanip %s" % (jail, ip))
            prev = [t for t in f2b_hist.get(ip, []) if now - t <= recurrence_s]
            if prev:
                notes.append(
                    "IP %s gia' rimosso da fail2ban %d volta/e negli ultimi %d giorni: "
                    "valutare con il supporto la possibilita' di inserirlo in whitelist di fail2ban."
                    % (ip, len(prev), int(recurrence_s / 86400))
                )
        if hit_qids:
            actions.append(
                "for q in %s; do postqueue -i \"$q\"; done" % " ".join(hit_qids)
            )
        else:
            actions.append("postqueue -f")
        explanation = (
            "Coda con %d messaggi deferred; IP server destinatario in fail2ban: %s. "
            "Rimozione dal ban fail2ban e forzatura reinvio dei messaggi interessati."
            % (deferred, ", ".join(hit_ips))
        )
        notes.append(explanation)
        return {"case": "fail2ban", "actions": actions, "notes": notes,
                "explanation": explanation}

    # Case 3: DNS MX/SPF/DMARC of the mail domain and/or public IP blacklist
    dns_issues = []
    for domain, info in dns.items():
        if not info.get("mx"):
            dns_issues.append("record MX mancante per %s" % domain)
        if not info.get("spf"):
            dns_issues.append("record SPF mancante per %s" % domain)
        if not info.get("dmarc"):
            dns_issues.append("record DMARC mancante per %s" % domain)
    bl_issues = []
    for zone, res in blacklist.items():
        if res.startswith("127.0.0."):
            bl_issues.append("IP pubblico %s presente nella blacklist %s (%s)" % (public_ip, zone, res))
    if dns_issues or bl_issues:
        explanation = (
            "Coda con %d messaggi deferred: verificati record DNS e IP pubblico. "
            "Problemi rilevati: %s."
            % (deferred, "; ".join(dns_issues + bl_issues))
        )
        notes.append(explanation)
        return {"case": "dns_blacklist", "actions": [], "notes": notes,
                "explanation": explanation}

    # Case 4: heavy attachments only
    if heavy:
        explanation = (
            "Coda con %d messaggi deferred, causa probabile allegati troppo pesanti "
            "(caso raro)." % deferred
        )
        notes.append(explanation)
        return {"case": "allegati_pesanti", "actions": [], "notes": notes,
                "explanation": explanation}

    # Case 5: generic retry
    explanation = (
        "Coda con %d messaggi deferred, nessuna causa fail2ban/DNS/blacklist "
        "rilevata: forzatura ritentativo coda." % deferred
    )
    actions = ["postqueue -f"]
    notes.append(explanation)
    return {"case": "generico", "actions": actions, "notes": notes,
            "explanation": explanation}


# ---------------------------------------------------------------------------
# Ydea ticket helpers (real mode only)
# ---------------------------------------------------------------------------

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


def create_ydea_ticket(host, service):
    title = "[CheckMK - %s] %s - autofix coda Postfix" % (service, host)
    description = (
        "Ticket aperto automaticamente da CheckMK autofix per %s su %s. "
        "I dettagli tecnici sono riportati nelle note private."
        % (service, host)
    )
    sla_id = os.environ.get("AUTOFIX_YDEA_SLA_ID", "147")
    tipo = os.environ.get("AUTOFIX_YDEA_TIPO", "Server")
    user_id = os.environ.get("AUTOFIX_YDEA_USER_ID", "4675")
    rc, out, err = toolkit_cmd(["create", title, description, "low", sla_id, tipo, user_id])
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


# ---------------------------------------------------------------------------
# Attempt execution / recheck
# ---------------------------------------------------------------------------

def run_attempt(addr, actions, dry_run):
    if dry_run:
        return False, "would run on %s: %s" % (addr, "; ".join(actions))
    results = []
    ok = True
    for cmd in actions:
        rc, out, err = run_host(addr, cmd, timeout=30)
        detail = (out or err or "").strip().replace("\n", " ")[:120]
        results.append("%s -> rc=%d %s" % (cmd, rc, detail))
        if rc != 0:
            ok = False
    return ok, "; ".join(results)


def check_resolved(addr, case, before_deferred):
    rc, out, err = run_host(addr, "postqueue -p")
    if rc != 0:
        return False, "postqueue recheck failed: %s" % (err or out)[:120]
    msgs = parse_postqueue(out)
    after = len([m for m in msgs if m["deferred"]])
    if case == "compromissione":
        return True, "invio/accesso email disabilitato per gli account coinvolti (MailStatus=disabled), deferred=%d" % after
    if after < before_deferred:
        return True, "deferred %d -> %d" % (before_deferred, after)
    return False, "deferred invariato (%d)" % after


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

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
    cooldown = env_int("AUTOFIX_COOLDOWN_SECONDS", DEFAULT_COOLDOWN_SECONDS)

    if what not in ("SERVICE", "HOST") or notif_type != "PROBLEM":
        return 0
    if state not in trigger_states:
        return 0
    if not re.match(r"^Mail\.Flow$", service or ""):
        return 0

    now = time.time()
    st = load_state()
    host_state = st.get("hosts", {}).get(host, {})
    last_run = host_state.get("last_run", 0)
    if last_run and (now - last_run) < cooldown and not env_bool("AUTOFIX_IGNORE_COOLDOWN", False):
        log("SKIP cooldown host=%s service=%s last_run=%s" % (
            host, service, datetime.fromtimestamp(last_run).strftime("%Y-%m-%d %H:%M:%S")))
        return 0

    mode = "DRY-RUN" if dry_run else "APPLY"
    log("START mode=%s host=%s addr=%s service=%s state=%s output=%r" % (
        mode, host, addr, service, state, output))

    diag = collect_diagnostics(addr, output, host)
    for e in diag.get("errors", []):
        log("WARN diag: %s" % e)
    log("DIAG queue_total=%s deferred=%s client_ips=%d accounts=%d hit_ips=%s banned_ips=%d dns_domains=%d blacklist=%s public_ip=%s" % (
        diag.get("queue_total"), diag.get("deferred_count"),
        len(diag.get("client_ips") or []), len(diag.get("accounts") or []),
        diag.get("hit_ips"), sum(len(v) for v in (diag.get("banned") or {}).values()),
        len(diag.get("dns") or {}), diag.get("blacklist") or {}, diag.get("public_ip")))

    plan = build_plan(diag, st, now)
    case = plan["case"]
    actions = plan["actions"]
    log("CASE %s actions=%s" % (case, actions or "none"))
    for n in plan["notes"]:
        log("NOTE %s" % n)

    first_note = (
        "Autofix CheckMK Mail.Flow su %s: sta per partire il tentativo di autofix "
        "(fino a %d tentativi, %d secondi tra i tentativi, 1 ciclo al giorno). "
        "Casistica rilevata: %s. %s"
        % (host, attempts, delay, case, plan["explanation"])
    )
    ticket_id = None
    if dry_run:
        log("DRY-RUN would create Ydea ticket: [CheckMK - Mail.Flow] %s - autofix coda Postfix" % host)
        log("DRY-RUN first private note: %s" % first_note)
    else:
        ticket_id = create_ydea_ticket(host, service)
        if ticket_id:
            log("TICKET created #%d" % ticket_id)
            add_private_note(ticket_id, first_note)
        else:
            log("ERROR no ticket created; continuing")

    # Attempts
    success = False
    last_detail = ""
    if actions:
        before = diag.get("deferred_count") or 0
        for attempt in range(1, attempts + 1):
            ok, detail = run_attempt(addr, actions, dry_run)
            last_detail = detail
            log("ATTEMPT %d/%d mode=%s host=%s case=%s %s" % (
                attempt, attempts, mode, host, case, detail))
            if dry_run:
                if attempt < attempts and env_bool("AUTOFIX_DRY_RUN_SLEEP", False):
                    time.sleep(delay)
                continue
            if ok:
                resolved, rdetail = check_resolved(addr, case, before)
                log("RECHECK attempt=%d resolved=%s %s" % (attempt, resolved, rdetail))
                if resolved:
                    success = True
                    last_detail = detail + "; " + rdetail
                    break
                last_detail = detail + "; " + rdetail
            if attempt < attempts:
                time.sleep(delay)
    else:
        log("INFO nessuna azione automatica applicabile per la casistica %s" % case)

    if dry_run:
        outcome = "DRY-RUN"
        final_note = (
            "DRY-RUN: autofix non eseguito. Casistica=%s; azioni pianificate=%s; tentativi=%d."
            % (case, "; ".join(actions) or "nessuna", attempts)
        )
    elif success:
        outcome = "FIXED"
        final_note = (
            "Autofix riuscito. Risoluzione applicata: %s. Casistica: %s. "
            "Ticket lasciato aperto per gestione del supporto."
            % (last_detail, case)
        )
    else:
        outcome = "FAILED"
        final_note = (
            "Autofix NON riuscito dopo %d tentativi. Comandi usati: %s. "
            "Casistica: %s. Ticket lasciato aperto per gestione del supporto."
            % (attempts, "; ".join(actions) if actions else "nessuno", case)
        )
    log("RESULT mode=%s outcome=%s host=%s case=%s attempts=%d detail=%s" % (
        mode, outcome, host, case, attempts, last_detail[:250]))

    if dry_run:
        log("DRY-RUN final private note: %s" % final_note)
    else:
        if ticket_id:
            add_private_note(ticket_id, final_note)

    # state update (real mode only)
    if not dry_run:
        st.setdefault("hosts", {})[host] = {
            "last_run": now,
            "last_case": case,
            "last_outcome": outcome,
        }
        if case == "fail2ban":
            hist = st.setdefault("fail2ban", {})
            for ip in diag.get("hit_ips") or []:
                hist.setdefault(ip, []).append(now)
                hist[ip] = hist[ip][-20:]
        save_state(st)
    return 0


# ---------------------------------------------------------------------------
# Self-test
# ---------------------------------------------------------------------------

def self_test():
    failures = 0
    sample = (
        "-Queue ID-  --Size-- ----Arrival Time---- -Sender/Recipient-------\n"
        "ABC123DEF     12345 Thu Dec 17 15:00:00  sender@example.com\n"
        "        (connect to mx.example.com[93.184.216.21]:25: Connection timed out)\n"
        "                                         rcpt@example.org\n"
        "DEF456ABC      1000 Thu Dec 17 14:00:00  other@example.com\n"
        "                                         rcpt2@example.org\n"
    )
    msgs = parse_postqueue(sample)
    if len(msgs) == 2 and msgs[0]["deferred"] and not msgs[1]["deferred"]:
        print("PASS parse_postqueue")
    else:
        print("FAIL parse_postqueue: %r" % (msgs,))
        failures += 1

    # fail2ban scenario
    diag = {
        "deferred_count": 2, "messages": msgs,
        "client_ips": ["93.184.216.5"], "accounts": ["u@example.com"],
        "hit_ips": ["93.184.216.21"], "hit_qids": ["ABC123DEF"],
        "hit_jails": {"93.184.216.21": "postfix"},
        "dns": {}, "blacklist": {}, "public_ip": "93.184.216.10",
    }
    plan = build_plan(diag, {}, now=1000000)
    if plan["case"] == "fail2ban" and any("unbanip 93.184.216.21" in a for a in plan["actions"]):
        print("PASS plan fail2ban")
    else:
        print("FAIL plan fail2ban: %r" % (plan,))
        failures += 1
    # recurrence suggestion
    plan2 = build_plan(diag, {"fail2ban": {"93.184.216.21": [999990]}}, now=1000000)
    if any("whitelist" in n for n in plan2["notes"]):
        print("PASS plan fail2ban recurrence note")
    else:
        print("FAIL plan fail2ban recurrence note: %r" % (plan2,))
        failures += 1

    # compromise scenario
    diag_c = dict(diag, deferred_count=150, hit_ips=[], hit_qids=[], hit_jails={},
                  accounts=["baduser@example.com"], client_ips=["93.184.216.77"])
    plan_c = build_plan(diag_c, {}, now=1000000)
    if (plan_c["case"] == "compromissione"
            and any("MailStatus disabled" in a for a in plan_c["actions"])
            and any("mailbox-save" in a for a in plan_c["actions"])
            and any("fail2ban-client set postfix-sasl-abuse banip 93.184.216.77" in a for a in plan_c["actions"])
            and not any("systemctl stop postfix" in a for a in plan_c["actions"])):
        print("PASS plan compromise (MailStatus=disabled + fail2ban banip, not postfix stop)")
    else:
        print("FAIL plan compromise: %r" % (plan_c,))
        failures += 1

    # dns/blacklist scenario
    diag_d = dict(diag, hit_ips=[], hit_qids=[], hit_jails={},
                  dns={"example.org": {"mx": "", "mxip": [], "spf": ""}},
                  blacklist={"zen.spamhaus.org": "127.0.0.2"})
    plan_d = build_plan(diag_d, {}, now=1000000)
    if plan_d["case"] == "dns_blacklist" and any("MX" in n or "blacklist" in n for n in plan_d["notes"]):
        print("PASS plan dns/blacklist")
    else:
        print("FAIL plan dns/blacklist: %r" % (plan_d,))
        failures += 1

    # generic scenario
    diag_g = dict(diag, hit_ips=[], hit_qids=[], hit_jails={})
    plan_g = build_plan(diag_g, {}, now=1000000)
    if plan_g["case"] == "generico" and plan_g["actions"] == ["postqueue -f"]:
        print("PASS plan generic")
    else:
        print("FAIL plan generic: %r" % (plan_g,))
        failures += 1

    # dry-run main flow (no ticket, no changes) with AUTOFIX_LOCAL disabled: force no diagnostics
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
            "NOTIFY_SERVICEDESC": "Mail.Flow",
            "NOTIFY_SERVICESTATE": "CRITICAL",
            "NOTIFY_SERVICEOUTPUT": "CRITICAL: 50 message(s) in queue, 50 deferred",
            "AUTOFIX_DRY_RUN": "1",
            "AUTOFIX_ATTEMPTS": "3",
            "AUTOFIX_RETRY_DELAY": "0",
            "AUTOFIX_LOG": tmp_path,
            "AUTOFIX_STATE_DIR": tmpdir,
            "AUTOFIX_SKIP_DIAG": "1",
        })
        main()
        content = open(tmp_path).read()
        if "DRY-RUN would create Ydea ticket" in content and "ATTEMPT " in content:
            print("PASS dry-run flow 3 attempts + ticket note logged")
        else:
            print("FAIL dry-run flow: %r" % content[:400])
            failures += 1
        if not os.path.exists(os.path.join(tmpdir, "mail_flow_state.json")):
            print("PASS dry-run does not write state")
        else:
            print("FAIL dry-run wrote state")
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
