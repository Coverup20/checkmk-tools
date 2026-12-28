#!/usr/bin/python3
#
# Copyright (C) 2025 Nethesis S.r.l.
# SPDX-License-Identifier: GPL-2.0-only
#

# Monthly documentary hardware/software inventory exporter for Checkmk.

import os
import shutil
import subprocess
import sys

VERSION = "0.1.4"
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
SITE_ROOT = os.environ.get("OMD_ROOT") or os.path.abspath(os.path.join(SCRIPT_DIR, "..", "..", ".."))
SITE_NAME = os.environ.get("OMD_SITE") or os.path.basename(SITE_ROOT)
EXPORTER = os.path.join(SCRIPT_DIR, "check_documentary_inventory.py")
OUT_DIR = os.path.join(SITE_ROOT, "var", "documentary_inventory", "monthly")
DIRECT_COLLECTION_DIR = os.path.join(SITE_ROOT, "var", "documentary_inventory", "direct-collection")
IGNORE_HOSTS = "punch-tunnels,Nsec8-Stable,pietrelli-77,srv-gsrmonitor,srv-monitoring-sp,box-lab00,mr-gray,nb-marzio-0625,ns-lab00,proxmox-home,FW-Laboratorio"
KEEP_RUNS = 13
MAX_SOURCE_AGE_HOURS = 840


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


def main():
    baseline = previous_inventory()
    command = [
        sys.executable, EXPORTER, "--site", SITE_NAME, "--livestatus",
        "--output-dir", OUT_DIR, "--formats", "json,pdf,csv",
        "--language", "it", "--document-title", "Inventario hardware e software",
        "--max-source-age-hours", str(MAX_SOURCE_AGE_HOURS),
        "--direct-collection-dir", DIRECT_COLLECTION_DIR,
        "--ignore-hosts", IGNORE_HOSTS,
    ]
    if baseline:
        command.extend(["--baseline", baseline])
    result = subprocess.run(command)
    kept, pruned = prune_runs()
    print(f"Runs kept: {kept}; pruned: {pruned}")
    return result.returncode


if __name__ == "__main__":
    sys.exit(main())
