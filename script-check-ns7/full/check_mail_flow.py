#!/usr/bin/env python3
"""check_mail_flow.py - CheckMK Local Check for mail queue health (NethServer 7)

Detects blocked/stuck mail delivery by inspecting the Postfix queue
(`postqueue -p`): number of deferred messages and age of the oldest deferred
message. Low-noise thresholds: only alerts when messages are really stuck.

Thresholds (anti-noise):

  deferred messages   WARN >= 50        CRIT >= 200
  oldest deferred     WARN >= 2 hours   CRIT >= 24 hours

Output:
  One service `Mail.Flow` with perfdata:
    queue, deferred, oldest_deferred_s

Deployment:
  cp check_mail_flow.py /usr/lib/check_mk_agent/local/check_mail_flow
  chmod +x /usr/lib/check_mk_agent/local/check_mail_flow

Requirements: NethServer 7 with Postfix (postqueue), Python 3.6+

Version: 1.0.0"""

import os
import re
import shutil
import subprocess
import sys
import time
from typing import Dict, List, Optional, Tuple

VERSION = "1.0.0"
SERVICE = "Mail.Flow"

WARN_DEFERRED = 50
CRIT_DEFERRED = 200
WARN_AGE_S = 7200      # 2 ore
CRIT_AGE_S = 86400     # 24 ore

HEADER_RE = re.compile(
    r"^([0-9A-Za-z]+)([*!]?)\s+(\d+)\s+"
    r"([A-Z][a-z]{2}\s+[A-Z][a-z]{2}\s+\d+\s+\d{2}:\d{2}:\d{2})\s+(.*)$"
)
ARRIVAL_RE = re.compile(
    r"([A-Z][a-z]{2})\s+([A-Z][a-z]{2})\s+(\d+)\s+(\d{2}):(\d{2}):(\d{2})"
)


# ---------------------------------------------------------------------------
# Queue parsing
# ---------------------------------------------------------------------------

def parse_arrival(text: str, now: float) -> Optional[float]:
    """Parse the arrival time printed by postqueue -p (no year).
    Uses the current year, falling back to the previous year for dates that
    would be in the future (December/January boundary)."""
    m = ARRIVAL_RE.search(text or "")
    if not m:
        return None
    _wd, mon, day, hh, mm, ss = m.groups()
    year = time.localtime(now).tm_year
    for y in (year, year - 1):
        try:
            t = time.strptime("%s %s %d %s:%s:%s" % (mon, day, y, hh, mm, ss),
                              "%b %d %Y %H:%M:%S")
            ts = time.mktime(t)
        except ValueError:
            continue
        if ts <= now + 86400:
            return ts
    return None


def parse_queue(output: str, now: Optional[float] = None) -> List[Dict[str, object]]:
    """Parse the output of `postqueue -p` into message dicts.

    Each message has: id, size, arrival (epoch or None), deferred (bool)."""
    if now is None:
        now = time.time()
    msgs: List[Dict[str, object]] = []
    cur: Optional[Dict[str, object]] = None
    for line in (output or "").splitlines():
        if not line.strip():
            continue
        if line.startswith("-Queue ID-") or line.startswith("Mail queue is empty"):
            continue
        if line.startswith("postqueue:") or line.startswith("mailq:"):
            continue
        m = HEADER_RE.match(line)
        if m:
            cur = {
                "id": m.group(1) + m.group(2),
                "size": int(m.group(3)),
                "arrival": parse_arrival(m.group(4), now),
                "deferred": False,
            }
            msgs.append(cur)
            continue
        if cur is not None:
            s = line.strip()
            if s.startswith("(") or "deferred" in s.lower():
                cur["deferred"] = True
    return msgs


