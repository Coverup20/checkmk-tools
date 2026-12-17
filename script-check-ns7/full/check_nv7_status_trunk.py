#!/usr/bin/env python3
"""check_nv7_status_trunk.py - CheckMK Local Check for NethVoice NS7 trunk status

Monitor PJSIP trunk status on NethVoice for NethServer 7 (NS7).
NS7 equivalent of check_nv8_status_trunk.py: NethVoice is native (Asterisk 18
via nethserver-nethvoice14 / FreePBX), so the Asterisk CLI is executed directly
on the host (no runagent/podman).

NS7 NethVoice trunks are IP-based (e.g. Mediant gateway): they appear in
`asterisk -rx "pjsip show endpoints"` as endpoint blocks with an
`Identify`/`Match` entry (no outbound registration). Their status is derived
from the Contact status (Avail / Unavail / Unknown).

CheckMK Output:
  - One line per trunk (dedicated service for granularity in case of problems)
  - One overall summary line (NV7.Status.Trunks)

IP-based trunk contact states:
  Avail → Registered → OK (0)
  Unavail / Unavailable → Unavailable → CRITICAL (2)
  Unknown → Unknown → WARNING (1)

Deployment:
  cp check_nv7_status_trunk.py /usr/lib/check_mk_agent/local/check_nv7_status_trunk
  chmod +x /usr/lib/check_mk_agent/local/check_nv7_status_trunk

Requirements: NethServer 7 with NethVoice (Asterisk CLI available), Python 3.6+

Version: 1.2.0"""

import os
import re
import shutil
import subprocess
import sys
import time
from typing import Dict, List, Optional, Tuple

VERSION = "1.2.0"
SERVICE_PREFIX = "NV7.Status.Trunk"
SERVICE_SUMMARY = "NV7.Status.Trunks"
MODULE_LABEL = "ns7"

SCRIPT_TIMEOUT = 20  # secondi totali a disposizione dello script
_START = time.monotonic()

# Trunk states → CheckMK state (0=OK, 1=WARN, 2=CRIT, 3=UNKNOWN)
STATE_MAP: Dict[str, int] = {
    "Registered":  0,  # trunk IP-based raggiungibile (contatto Avail)
    "Unavailable": 2,  # trunk IP-based non raggiungibile
    "Unknown":     1,  # stato non determinabile
}

# Endpoint block in `pjsip show endpoints`
EP_RE = re.compile(
    r"^\s+Endpoint:\s+(\S+)\s+(.*?)\s+\d+\s+of\s+",
    re.IGNORECASE,
)
IDENT_RE = re.compile(r"^\s+Identify:\s+(\S+)", re.IGNORECASE)
MATCH_RE = re.compile(r"^\s+Match:\s+(\S+)", re.IGNORECASE)
CONTACT_RE = re.compile(r"^\s+Contact:\s+(\S+)\s+\S+\s+(\S+)", re.IGNORECASE)

ENDPOINT_AVAILABLE_STATES = {
    "not in use",
    "in use",
    "busy",
    "ringing",
    "ring",
    "on hold",
}


# ---------------------------------------------------------------------------
# Utilities
# ---------------------------------------------------------------------------

def elapsed() -> float:
    """Seconds elapsed since the script was started."""
    return time.monotonic() - _START


def run_command(cmd: List[str], timeout: int = 8) -> Tuple[int, str, str]:
    """Executes a command and returns (exit_code, stdout, stderr).
    Respect the SCRIPT_TIMEOUT global time budget."""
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
    """Converts a trunk name into a valid service name for CheckMK.
    - Remove prefix reg- / reg_
    - Replaces non-alphanumeric characters (including _ and -) with dots"""
    name = re.sub(r"^reg[-_]", "", name, flags=re.IGNORECASE)
    name = re.sub(r"[^a-zA-Z0-9]", ".", name)
    name = re.sub(r"\.{2,}", ".", name)  # collassa punti multipli
    return name.strip(".") or "trunk"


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
    """Run an Asterisk CLI command locally.

    Returns:
        Raw output (stdout) or None in case of serious error."""
    code, out, err = run_command(
        [asterisk_bin, "-rx", asterisk_cmd],
        timeout=10,
    )
    # Asterisk CLI can exit with code != 0 even with valid output;
    # we consider only timeout error (124) or command not found (127)
    if code in (124, 127):
        return None
    combined = (out + " " + err).lower()
    if "unable to connect to remote asterisk" in combined:
        return None
    return out


