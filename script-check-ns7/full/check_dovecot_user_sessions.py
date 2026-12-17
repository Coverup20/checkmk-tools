#!/usr/bin/env python3
"""check_dovecot_user_sessions.py - CheckMK Local Check for Dovecot sessions per user

Detects when a mail user reaches the maximum number of Dovecot sessions
(`mail_max_userip_connections`), a common cause of generic WebTop login
failures. Reads active connections per user AND per IP from `doveadm who -1`
(Dovecot limit is per user+IP; WebTop account sharing makes the aggregate
per-user count misleading) and the limits from `doveconf -n` (global value and
the `remote 127.0.0.1 { ... }` override used by WebTop on localhost).

Output:
  - `Dovecot-User-sessions` summary line with separate webtop/client counters
  - one `Dovecot-User-sessions.webtop.<user>` (ip 127.0.0.1, limit 250) and
    `Dovecot-User-sessions.client.<user>@<ip>` (other IPs, limit 50) service
    for EVERY active user+IP pair (state OK/WARN/CRIT) so the dashboard always
    shows how sessions are distributed. For WebTop services the output shows
    the real client login IP read from /var/log/webtop/webtop_auth.log
    (LOGIN_SUCCESS/LOGOUT/SESSION_EXPIRED), not 127.0.0.1.

Deployment:
  cp check_dovecot_user_sessions.py /usr/lib/check_mk_agent/local/check_dovecot_user_sessions
  chmod +x /usr/lib/check_mk_agent/local/check_dovecot_user_sessions

Requirements: NethServer 7 with Dovecot (doveadm/doveconf), Python 3.6+

Version: 1.5.1"""

import math
import os
import re
import subprocess
import sys
from typing import Dict, List, Optional, Tuple

VERSION = "1.5.1"
SERVICE = "Dovecot-User-sessions"
PER_USER_PREFIX = "Dovecot-User-sessions"
LOCAL_IPS = {"127.0.0.1", "::1", "::ffff:127.0.0.1"}
WARN_PCT = 80
CRIT_PCT = 100

ROW_RE = re.compile(r"^(\S+)\s+(\d+)\s+\S+\s+\([^)]*\)\s+\(([^)]*)\)")


def run_command(cmd: List[str], timeout: int = 8) -> Tuple[int, str, str]:
    try:
        result = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            timeout=timeout,
        )
        return result.returncode, result.stdout.strip(), result.stderr.strip()
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"
    except FileNotFoundError:
        return 127, "", "command not found"
    except Exception as exc:
        return 1, "", str(exc)


def parse_limits(doveconf_output: str) -> Tuple[int, int]:
    """Return (default_limit, local_limit) for mail_max_userip_connections."""
    default_limit = 50
    local_limit = 50
    in_remote_local = False
    found_default = False
    depth = 0
    for line in (doveconf_output or "").splitlines():
        s = line.strip()
        if s.startswith("remote 127.0.0.1") and s.endswith("{"):
            in_remote_local = True
            depth = 1
            continue
        if in_remote_local:
            if "mail_max_userip_connections" in s and "=" in s:
                try:
                    local_limit = int(s.split("=", 1)[1].strip())
                except ValueError:
                    pass
            if s == "}":
                in_remote_local = False
            continue
        if "mail_max_userip_connections" in s and "=" in s and line[:1] not in (" ", "\t"):
            if not found_default:
                try:
                    default_limit = int(s.split("=", 1)[1].strip())
                    found_default = True
                except ValueError:
                    pass
    return default_limit, local_limit


def parse_who(who_output: str) -> List[Dict[str, object]]:
    """Parse `doveadm who -1` into per (user, ip) rows: {user, ip, count}."""
    counts = {}
    for line in (who_output or "").splitlines():
        s = line.strip()
        if not s or s.startswith("username"):
            continue
        parts = s.split()
        if len(parts) < 4:
            continue
        user = parts[0]
        ip = parts[-1]
        key = (user, ip)
        counts[key] = counts.get(key, 0) + 1
    rows = []
    for (user, ip), cnt in counts.items():
        rows.append({"user": user, "ip": ip, "count": cnt})
    return rows


def session_kind(ip: str) -> str:
    """WebTop sessions come from localhost; everything else is a mail client."""
    return "webtop" if str(ip) in LOCAL_IPS else "client"