def evaluate(msgs: List[Dict[str, object]], now: Optional[float] = None) -> Tuple[int, str, str]:
    """Evaluate queue messages and return (state, perfdata, message)."""
    if now is None:
        now = time.time()
    total = len(msgs)
    deferred = [m for m in msgs if m["deferred"]]
    dcount = len(deferred)
    ages = []
    for m in deferred:
        arr = m.get("arrival")
        if isinstance(arr, (int, float)):
            ages.append(now - arr)
    oldest = int(max(0, max(ages))) if ages else 0

    state = 0
    if dcount >= CRIT_DEFERRED or oldest >= CRIT_AGE_S:
        state = 2
    elif dcount >= WARN_DEFERRED or oldest >= WARN_AGE_S:
        state = 1

    perfdata = "queue=%d;;;0|deferred=%d;%d;%d;0|oldest_deferred_s=%d;%d;%d;0" % (
        total, dcount, WARN_DEFERRED, CRIT_DEFERRED,
        oldest, WARN_AGE_S, CRIT_AGE_S,
    )

    if total == 0:
        msg = "OK: mail queue empty"
    else:
        label = {0: "OK", 1: "WARNING", 2: "CRITICAL"}.get(state, "OK")
        msg = "%s: %d message(s) in queue, %d deferred, oldest deferred %ds" % (
            label, total, dcount, oldest
        )
    return state, perfdata, msg


# ---------------------------------------------------------------------------
# Command
# ---------------------------------------------------------------------------

def run_command(cmd: List[str], timeout: int = 10) -> Tuple[int, str, str]:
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


def find_postqueue() -> Optional[str]:
    found = shutil.which("postqueue")
    if found:
        return found
    for candidate in ("/usr/sbin/postqueue", "/usr/bin/postqueue"):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


# ---------------------------------------------------------------------------
# Self-test
# ---------------------------------------------------------------------------

def self_test() -> int:
    failures = 0
    now = 1797520000.0
    sample = (
        "-Queue ID-  --Size-- ----Arrival Time---- -Sender/Recipient-------\n"
        "A1B2C3D4E5*     1234 Thu Dec 17 15:00:00  sender@example.com\n"
        "(connect to mx.example.com[93.184.216.21]:25: Connection timed out)\n"
        "                                         rcpt@example.com\n"
        "F6G7H8I9J0       567 Thu Dec 17 14:00:00  sender@example.com\n"
        "                                         other@example.com\n"
    )
    msgs = parse_queue(sample, now)
    if len(msgs) == 2:
        print("PASS parse count=2")
    else:
        print("FAIL parse count=%d" % len(msgs))
        failures += 1
    if msgs and msgs[0]["deferred"] and not msgs[1]["deferred"]:
        print("PASS deferred detection")
    else:
        print("FAIL deferred detection: %r" % (msgs,))
        failures += 1
    empty_msgs = parse_queue("Mail queue is empty", now)
    if empty_msgs == []:
        print("PASS empty queue")
    else:
        print("FAIL empty queue")
        failures += 1
    st, _perf, msg = evaluate([], now)
    if st == 0 and "empty" in msg:
        print("PASS evaluate empty")
    else:
        print("FAIL evaluate empty: %s %s" % (st, msg))
        failures += 1
    stale = [{"id": "X", "size": 1, "arrival": now - 3 * 3600, "deferred": True}]
    st, _perf, _msg = evaluate(stale, now)
    if st == 1:
        print("PASS evaluate warn age")
    else:
        print("FAIL evaluate warn age: %s" % st)
        failures += 1
    very_stale = [{"id": "X", "size": 1, "arrival": now - 25 * 3600, "deferred": True}]
    st, _perf, _msg = evaluate(very_stale, now)
    if st == 2:
        print("PASS evaluate crit age")
    else:
        print("FAIL evaluate crit age: %s" % st)
        failures += 1
    return 1 if failures else 0


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> int:
    postqueue = find_postqueue()
    if not postqueue:
        print("3 %s - UNKNOWN: postqueue not found (Postfix installed?)" % SERVICE)
        return 0

    rc, out, err = run_command([postqueue, "-p"], timeout=10)
    if rc != 0 and "mail queue is empty" not in (out + " " + err).lower():
        print("2 %s - CRITICAL: postqueue -p failed: %s" % (SERVICE, (err or out)[:120]))
        return 0

    now = time.time()
    msgs = parse_queue(out, now)
    state, perfdata, msg = evaluate(msgs, now)
    print("%d %s %s - %s" % (state, SERVICE, perfdata, msg))
    return 0


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        sys.exit(self_test())
    sys.exit(main())
