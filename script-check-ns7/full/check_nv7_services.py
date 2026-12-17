#!/usr/bin/env python3
"""check_nv7_services.py - CheckMK Local Check for NethVoice NS7 core services

Monitors the core systemd services of NethVoice for NethServer 7 (NS7)
(native Asterisk 18 / FreePBX 14 / MariaDB / NethVoice queues daemon).

One dedicated CheckMK service per unit:
  NV7.Service.asterisk
  NV7.Service.httpd-fpbx
  NV7.Service.mysqld
  NV7.Service.nethvoice-alerts

States:
  active       -> OK (0)
  inactive/failed -> CRITICAL (2)
  unknown/missing unit -> UNKNOWN (3)

Deployment:
  cp check_nv7_services.py /usr/lib/check_mk_agent/local/check_nv7_services
  chmod +x /usr/lib/check_mk_agent/local/check_nv7_services

Requirements: NethServer 7 with NethVoice (systemd units), Python 3.6+

Version: 1.0.0"""

import subprocess
import sys
from typing import List, Tuple

VERSION = "1.0.0"
SERVICE_PREFIX = "NV7.Service"
SERVICES = ("asterisk", "httpd-fpbx", "mysqld", "nethvoice-alerts")


def run_command(cmd: List[str], timeout: int = 5) -> Tuple[int, str, str]:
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


def classify(status_text: str) -> Tuple[int, str]:
    """Map systemctl is-active output to (CheckMK state, message)."""
    st = (status_text or "").strip().lower()
    if st == "active":
        return 0, "running"
    if st in ("inactive", "failed", "deactivating", "activating"):
        return 2, "not running (%s)" % st
    return 3, "unknown state (%s)" % (st or "empty")


def check_unit(name: str) -> Tuple[int, str]:
    rc, out, err = run_command(["systemctl", "is-active", name])
    text = out or err or ""
    if rc == 127:
        return 3, "systemctl not found"
    if rc == 124:
        return 3, "timeout"
    return classify(text)


# ---------------------------------------------------------------------------
# Self-test
# ---------------------------------------------------------------------------

def self_test() -> int:
    failures = 0
    if classify("active")[0] == 0:
        print("PASS active -> OK")
    else:
        print("FAIL active mapping")
        failures += 1
    if classify("inactive")[0] == 2 and classify("failed")[0] == 2:
        print("PASS inactive/failed -> CRITICAL")
    else:
        print("FAIL inactive/failed mapping")
        failures += 1
    if classify("unknown")[0] == 3 and classify("")[0] == 3:
        print("PASS unknown/empty -> UNKNOWN")
    else:
        print("FAIL unknown mapping")
        failures += 1
    return 1 if failures else 0


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> int:
    if not SERVICES:
        print("3 %s - UNKNOWN: no services configured" % SERVICE_PREFIX)
        return 0
    for name in SERVICES:
        state, msg = check_unit(name)
        print("%d %s.%s - %s" % (state, SERVICE_PREFIX, name, msg))
    return 0


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        sys.exit(self_test())
    sys.exit(main())