# ---------------------------------------------------------------------------
# Parsing IP-based trunks from `pjsip show endpoints`
# ---------------------------------------------------------------------------

def parse_ip_trunks(output: str) -> List[Dict[str, str]]:
    """Parse IP-based trunks from `asterisk -rx "pjsip show endpoints"`.

    An IP-based trunk (e.g. Mediant gateway) is an endpoint block containing an
    `Identify`/`Match` entry (it does not register with us) and a Contact
    pointing to the remote IP.

    Returns:
        List of dicts with keys: name, server, status
    """
    blocks: List[Dict[str, str]] = []
    current: Optional[Dict[str, str]] = None

    for line in output.splitlines():
        m = EP_RE.match(line)
        if m:
            current = {
                "name": m.group(1).split("/")[0],
                "endpoint_state": m.group(2).strip(),
                "contact_uri": "",
                "contact_status": "",
                "has_identify": "false",
                "match": "",
            }
            blocks.append(current)
            continue
        if current is None:
            continue

        if "<" in line:
            continue  # header line

        mi = IDENT_RE.match(line)
        if mi:
            current["has_identify"] = "true"
            continue

        mm = MATCH_RE.match(line)
        if mm:
            current["match"] = mm.group(1)
            continue

        mc = CONTACT_RE.match(line)
        if mc:
            current["contact_uri"] = mc.group(1)
            current["contact_status"] = mc.group(2)
            continue

    trunks: List[Dict[str, str]] = []
    for b in blocks:
        if b["has_identify"] != "true":
            continue
        name = b["name"]
        if name.lower() == "anonymous":
            continue

        contact_uri = b["contact_uri"]
        server = contact_uri
        if "/" in contact_uri:
            server = contact_uri.split("/", 1)[1]
        if not server:
            server = b["match"]

        cstatus = b["contact_status"].lower()
        estate = b["endpoint_state"].lower()
        if cstatus == "avail":
            status = "Registered"
        elif cstatus in ("unavail", "unavailable"):
            status = "Unavailable"
        elif cstatus == "unknown":
            status = "Unknown"
        elif estate in ENDPOINT_AVAILABLE_STATES:
            status = "Registered"
        elif "unavailable" in estate:
            status = "Unavailable"
        else:
            status = "Unknown"

        trunks.append({
            "name": name,
            "server": server,
            "status": status,
        })

    return trunks


# ---------------------------------------------------------------------------
# CheckMK state helpers
# ---------------------------------------------------------------------------

def get_state(status: str) -> int:
    """Returns CheckMK status for a trunk status (default: 1 WARN for unknown)."""
    return STATE_MAP.get(status, 1)


STATE_LABEL = {0: "OK", 1: "WARNING", 2: "CRITICAL", 3: "UNKNOWN"}


# ---------------------------------------------------------------------------
# Self-test
# ---------------------------------------------------------------------------

