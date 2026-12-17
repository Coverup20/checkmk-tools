#!/usr/bin/env python3
"""check_nv7_status_extensions.py - CheckMK Local Check for NethVoice NS7 extension status

Monitor PJSIP registration of extensions (endpoints) on NethVoice for NethServer 7
(NS7). NS7 equivalent of check_nv8_status_extensions.py: NethVoice is native
(Asterisk 18 via nethserver-nethvoice14 / FreePBX), so `asterisk -rx
"pjsip show endpoints"` is executed directly on the host (no runagent/podman).

CheckMK Output:
  - One row per NOT registered extension (for granular drilldown in CheckMK)
  - An NV7.Status.Extensions summary line with total counts

PJSIP endpoint states:
  Not in use → registered, no active calls (OK)
  In use → registered, call in progress (OK)
  Ringing → recorded, ringing (OK)
  Busy → registered, busy (OK)
  On Hold → registered, waiting (OK)
  Unavailable → NOT registered (no contact) (WARN/CRIT)
  Invalid → configuration error (WARN)
  Unknown → unknown status (WARN)

Thresholds (configurable):
  WARN if >WARN_PCT% of extensions not registered (default: 10%)
  CRIT if >CRIT_PCT% of extensions not registered (default: 30%)

Deployment:
  cp check_nv7_status_extensions.py /usr/lib/check_mk_agent/local/check_nv7_status_extensions
  chmod +x /usr/lib/check_mk_agent/local/check_nv7_status_extensions

Requirements: NethServer 7 with NethVoice (Asterisk CLI available), Python 3.6+

Version: 1.0.0"""

import os
import re
import shutil
import subprocess
import sys
import time
from typing import Dict, List, Optional, Tuple

VERSION = "1.0.0"
SERVICE_SUMMARY = "NV7.Status.Extensions"
SERVICE_EXT = "NV7.Status.Extension"
MODULE_LABEL = "ns7"

SCRIPT_TIMEOUT = 25       # secondi totali budget
WARN_PCT = 10             # % interni non registrati → WARNING
CRIT_PCT = 30             # % interni non registrati → CRITICAL

_START = time.monotonic()

# Endpoint states indicating active registration
REGISTERED_STATES = {
    "not in use",
    "in use",
    "ringing",
    "ring",
    "busy",
    "on hold",
}

# Regex for Endpoint line in the output of `pjsip show endpoints`
# Formato: "  Endpoint:  <name/cid>  <state>  <N of M>"
# Example: "Endpoint: 100 Not in use 0 of inf"
#          "  Endpoint:  200/200              Unavailable   0 of inf"
ENDPOINT_RE = re.compile(
    r"^\s+Endpoint:\s+(\S+)\s+(.*?)\s+\d+\s+of\s+",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Utilities
# ---------------------------------------------------------------------------

def elapsed() -> float:
    return time.monotonic() - _START


def run_command(cmd: List[str], timeout: int = 8) -> Tuple[int, str, str]:
    """Executes a command within the global time budget."""
    try:
        remaining = max(1, int(SCRIPT_TIMEOUT - elapsed()))
        effective = min(timeout, remaining)
        result = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            timeout=effective,
        )
        return result.returncode, result.stdout.strip(), result.stderr.strip()
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"
    except FileNotFoundError:
        return 127, "", "command not found"
    except Exception as exc:
        return 1, "", str(exc)


def sanitize_name(name: str) -> str:
    """Converts an extension name to CheckMK service name dot format."""
    # Rimuove suffisso /CID (es: "200/200" → "200")
    name = name.split("/")[0]
    name = re.sub(r"[^a-zA-Z0-9]", ".", name)
    name = re.sub(r"\.{2,}", ".", name)
    return name.strip(".") or "ext"


# ---------------------------------------------------------------------------
# Local Asterisk discovery (NS7 native)
# ---------------------------------------------------------------------------

def find_asterisk() -> Optional[str]:
    """Returns the path of the local Asterisk CLI binary (or None)."""
    found = shutil.which("asterisk")
    if found:
        return found
    for candidate in ("/usr/sbin/asterisk", "/usr/bin/asterisk"):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def run_asterisk_cmd(asterisk_bin: str, asterisk_cmd: str) -> Optional[str]:
    """Executes an Asterisk CLI command locally. Return stdout or None on serious error."""
    code, out, err = run_command(
        [asterisk_bin, "-rx", asterisk_cmd],
        timeout=10,
    )
    if code in (124, 127):
        return None
    if "unable to connect to remote asterisk" in (out + " " + err).lower():
        return None
    return out


# ---------------------------------------------------------------------------
# Parsing `pjsip show endpoints`
# ---------------------------------------------------------------------------

