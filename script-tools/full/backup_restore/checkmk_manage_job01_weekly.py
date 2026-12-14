#!/usr/bin/env python3
"""checkmk_manage_job01_weekly.py - CheckMK Job01 Weekly Backup Management

Manages weekly full CheckMK backups (job01-complete):
- Direct upload without compression (362M)
- Uploads to DigitalOcean Spaces cloud storage
- Retention: 5 backups (local + cloud)

Version: 1.0.1"""

import sys
import os
import socket
import subprocess
import shutil
import re
from pathlib import Path
from datetime import datetime
from typing import List, Optional

VERSION = "1.0.1"

# Configuration
BACKUP_DIR = "/var/backups/checkmk"
SITE = "monitoring"
BACKUP_PATTERN = "*job01-complete*"
RETENTION_LOCAL = 5
RETENTION_CLOUD = 5
SAFE_MIN_RETENTION = 1
RCLONE_REMOTE = "do:testmonbck"
RCLONE_PATH = f"checkmk-backups/job01-weekly/{socket.gethostname()}"
LOG_FILE = "/var/log/checkmk-backup-job01.log"
PROCESSED_MARKER = ".job01-processed"
TIMESTAMP_RE = re.compile(r'-\d{4}-\d{2}-\d{2}-\d{2}h\d{2}$')


def log(message: str) -> None:
    """Log message to stdout and log file.
    
    Args:
        message: Message to log"""
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    formatted = f"[{timestamp}] {message}"
    print(formatted)
    
    try:
        with open(LOG_FILE, "a") as f:
            f.write(formatted + "\n")
    except Exception:
        pass


def error(message: str) -> None:
    """Log error and exit.
    
    Args:
        message: Error message"""
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    formatted = f"[{timestamp}]  ERROR: {message}"
    print(formatted, file=sys.stderr)
    
    try:
        with open(LOG_FILE, "a") as f:
            f.write(formatted + "\n")
    except Exception:
        pass
    
    sys.exit(1)


def run_command(cmd: List[str], check: bool = True, capture_output: bool = False,
                shell: bool = False, timeout: int = 300) -> subprocess.CompletedProcess:
    """Execute a shell command."""
    try:
        if shell:
            return subprocess.run(
                cmd if isinstance(cmd, str) else " ".join(cmd),
                shell=True,
                check=check,
                capture_output=capture_output,
                text=True,
                timeout=timeout
            )
        else:
            return subprocess.run(
                cmd,
                check=check,
                capture_output=capture_output,
                text=True,
                timeout=timeout
            )
    except subprocess.CalledProcessError as e:
        if check:
            error(f"Command failed: {' '.join(cmd) if isinstance(cmd, list) else cmd}")
        return e
    except subprocess.TimeoutExpired:
        error(f"Command timeout: {' '.join(cmd) if isinstance(cmd, list) else cmd}")


def check_dependencies() -> None:
    """Check required dependencies."""
    if not shutil.which("rclone"):
        error("rclone not found")


def validate_target() -> None:
    """Refuse unsafe backup paths or retention values before any action."""
    path = Path(BACKUP_DIR)
    if not path.is_absolute() or str(path.resolve()) in ("/", ""):
        error(f"Unsafe BACKUP_DIR: {BACKUP_DIR}")
    if not path.is_dir():
        error(f"BACKUP_DIR not found or not a directory: {BACKUP_DIR}")
    if RETENTION_LOCAL < SAFE_MIN_RETENTION or RETENTION_CLOUD < SAFE_MIN_RETENTION:
        error(
            "Retention below minimum: local=%d cloud=%d (min %d)"
            % (RETENTION_LOCAL, RETENTION_CLOUD, SAFE_MIN_RETENTION)
        )


def find_unprocessed_backups() -> List[Path]:
    """Find job01-complete backups not yet processed (no marker file).

    CheckMK mkbackup creates the directory without a timestamp, but the cloud
    push wrapper renames it within minutes, so the timestamped name must be
    accepted as well.

    Returns:
        List of backup paths, oldest first"""
    log(" Searching for unprocessed job01-complete backup...")

    backup_path = Path(BACKUP_DIR)
    if not backup_path.exists():
        return []

    candidates = []
    for item in backup_path.iterdir():
        if not item.is_dir() or "job01-complete" not in item.name:
            continue
        if (item / PROCESSED_MARKER).exists():
            continue
        if not (item / f"site-{SITE}.tar.gz").exists():
            log(f"  Skipping {item.name}: site-{SITE}.tar.gz not found")
            continue
        candidates.append(item)

    candidates.sort(key=lambda p: p.stat().st_mtime)
    return candidates


def get_backup_size(backup_path: Path, site: str) -> str:
    """Get human-readable backup size.
    
    Args:
        backup_path: Path to backup directory
        site: Site name
        
    Returns:
        Human-readable size string"""
    site_tar = backup_path / f"site-{site}.tar.gz"
    
    if not site_tar.exists():
        return "N/A"
    
    try:
        result = run_command(["du", "-h", str(site_tar)], capture_output=True)
        return result.stdout.split()[0]
    except Exception:
        return "N/A"


def rename_with_timestamp(backup_path: Path) -> Path:
    """Rename backup with timestamp of modification time.
    
    Args:
        backup_path: Current backup path
        
    Returns:
        New backup path"""
    # Get backup modification time
    mtime = backup_path.stat().st_mtime
    timestamp = datetime.fromtimestamp(mtime).strftime("%Y-%m-%d-%Hh%M")
    
    new_name = f"{backup_path.name}-{timestamp}"
    new_path = backup_path.parent / new_name
    
    backup_path.rename(new_path)
    log(f" Renamed to: {new_name}")
    
    return new_path


