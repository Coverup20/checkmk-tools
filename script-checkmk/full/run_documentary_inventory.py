#!/usr/bin/python3
#
# Copyright (C) 2025 Nethesis S.r.l.
# SPDX-License-Identifier: GPL-2.0-only
#

"""Monthly documentary hardware/software inventory exporter for Checkmk.

Runs check_documentary_inventory.py to produce the JSON/PDF/CSV report and,
after a successful run, emails the generated PDF through the system `mail`
binary when DOCUMENTARY_MAIL_TO is set.

Environment:
  DOCUMENTARY_MAIL_TO       recipient address; empty disables sending
  DOCUMENTARY_MAIL_FROM     sender address (default documentary-inventory@localhost)
  DOCUMENTARY_MAIL_SUBJECT  subject prefix (default Inventario hardware e software)
  DOCUMENTARY_MAIL_ENABLED  set to 0 to explicitly disable sending
  DOCUMENTARY_MAIL_BIN      path to GNU Mailutils mail binary (default /usr/bin/mail)
  DOCUMENTARY_CLIENT        client name shown on the PDF cover (default site name)
"""

import json
import os
import shutil
import subprocess
import sys

VERSION = "0.2.2"
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
SITE_ROOT = os.environ.get("OMD_ROOT") or os.path.abspath(os.path.join(SCRIPT_DIR, "..", "..", ".."))
SITE_NAME = os.environ.get("OMD_SITE") or os.path.basename(SITE_ROOT)
EXPORTER = os.path.join(SCRIPT_DIR, "check_documentary_inventory.py")
OUT_DIR = os.path.join(SITE_ROOT, "var", "documentary_inventory", "monthly")
DIRECT_COLLECTION_DIR = os.path.join(SITE_ROOT, "var", "documentary_inventory", "direct-collection")
IGNORE_HOSTS = "punch-tunnels,Nsec8-Stable,pietrelli-77,srv-gsrmonitor,srv-monitoring-sp,box-lab00,mr-gray,nb-marzio-0625,ns-lab00,proxmox-home,FW-Laboratorio"
KEEP_RUNS = 13
MAX_SOURCE_AGE_HOURS = 840

DEFAULT_MAIL_FROM = "documentary-inventory@localhost"
DEFAULT_MAIL_SUBJECT = "Inventario hardware e software"
MAIL_TIMEOUT = 120
DEFAULT_MAIL_BIN = "/usr/bin/mail"


def previous_inventory():
    latest = os.path.join(OUT_DIR, "LATEST")
    if not os.path.isfile(latest):
        return None
    with open(latest, encoding="utf-8") as pointer:
        run_id = pointer.readline().strip()
    if not run_id:
        return None
    inventory = os.path.join(OUT_DIR, "runs", run_id, "inventory.json")
    return inventory if os.path.isfile(inventory) else None


def prune_runs():
    runs_dir = os.path.join(OUT_DIR, "runs")
    if not os.path.isdir(runs_dir):
        return 0, 0
    runs = sorted(
        (entry.path for entry in os.scandir(runs_dir) if entry.is_dir(follow_symlinks=False)),
        key=os.path.basename, reverse=True,
    )
    root = os.path.realpath(runs_dir) + os.sep
    pruned = 0
    for path in runs[KEEP_RUNS:]:
        if not os.path.realpath(path).startswith(root):
            continue
        shutil.rmtree(path)
        print(f"Pruned: {path}")
        pruned += 1
    return min(len(runs), KEEP_RUNS), pruned


def latest_run_id():
    latest = os.path.join(OUT_DIR, "LATEST")
    if not os.path.isfile(latest):
        return ""
    try:
        with open(latest, encoding="utf-8") as pointer:
            return pointer.readline().strip()
    except OSError:
        return ""


def find_pdf(run_dir):
    preferred = os.path.join(run_dir, "inventario.pdf")
    if os.path.isfile(preferred):
        return preferred
    if os.path.isdir(run_dir):
        for name in sorted(os.listdir(run_dir)):
            if name.lower().endswith(".pdf"):
                candidate = os.path.join(run_dir, name)
                if os.path.isfile(candidate):
                    return candidate
    return None