def parse_endpoints(output: str) -> List[Dict[str, object]]:
    """Parse the output of `pjsip show endpoints`.
    Returns list of dicts with:
      name - endpoint name (without CID)
      state - raw state (lowercase)
      registered - True if registered with active contact"""
    endpoints: List[Dict[str, object]] = []
    for line in output.splitlines():
        m = ENDPOINT_RE.match(line)
        if not m:
            continue

        raw_name = m.group(1).strip()
        raw_state = m.group(2).strip()
        state_lc = raw_state.lower()

        # Skip endpoints that appear to be trunk or system endpoints
        base_name = raw_name.split("/")[0]
        if any(kw in base_name.lower() for kw in ("trunk", "reg-", "reg_", "sip:", "anonymous")):
            continue

        # Skip non-endpoint entries (headers, separators, counts)
        if not re.match(r"^[a-zA-Z0-9]", base_name):
            continue

        registered = state_lc in REGISTERED_STATES

        endpoints.append({
            "name": base_name,
            "raw_name": raw_name,
            "state": raw_state,
            "registered": registered,
        })

    return endpoints


# ---------------------------------------------------------------------------
# Self-test
# ---------------------------------------------------------------------------

def self_test() -> int:
    failures = 0
    sample = (
        " Endpoint:  <Endpoint/CID.....................................>  <State.....>  <Channels.>\n"
        "==========================================================================================\n"
        " Endpoint:  201/201                                              Not in use    0 of inf\n"
        " Endpoint:  207/207                                              Unavailable   0 of inf\n"
        " Endpoint:  999/999                                              Unavailable   0 of inf\n"
        " Endpoint:  anonymous                                            Unavailable   0 of inf\n"
    )
    eps = parse_endpoints(sample)
    if len(eps) == 3:
        print("PASS parse count=3")
    else:
        print("FAIL parse count=%d" % len(eps))
        failures += 1
    reg = [e for e in eps if e["registered"]]
    unreg = [e for e in eps if not e["registered"]]
    if len(reg) == 1 and len(unreg) == 2:
        print("PASS registered/unregistered split")
    else:
        print("FAIL registered=%d unregistered=%d" % (len(reg), len(unreg)))
        failures += 1
    if sanitize_name("207/207") == "207" and sanitize_name("20_7") == "20.7":
        print("PASS sanitize_name")
    else:
        print("FAIL sanitize_name")
        failures += 1
    if parse_endpoints("No objects found.") == []:
        print("PASS no endpoints")
    else:
        print("FAIL no endpoints")
        failures += 1
    return 1 if failures else 0


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> int:
    # Prerequisiti
    asterisk_bin = find_asterisk()
    if not asterisk_bin:
        print(f"3 {SERVICE_SUMMARY} - UNKNOWN: asterisk not found, this script requires NethServer 7 with NethVoice")
        return 0

    code, out, err = run_command([asterisk_bin, "-rx", "core show version"], timeout=10)
    if code in (124, 127) or "unable to connect to remote asterisk" in (out + " " + err).lower():
        print(f"2 {SERVICE_SUMMARY} - CRITICAL: Asterisk CLI not reachable (service down?)")
        return 0

    output = run_asterisk_cmd(asterisk_bin, "pjsip show endpoints")
    if not output or not output.strip():
        print(f"2 {SERVICE_SUMMARY} - CRITICAL: no output from pjsip show endpoints")
        return 0

    all_endpoints = parse_endpoints(output)
    modules_checked = [MODULE_LABEL]
    for ep in all_endpoints:
        ep["module"] = MODULE_LABEL

    if not all_endpoints:
        print(
            f"1 {SERVICE_SUMMARY} - WARNING: no PJSIP extension found "
            f"| modules={','.join(modules_checked) or 'none'}"
        )
        return 0

    total = len(all_endpoints)
    registered = [e for e in all_endpoints if e["registered"]]
    unreg = [e for e in all_endpoints if not e["registered"]]
    reg_count = len(registered)
    unreg_count = len(unreg)
    unreg_pct = (unreg_count / total * 100) if total > 0 else 0.0

    # One CRIT line for each unregistered extension → separate service → individual notification
    for ep in unreg:
        svc = f"{SERVICE_EXT}.{sanitize_name(str(ep['name']))}"
        print(f"2 {svc} registered=0;;;0;1 - Unregistered | name={ep['name']} state={ep['state']} module={ep['module']}")

    # Concise summary (counts only)
    if unreg_count == 0:
        overall = 0
        msg = f"OK: all {total} extensions registered"
    elif unreg_pct >= CRIT_PCT:
        overall = 2
        msg = f"CRITICAL: {reg_count}/{total} registered, {unreg_count} unregistered ({unreg_pct:.0f}%)"
    elif unreg_pct >= WARN_PCT:
        overall = 1
        msg = f"WARNING: {reg_count}/{total} registered, {unreg_count} unregistered ({unreg_pct:.0f}%)"
    else:
        overall = 0
        msg = f"OK: {reg_count}/{total} registered, {unreg_count} unregistered ({unreg_pct:.0f}%)"

    perf = f"registered={reg_count};;;0;{total}|unregistered={unreg_count};;;0;{total}|total={total}"
    modules_str = ",".join(modules_checked)
    print(f"{overall} {SERVICE_SUMMARY} {perf} - {msg} | modules={modules_str}")

    return 0


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        sys.exit(self_test())
    sys.exit(main())
