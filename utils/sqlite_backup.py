"""Consistent copies of live SQLite databases (2026-12-23).

User: "Yedek isini duzelt". scripts/backup_databases.py copied the live
bot/orderbook/actuals/backtest DBs with shutil.copy2. A raw copy of a WAL
database misses every transaction still in the -wal file (a test copy had no
tables at all), and a raw copy of orderbook.db (rollback journal, the bot
writes it every 5 s) mixes pages from before and after the writes it spans.
db_backup.py already used the Online Backup API but wrote straight to the
final name, so a backup killed half way (bot restart) stayed behind as a
"real" backup with a hot -journal (bot_startup_20261222_203728: 1.15 GB
instead of 2.35 GB).

online_backup():
  * Refuses (NotEnoughSpace) when the target disk would keep less than
    min_free_mb after the copy: the C: fallback also holds the live DBs.
  * One read transaction for the whole copy, so the copy is one snapshot.
    WAL source (bot.db, backtest.db): writers go on as usual. Rollback-journal
    source (orderbook.db, actuals.db): writers wait until the copy is done
    (about a minute for 7 GB). Copying in steps without that transaction
    restarted from page 1 after every write and never finished.
  * Writes <dst>.partial, switches it to journal_mode=DELETE (one file, no
    -wal/-shm), runs quick_check or integrity_check, then renames it. Any
    failure removes the partial file; the final name never holds a half copy.
  * deadline_s: gives up (TimeoutError) so a very slow disk cannot hold the
    read lock for hours.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import time
from pathlib import Path

PARTIAL_SUFFIX = ".partial"
STEP_PAGES = 25_600  # ~100 MB at 4 KB pages, between deadline checks
STALE_PARTIAL_S = 60 * 60
MIN_FREE_MB = 2048
_MB = 1024 * 1024
_SIDECARS = ("-journal", "-wal", "-shm")
_CHECKS = ("quick_check", "integrity_check")


class NotEnoughSpace(OSError):
    """The target disk would be left with less than min_free_mb free."""


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _remove_db_files(path: Path) -> None:
    """Best effort: a file another process still holds is left for remove_stale_partials."""
    for p in (path, *(Path(str(path) + s) for s in _SIDECARS)):
        try:
            p.unlink()
        except OSError:
            pass


def _check(path: Path, pragma: str) -> bool:
    """True if PRAGMA quick_check / integrity_check reports ok (read-only open)."""
    try:
        con = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    except sqlite3.Error:
        return False
    try:
        row = con.execute(f"PRAGMA {pragma}(1)").fetchone()
        return bool(row) and row[0] == "ok"
    except sqlite3.Error:
        return False
    finally:
        con.close()


def _replace(tmp: Path, dst: Path, attempts: int = 5, delay_s: float = 1.0) -> None:
    """os.replace with a few retries: on Windows a virus scanner can hold a file just closed."""
    for attempt in range(1, attempts + 1):
        try:
            os.replace(tmp, dst)
            return
        except PermissionError:
            if attempt == attempts:
                raise
            time.sleep(delay_s)


def online_backup(
    src,
    dst,
    *,
    verify: str = "quick_check",
    min_free_mb: int = MIN_FREE_MB,
    step_pages: int = STEP_PAGES,
    deadline_s: float | None = None,
) -> None:
    """Copy live SQLite DB `src` to `dst` consistently; raises on failure (see module doc)."""
    if verify not in _CHECKS:
        raise ValueError(f"verify must be one of {_CHECKS}")
    src, dst = Path(src), Path(dst)
    if not src.is_file():
        raise FileNotFoundError(src)
    need = _size(src) + _size(Path(str(src) + "-wal")) + min_free_mb * _MB
    free = shutil.disk_usage(dst.parent).free
    if free < need:
        raise NotEnoughSpace(
            f"{dst.parent}: {free // _MB} MB free, {src.name} needs {need // _MB} MB (keeps {min_free_mb} MB free)"
        )
    tmp = dst.with_name(dst.name + PARTIAL_SUFFIX)
    deadline = None if deadline_s is None else time.monotonic() + deadline_s

    def _progress(_status, remaining, total):
        if deadline is not None and time.monotonic() > deadline:
            raise TimeoutError(f"{src.name}: not done in {deadline_s:.0f} s ({remaining}/{total} pages left)")

    _remove_db_files(tmp)
    try:
        source = sqlite3.connect(str(src), timeout=30)
        try:
            # Snapshot: the backup uses this read transaction for every step
            # and does not restart when other connections write (module doc).
            source.execute("BEGIN")
            source.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
            target = sqlite3.connect(str(tmp))
            try:
                source.backup(target, pages=step_pages, progress=_progress)
                mode = str(target.execute("PRAGMA journal_mode=DELETE").fetchone()[0]).lower()
            finally:
                target.close()
        finally:
            source.close()  # ends the read transaction
        if mode != "delete":
            raise sqlite3.DatabaseError(f"{tmp.name}: journal_mode={mode}, expected delete")
        # A rollback-journal DB ignores -wal/-shm (as db_backup did, drop them);
        # a -journal left behind would be hot and roll the copy back on open.
        for s in ("-wal", "-shm"):
            try:
                Path(str(tmp) + s).unlink()
            except FileNotFoundError:
                pass
        if Path(str(tmp) + "-journal").exists():
            raise sqlite3.DatabaseError(f"{tmp.name}: hot -journal left behind")
        if not _check(tmp, verify):
            raise sqlite3.DatabaseError(f"{tmp.name}: {verify} failed")
        _replace(tmp, dst)
    except BaseException:
        _remove_db_files(tmp)
        raise


def remove_stale_partials(directory, prefixes, max_age_s: float = STALE_PARTIAL_S) -> list[Path]:
    """Delete <prefix>*.partial* files untouched for max_age_s (left by a killed backup)."""
    removed: list[Path] = []
    now = time.time()
    for prefix in prefixes:
        for p in sorted(Path(directory).glob(f"{prefix}*{PARTIAL_SUFFIX}*")):
            try:
                if p.is_file() and now - p.stat().st_mtime > max_age_s:
                    p.unlink()
                    removed.append(p)
            except OSError:
                pass  # in use or already gone; next run retries
    return removed