def inventory_stats(inventory_path):
    """Return (host_count, missing_count) from inventory.json, None if absent."""
    host_count = None
    missing_count = None
    try:
        with open(inventory_path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return host_count, missing_count
    if not isinstance(data, dict):
        return host_count, missing_count
    counts = data.get("counts")
    if isinstance(counts, dict):
        if isinstance(counts.get("hosts_in_scope"), int):
            host_count = counts["hosts_in_scope"]
        if isinstance(counts.get("inventory_missing"), int):
            missing_count = counts["inventory_missing"]
    hosts = data.get("hosts")
    if isinstance(hosts, list):
        if host_count is None:
            host_count = len(hosts)
        if missing_count is None:
            missing_count = 0
            for record in hosts:
                if not isinstance(record, dict):
                    continue
                status = (record.get("inventory") or {}).get("status")
                if status == "missing":
                    missing_count += 1
    return host_count, missing_count


def send_inventory_mail():
    mail_to = os.environ.get("DOCUMENTARY_MAIL_TO", "").strip()
    if not mail_to:
        print("Mail: disabled (DOCUMENTARY_MAIL_TO empty)")
        return 0
    if os.environ.get("DOCUMENTARY_MAIL_ENABLED", "1").strip() == "0":
        print("Mail: disabled (DOCUMENTARY_MAIL_ENABLED=0)")
        return 0

    run_id = latest_run_id()
    if not run_id:
        print(f"ERROR: cannot determine run id from {os.path.join(OUT_DIR, 'LATEST')}", file=sys.stderr)
        return 1
    run_dir = os.path.join(OUT_DIR, "runs", run_id)
    pdf_path = find_pdf(run_dir)
    if not pdf_path:
        print(f"ERROR: no PDF found in run directory: {run_dir}", file=sys.stderr)
        return 1

    host_count, missing_count = inventory_stats(os.path.join(run_dir, "inventory.json"))
    lines = [
        "Buongiorno,",
        "",
        "l'inventario hardware e software e' stato generato.",
        f"Run ID: {run_id}",
    ]
    if host_count is not None:
        lines.append(f"Host: {host_count}")
    if missing_count is not None:
        lines.append(f"Host senza inventario: {missing_count}")
    lines.append(f"PDF: {os.path.basename(pdf_path)}")
    lines.append("")
    lines.append("Il PDF dell'inventario e' in allegato.")
    body = "\n".join(lines) + "\n"

    sender = os.environ.get("DOCUMENTARY_MAIL_FROM", "").strip() or DEFAULT_MAIL_FROM
    subject_prefix = os.environ.get("DOCUMENTARY_MAIL_SUBJECT", "").strip() or DEFAULT_MAIL_SUBJECT
    subject = f"{subject_prefix} - {run_id}"
    mail_bin = os.environ.get("DOCUMENTARY_MAIL_BIN", "").strip()
    if not mail_bin:
        mail_bin = DEFAULT_MAIL_BIN if os.access(DEFAULT_MAIL_BIN, os.X_OK) else (shutil.which("mail") or "mail")
    command = [mail_bin, "-r", sender, "-s", subject, "-A", pdf_path, mail_to]
    try:
        result = subprocess.run(
            command, input=body, text=True, capture_output=True, timeout=MAIL_TIMEOUT,
        )
    except FileNotFoundError:
        print("ERROR: mail binary not found", file=sys.stderr)
        return 1
    except subprocess.TimeoutExpired:
        print("ERROR: mail command timed out", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"ERROR: cannot run mail command: {exc}", file=sys.stderr)
        return 1
    if result.returncode != 0:
        print(f"ERROR: mail failed (rc={result.returncode}): {result.stderr.strip()}", file=sys.stderr)
        return 1
    print(f"Mail: sent to {mail_to} (run {run_id})")
    return 0


def main():
    baseline = previous_inventory()
    command = [
        sys.executable, EXPORTER, "--site", SITE_NAME, "--livestatus",
        "--output-dir", OUT_DIR, "--formats", "json,pdf,csv",
        "--language", "it", "--document-title", "Inventario hardware e software",
        "--client", os.environ.get("DOCUMENTARY_CLIENT", "").strip() or SITE_NAME,
        "--max-source-age-hours", str(MAX_SOURCE_AGE_HOURS),
        "--direct-collection-dir", DIRECT_COLLECTION_DIR,
        "--ignore-hosts", IGNORE_HOSTS,
    ]
    if baseline:
        command.extend(["--baseline", baseline])
    result = subprocess.run(command)
    kept, pruned = prune_runs()
    print(f"Runs kept: {kept}; pruned: {pruned}")
    if result.returncode != 0:
        return result.returncode
    return send_inventory_mail()


if __name__ == "__main__":
    sys.exit(main())