def upload_to_cloud(backup_path: Path, site: str) -> None:
    """Upload full backup to cloud using rclone (no compression).
    
    Args:
        backup_path: Backup directory path
        site: Site name"""
    log("  Uploading to cloud (full backup, no compression)...")
    
    rclone_config = f"/opt/omd/sites/{site}/.config/rclone/rclone.conf"
    
    try:
        result = run_command([
            "su", "-", site, "-c",
            f"rclone copy '{backup_path}' '{RCLONE_REMOTE}/{RCLONE_PATH}/{backup_path.name}/' "
            f"--progress --s3-no-check-bucket --config=$HOME/.config/rclone/rclone.conf"
        ], capture_output=True)
        
        # Append rclone output to log file
        if result.returncode == 0:
            log(" Upload completed")
        else:
            error("Upload failed")
    except Exception as e:
        error(f"Upload failed: {e}")


def list_cloud_backups(site: str) -> List[str]:
    """List cloud backup directories, newest name first (empty if none)."""
    result = run_command([
        "su", "-", site, "-c",
        f"rclone lsf '{RCLONE_REMOTE}/{RCLONE_PATH}/' --dirs-only "
        f"--config=$HOME/.config/rclone/rclone.conf"
    ], check=False, capture_output=True)

    if result.returncode != 0:
        return []

    return sorted(
        [b.strip().rstrip("/") for b in result.stdout.split('\n') if b.strip()],
        reverse=True
    )


def apply_local_retention(retention: int, dry_run: bool = False) -> int:
    """Apply retention policy to local backups.

    Args:
        retention: Number of backups to keep
        dry_run: Log actions without deleting

    Returns:
        Number of local backups after retention"""
    log(f"  Applying local retention (keep last {retention})...")

    backup_path = Path(BACKUP_DIR)

    # Find all job01-complete backups
    backups = sorted(
        [b for b in backup_path.iterdir() if b.is_dir() and "job01-complete" in b.name],
        key=lambda b: b.stat().st_mtime,
        reverse=True
    )

    if len(backups) > retention:
        for old_backup in backups[retention:]:
            if dry_run:
                log(f"    DRY-RUN: would remove old backup: {old_backup.name}")
                continue
            log(f"    Removing old backup: {old_backup.name}")
            shutil.rmtree(old_backup)

        removed = len(backups) - retention
        log(f" Local retention applied: removed {removed} old backups")
    else:
        log(f" Local retention OK: {len(backups)} backups (max {retention})")

    return min(len(backups), retention)


def apply_cloud_retention(retention: int, site: str, dry_run: bool = False) -> int:
    """Apply retention policy to cloud backups.

    Args:
        retention: Number of backups to keep
        site: Site name
        dry_run: Log actions without deleting

    Returns:
        Number of cloud backups after retention"""
    log(f"  Applying cloud retention (keep last {retention})...")

    try:
        backups = list_cloud_backups(site)

        if len(backups) > retention:
            for old_backup in backups[retention:]:
                if dry_run:
                    log(f"    DRY-RUN: would purge cloud backup: {old_backup}")
                    continue
                log(f"    Removing old cloud backup: {old_backup}")
                run_command([
                    "su", "-", site, "-c",
                    f"rclone purge '{RCLONE_REMOTE}/{RCLONE_PATH}/{old_backup}' "
                    f"--config=$HOME/.config/rclone/rclone.conf"
                ], capture_output=True)

            removed = len(backups) - retention
            log(f" Cloud retention applied: removed {removed} old backups")
        else:
            log(f" Cloud retention OK: {len(backups)} backups (max {retention})")

        return min(len(backups), retention)

    except Exception as e:
        error(f"Cloud retention failed: {e}")


def main() -> int:
    """Main entry point.

    Returns:
        Exit code (0=success, 1=error)"""
    dry_run = "--dry-run" in sys.argv[1:]
    validate_target()
    log("============================================")
    log("CheckMK Job01 Weekly Backup Management")
    log("============================================")

    # Check dependencies
    check_dependencies()

    # Find unprocessed backups
    backups = find_unprocessed_backups()

    if not backups:
        log("  No job01-complete backup found, exiting")
        return 0

    processed: List[Path] = []
    for backup in backups:
        log(f" Found: {backup.name}")

        # Get backup size
        backup_size = get_backup_size(backup, SITE)
        log(f" Backup size: {backup_size}")

        if dry_run:
            if not TIMESTAMP_RE.search(backup.name):
                log(f" DRY-RUN: would rename {backup.name} with timestamp")
            log(f" DRY-RUN: would upload {backup.name}")
            processed.append(backup)
            continue

        # Rename with timestamp only when mkbackup/wrapper did not already do it
        if not TIMESTAMP_RE.search(backup.name):
            backup = rename_with_timestamp(backup)

        # Upload to cloud (full, no compression)
        upload_to_cloud(backup, SITE)

        # Mark as processed
        (backup / PROCESSED_MARKER).write_text(
            datetime.now().strftime("%Y-%m-%d %H:%M:%S") + "\n"
        )
        processed.append(backup)

    # Apply local retention
    local_count = apply_local_retention(RETENTION_LOCAL, dry_run=dry_run)

    # Apply cloud retention
    cloud_count = apply_cloud_retention(RETENTION_CLOUD, SITE, dry_run=dry_run)

    log("============================================")
    log(" Job01 Weekly Backup Management Completed")
    log("============================================")
    log(f"Backups processed: {len(processed)}")
    log(f"Backup: {processed[-1].name}")
    log(f"Local backups: {local_count}/{RETENTION_LOCAL}")
    log(f"Cloud backups: {cloud_count}/{RETENTION_CLOUD}")
    log("============================================")

    return 0


if __name__ == "__main__":
    sys.exit(main())
