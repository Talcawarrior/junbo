"""Single source of truth for on-disk data paths.

The live DB path comes from .env (DB_PATH). Test/script overrides take
precedence so callers can isolate their data without touching production:

  JUNBO_BOT_DB    -> explicit bot.db path
  JUNBO_DATA_DIR  -> directory holding bot.db and sibling DBs
  JUNBO_BACKUP_DIR -> directory of the rotating DB backups (get_backup_dir);
                      while it is missing, <data dir>/backups is used
                      (resolve_backup_dir)
"""

from __future__ import annotations

import os
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent


def get_db_path() -> str:
    """Absolute path of the live bot DB."""
    override = os.getenv("JUNBO_BOT_DB")
    if override:
        return str(override)

    data_override = os.getenv("JUNBO_DATA_DIR")
    if data_override:
        return str(Path(data_override) / "bot.db")

    try:
        from config.settings import bot_config

        if bot_config.db_path:
            return str(bot_config.db_path)
    except Exception:  # pragma: no cover - config is importable in this repo
        pass

    env_path = os.getenv("DB_PATH")
    if env_path:
        return env_path
    return str(_REPO_ROOT / "data" / "bot.db")


def get_data_dir() -> str:
    """Directory holding bot.db and its sibling data DBs."""
    override = os.getenv("JUNBO_DATA_DIR")
    if override:
        return str(override)
    return str(Path(get_db_path()).parent)


def _load_dotenv() -> None:
    try:
        import config.settings  # noqa: F401  (importing it loads .env)
    except Exception:  # pragma: no cover - config is importable in this repo
        pass


def get_backup_dir() -> str:
    """Directory of the rotating DB backups (db_backup.py, backup_databases.py).

    2026-12-22: JUNBO_BACKUP_DIR (environment or .env) moves the backups to
    another disk, e.g. the external D: drive, so they no longer fill the
    data disk C:. Default: <data dir>/backups. See resolve_backup_dir for
    what happens while that disk is unplugged.
    """
    _load_dotenv()
    override = os.getenv("JUNBO_BACKUP_DIR")
    if override:
        return str(override)
    return get_fallback_backup_dir()


# 2026-12-22 (kullanici: "d her zaman takili degil, yokken c ye alinacak, varken,
# oraya tasinacak"): JUNBO_BACKUP_DIR klasoru yoksa (harici disk takili degil)
# yedek <veri>/backups'a (C:) yazilir ve orada etiket/prefix basina en fazla
# FALLBACK_KEEP kopya tutulur (C: yine dolmasin). Disk takilinca
# utils/backup_mover.sync_fallback_backups bunlari D:'ye tasir.
FALLBACK_KEEP = 2


def get_fallback_backup_dir() -> str:
    """Backup directory on the data disk, used while JUNBO_BACKUP_DIR is missing."""
    _load_dotenv()
    return str(Path(get_data_dir()) / "backups")


def same_dir(a, b) -> bool:
    return os.path.normcase(os.path.abspath(str(a))) == os.path.normcase(os.path.abspath(str(b)))


def resolve_backup_dir() -> tuple[str, bool]:
    """(directory for a new backup, is_fallback).

    The configured JUNBO_BACKUP_DIR is used only if it already EXISTS. On the
    external disk it is created once by scripts/migrate_backups_to_d.py, so a
    different drive that gets the same letter is never written to. Otherwise
    the fallback <data dir>/backups is created and used. Raises OSError when
    even the fallback cannot be created.
    """
    primary = get_backup_dir()
    fallback = get_fallback_backup_dir()
    if same_dir(primary, fallback):
        os.makedirs(primary, exist_ok=True)
        return primary, False
    if os.path.isdir(primary):
        return primary, False
    os.makedirs(fallback, exist_ok=True)
    return fallback, True