def self_test() -> int:
    failures = 0
    ep_sample = (
        " Endpoint:  <Endpoint/CID.....................................>  <State.....>  <Channels.>\n"
        "==========================================================================================\n"
        " Endpoint:  201/201                                              Not in use    0 of inf\n"
        "        Aor:  201                                                1\n"
        "      Contact:  201/sip:201@93.184.216.30:5060             1bf76241e0 Avail         2.127\n"
        " Endpoint:  TIMVOIP                                              Not in use    0 of inf\n"
        "        Aor:  TIMVOIP                                            0\n"
        "      Contact:  TIMVOIP/sip:93.184.216.100:5060            767f940e9d Avail        39.114\n"
        "   Identify:  TIMVOIP/TIMVOIP\n"
        "        Match: 93.184.216.100/32\n"
        " Endpoint:  anonymous                                            Unavailable   0 of inf\n"
    )
    ipt = parse_ip_trunks(ep_sample)
    if len(ipt) == 1 and ipt[0]["name"] == "TIMVOIP" and ipt[0]["status"] == "Registered":
        print("PASS ip trunk TIMVOIP")
    else:
        print("FAIL ip trunk: %r" % (ipt,))
        failures += 1
    if ipt and ipt[0]["server"] == "sip:93.184.216.100:5060":
        print("PASS ip trunk server")
    else:
        print("FAIL ip trunk server: %r" % (ipt[:1],))
        failures += 1
    if get_state("Registered") == 0 and get_state("Unavailable") == 2 and get_state("Unknown") == 1:
        print("PASS state mapping")
    else:
        print("FAIL state mapping")
        failures += 1
    if sanitize_name("TIM-VOIP_1") == "TIM.VOIP.1":
        print("PASS sanitize_name")
    else:
        print("FAIL sanitize_name(%r)" % sanitize_name("TIM-VOIP_1"))
        failures += 1
    down = ep_sample.replace("767f940e9d Avail", "767f940e9d Unavail").replace(
        "TIMVOIP                                              Not in use",
        "TIMVOIP                                              Unavailable",
    )
    ipt_down = parse_ip_trunks(down)
    if ipt_down and ipt_down[0]["status"] == "Unavailable":
        print("PASS ip trunk down -> Unavailable")
    else:
        print("FAIL ip trunk down: %r" % (ipt_down,))
        failures += 1
    if parse_ip_trunks("No objects found.") == []:
        print("PASS no objects found")
    else:
        print("FAIL no objects found")
        failures += 1
    return 1 if failures else 0


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> int:
    # --- 1. Check Asterisk available (NS7 NethVoice) ---
    asterisk_bin = find_asterisk()
    if not asterisk_bin:
        print(f"3 {SERVICE_SUMMARY} - UNKNOWN: asterisk not found, this script requires NethServer 7 with NethVoice")
        return 0

    # --- 2. Check Asterisk is running/reachable ---
    code, out, err = run_command([asterisk_bin, "-rx", "core show version"], timeout=10)
    if code in (124, 127) or "unable to connect to remote asterisk" in (out + " " + err).lower():
        print(f"2 {SERVICE_SUMMARY} - CRITICAL: Asterisk CLI not reachable (service down?)")
        return 0

    # --- 3. Collect IP-based trunks (Identify/Match in pjsip show endpoints) ---
    all_trunks: List[Dict[str, str]] = []
    ep_raw = run_asterisk_cmd(asterisk_bin, "pjsip show endpoints")
    if ep_raw is not None:
        for t in parse_ip_trunks(ep_raw):
            t["module"] = MODULE_LABEL
            all_trunks.append(t)

    modules_str = MODULE_LABEL

    # --- 4. No trunks found ---
    if not all_trunks:
        print(
            f"1 {SERVICE_SUMMARY} - WARNING: no PJSIP trunk configured "
            f"| modules={modules_str}"
        )
        return 0

    # --- 5. Output one line per trunk ---
    overall_state = 0
    registered_count = 0

    for trunk in all_trunks:
        state = get_state(trunk["status"])
        overall_state = max(overall_state, state)

        if state == 0:
            registered_count += 1

        svc_name = f"{SERVICE_PREFIX}.{sanitize_name(trunk['name'])}"

        # Shortened server URI: domain[:port] without sip:/sips:
        server = trunk["server"]
        server_clean = re.sub(r"^sips?:", "", server)          # remove schema
        server_clean = server_clean.split("@")[-1]              # host only (without user)
        server_clean = server_clean.split(";")[0].strip()       # remove SIP parameters

        mod = trunk.get("module", MODULE_LABEL)
        perfdata = f"registered={1 if state == 0 else 0};;;0;1"
        print(f"{state} {svc_name} {perfdata} - {trunk['status']} | server={server_clean} module={mod}")

    # --- 6. Summary line ---
    total = len(all_trunks)
    not_ok = total - registered_count

    if overall_state == 0:
        summary_msg = f"OK: all trunks registered ({registered_count}/{total})"
    elif overall_state == 1:
        summary_msg = f"WARNING: {registered_count}/{total} registered, {not_ok} with issues"
    else:
        summary_msg = f"CRITICAL: {registered_count}/{total} registered, {not_ok} with issues"

    summary_perfdata = f"registered_trunks={registered_count};;;0;{total}|total_trunks={total}"
    print(
        f"{overall_state} {SERVICE_SUMMARY} {summary_perfdata} - {summary_msg} "
        f"| modules={modules_str}"
    )

    return 0


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        sys.exit(self_test())
    sys.exit(main())