def evaluate(rows: List[Dict[str, object]], default_limit: int, local_limit: int,
             webtop_clients=None):
    """Return summary state/perfdata/message and list of per user+IP alerts."""
    webtop_clients = webtop_clients or {}
    users = len(set(str(r["user"]) for r in rows))
    total = sum(int(r["count"]) for r in rows)
    webtop_total = sum(int(r["count"]) for r in rows if session_kind(r["ip"]) == "webtop")
    client_total = total - webtop_total
    alerts = []
    max_ratio = 0.0
    max_count = 0
    max_limit = default_limit or 50
    for r in rows:
        user = str(r["user"])
        ip = str(r["ip"])
        count = int(r["count"])
        limit = local_limit if ip in LOCAL_IPS else default_limit
        if limit <= 0:
            limit = 50
        warn_at = int(math.ceil(limit * WARN_PCT / 100.0))
        crit_at = int(math.ceil(limit * CRIT_PCT / 100.0))
        ratio = float(count) / limit
        if ratio > max_ratio:
            max_ratio = ratio
            max_count = count
            max_limit = limit
        state = 0
        if count >= crit_at:
            state = 2
        elif count >= warn_at:
            state = 1
        alerts.append({
            "state": state,
            "user": user,
            "ip": ip,
            "kind": session_kind(ip),
            "count": count,
            "limit": limit,
            "warn_at": warn_at,
            "crit_at": crit_at,
            "clients": webtop_clients_for_user(user, webtop_clients) if session_kind(ip) == "webtop" else [],
        })
    overall = 0
    if max_ratio >= CRIT_PCT / 100.0:
        overall = 2
    elif max_ratio >= WARN_PCT / 100.0:
        overall = 1
    perf = "users=%d;;;0|sessions=%d;;;0|sessions_webtop=%d;;;0|sessions_client=%d;;;0|max_sessions=%d;%d;%d;0" % (
        users, total, webtop_total, client_total, max_count,
        int(math.ceil(max_limit * WARN_PCT / 100.0)),
        int(math.ceil(max_limit * CRIT_PCT / 100.0)),
    )
    worst = ""
    hot = [x for x in alerts if x["state"] > 0]
    if hot:
        a0 = sorted(hot, key=lambda x: float(x["count"]) / x["limit"], reverse=True)[0]
        login = ",".join(a0.get("clients") or []) or "-"
        worst = " worst user=%s ip=%s sessions=%d/%d login=%s" % (
            a0["user"], a0["ip"], a0["count"], a0["limit"], login)
    if not rows:
        msg = "OK: no active Dovecot sessions"
    elif overall == 0:
        msg = "OK: %d users, %d sessions (webtop %d, client %d), max %d/%d" % (
            users, total, webtop_total, client_total, max_count, max_limit)
    elif overall == 1:
        msg = "WARNING: %d users, %d sessions (webtop %d, client %d), max %d/%d%s" % (
            users, total, webtop_total, client_total, max_count, max_limit, worst)
    else:
        msg = "CRITICAL: %d users, %d sessions (webtop %d, client %d), max %d/%d (limite raggiunto)%s" % (
            users, total, webtop_total, client_total, max_count, max_limit, worst)
    return overall, perf, msg, alerts


WEBTOP_AUTH_LOG = "/var/log/webtop/webtop_auth.log"
WEBTOP_LOG_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} \S+\s+.*? (\S+): "
    r"client=(\S+) profile=(\S+) action=(\S+)"
)


def parse_webtop_clients(log_path: str = WEBTOP_AUTH_LOG) -> Dict[str, List[str]]:
    """Return {profile: [client ips]} from active WebTop auth sessions."""
    active = {}
    try:
        with open(log_path, "r", errors="replace") as fh:
            for line in fh:
                m = WEBTOP_LOG_RE.match(line)
                if not m:
                    continue
                sid, client, profile, action = m.groups()
                if action in ("LOGIN_SUCCESS", "AUTHENTICATED"):
                    active[sid] = (profile, client)
                elif action in ("SESSION_EXPIRED", "LOGOUT"):
                    active.pop(sid, None)
    except OSError:
        return {}
    out = {}
    for sid, (profile, client) in active.items():
        out.setdefault(profile, []).append(client)
    return {p: sorted(set(ips)) for p, ips in out.items()}


def webtop_clients_for_user(user: str, wc: Dict[str, List[str]]) -> List[str]:
    """Match WebTop profile (e.g. user@NethServer) to Dovecot username by
    local-part when exact match is not present."""
    if user in wc:
        return wc[user]
    lp = user.split("@", 1)[0].lower()
    ips = []
    for prof, cips in wc.items():
        if prof.split("@", 1)[0].lower() == lp:
            ips.extend(cips)
    return sorted(set(ips))


