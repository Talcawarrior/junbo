"""Daily database backup job.

Runs at most once per UTC day, independent of bot restarts, so a bot that
runs for weeks without a restart still produces fresh, verified backups.

Invoked from the bot settlement loop (bot_loop.py) and can also be run
standalone (e.g. from Windows Task Scheduler) for defense in depth.
"""

from __future__ import annotations

import os
from datetime import date

BACKUP_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "backups")
MARKER_PATH = os.path.join(BACKUP_DIR, ".last_backup_run")


def _today_utc() -> str:
    return date.today().strftime("%Y-%m-%d")


def last_backup_date() -> str | None:
    if not os.path.exists(MARKER_PATH):
        return None
    try:
        with open(MARKER_PATH, "r", encoding="utf-8") as fh:
            return fh.read().strip() or None
    except OSError:
        return None


def run_backup_once(label: str = "scheduled") -> str | None:
    """Create a backup if none was attempted today. Returns path or None.

    2026-12-23: the marker is written BEFORE the copy (as for the startup
    backup and scripts/backup_databases.py). It used to be written only after
    a success, and the settlement loop calls this every SETTLEMENT_INTERVAL
    (120 s): a backup that kept failing (C: fallback full, a copy that fails
    its check) was tried again every 2 minutes, each time writing up to a full
    2.4 GB copy. A failed backup is now tried again the next day; the startup
    backup and backup_databases.py also copy bot.db every day.
    """
    today = _today_utc()
    if last_backup_date() == today:
        return None
    try:
        os.makedirs(BACKUP_DIR, exist_ok=True)
        with open(MARKER_PATH, "w", encoding="utf-8") as fh:
            fh.write(today)
    except OSError:
        pass

    from db_backup import create_backup

    return create_backup(label)


def run_backup_force(label: str = "manual") -> str | None:
    """Force a backup ignoring the daily marker (used by Task Scheduler / CLI)."""
    from db_backup import create_backup

    return create_backup(label)


if __name__ == "__main__":
    result = run_backup_force("cli")
    print(result or "backup skipped")