def self_test() -> int:
    failures = 0
    conf = (
        "mail_max_userip_connections = 50\n"
        "remote 127.0.0.1 {\n"
        "  mail_max_userip_connections = 250\n"
        "}\n"
    )
    d, l = parse_limits(conf)
    if d == 50 and l == 250:
        print("PASS parse_limits")
    else:
        print("FAIL parse_limits: %d %d" % (d, l))
        failures += 1
    who = (
        "username                                     proto pid   ip           \n"
        "alice@example.com   imap  1 93.184.216.5  \n"
        "alice@example.com   imap  2 93.184.216.5  \n"
        "alice@example.com   imap  3 127.0.0.1  \n"
        "bob@example.com     imap  4 127.0.0.1  \n"
    )
    rows = parse_who(who)
    alice_remote = [r for r in rows if r["user"] == "alice@example.com" and r["ip"] == "93.184.216.5"]
    alice_local = [r for r in rows if r["user"] == "alice@example.com" and r["ip"] == "127.0.0.1"]
    if len(rows) == 3 and alice_remote and alice_remote[0]["count"] == 2 and alice_local and alice_local[0]["count"] == 1:
        print("PASS parse_who per user+ip")
    else:
        print("FAIL parse_who per user+ip: %r" % (rows,))
        failures += 1
    if session_kind("127.0.0.1") == "webtop" and session_kind("93.184.216.5") == "client":
        print("PASS session_kind webtop vs client")
    else:
        print("FAIL session_kind")
        failures += 1
    rows_warn = [{"user": "alice@example.com", "ip": "93.184.216.5", "count": 41}]
    state, _perf, _msg, alerts = evaluate(rows_warn, 50, 250)
    if state == 1 and len(alerts) == 1 and alerts[0]["ip"] == "93.184.216.5" and alerts[0]["state"] == 1 and alerts[0]["kind"] == "client":
        print("PASS evaluate warn user+ip")
    else:
        print("FAIL evaluate warn user+ip: %s %r" % (state, alerts))
        failures += 1
    rows_split = [
        {"user": "bob@example.com", "ip": "93.184.216.5", "count": 45},
        {"user": "bob@example.com", "ip": "93.184.216.6", "count": 45},
    ]
    state, _perf, _msg, alerts = evaluate(rows_split, 50, 250)
    if state == 1 and len(alerts) == 2 and alerts[0]["limit"] == 50:
        print("PASS evaluate per-IP limit not aggregate")
    else:
        print("FAIL evaluate per-IP limit: %s %r" % (state, alerts))
        failures += 1
    rows2 = [{"user": "bob@example.com", "ip": "127.0.0.1", "count": 250}]
    state, _perf, _msg, alerts = evaluate(rows2, 50, 250)
    if state == 2 and alerts and alerts[0]["state"] == 2 and alerts[0]["kind"] == "webtop":
        print("PASS evaluate crit local limit 250")
    else:
        print("FAIL evaluate crit local limit: %s %r" % (state, alerts))
        failures += 1
    import tempfile as _tf
    tmp = _tf.NamedTemporaryFile(mode="w", suffix=".log", delete=False)
    tmp.write(
        "2026-12-17 16:13:54 [INFO ] [webtop][webtop:core] AAA: client=93.184.216.34 profile=u@example.com action=LOGIN_SUCCESS\n"
        "2026-12-17 16:14:00 [DEBUG] [webtop][webtop:core] AAA: client=93.184.216.34 profile=u@example.com action=AUTHENTICATED\n"
        "2026-12-17 16:15:00 [INFO ] [webtop][webtop:core] BBB: client=93.184.216.9 profile=v@example.com action=LOGIN_SUCCESS\n"
        "2026-12-17 16:16:00 [INFO ] [webtop][webtop:core] BBB: client=93.184.216.9 profile=v@example.com action=LOGOUT\n"
    )
    tmp.close()
    try:
        wc = parse_webtop_clients(tmp.name)
        if wc.get("u@example.com") == ["93.184.216.34"] and "v@example.com" not in wc:
            print("PASS parse_webtop_clients active session")
        else:
            print("FAIL parse_webtop_clients: %r" % (wc,))
            failures += 1
        if webtop_clients_for_user("u@example.com", {"u@NethServer": ["93.184.216.34"]}) == ["93.184.216.34"]:
            print("PASS webtop localpart match")
        else:
            print("FAIL webtop localpart match")
            failures += 1
    finally:
        try:
            os.unlink(tmp.name)
        except OSError:
            pass
    return 1 if failures else 0


def main() -> int:
    rc, out, err = run_command(["doveadm", "who", "-1"])
    if rc != 0:
        print("3 %s - UNKNOWN: doveadm who failed: %s" % (SERVICE, (err or out)[:120]))
        return 0
    rc2, conf, _ = run_command(["doveconf", "-n"])
    default_limit, local_limit = parse_limits(conf) if rc2 == 0 else (50, 50)
    rows = parse_who(out)
    wt_clients = parse_webtop_clients()
    state, perf, msg, alerts = evaluate(rows, default_limit, local_limit, wt_clients)
    print("%d %s %s - %s" % (state, SERVICE, perf, msg))
    for a in alerts:
        u = a["user"]
        ip = a["ip"]
        kind = a["kind"]
        warn_at, crit_at = a["warn_at"], a["crit_at"]
        up = "sessions=%d;%d;%d;0;%d" % (a["count"], warn_at, crit_at, a["limit"])
        st = a["state"]
        text = "OK" if st == 0 else ("WARNING" if st == 1 else "CRITICAL")
        if kind == "webtop":
            svc = "%s.webtop.%s" % (PER_USER_PREFIX, u)
            label = "WebTop"
            clients = a.get("clients") or []
            src = ("login da " + ", ".join(clients)) if clients else ""
        else:
            svc = "%s.client.%s@%s" % (PER_USER_PREFIX, u, ip)
            label = "client"
            src = "da %s" % ip
        print("%d %s %s - %s: %d/%d sessioni Dovecot %s per %s %s" % (
            st, svc, up, text, a["count"], a["limit"], label, u, src))
    return 0


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        sys.exit(self_test())
    sys.exit(main())
