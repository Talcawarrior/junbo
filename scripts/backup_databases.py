#!/usr/bin/env python3
"""Daily backup for bot.db, orderbook.db, actuals.db, and backtest.db.

Creates timestamped copies in <JUNBO_DATA_DIR>/backups/ and purges old files.
2026-12-22: JUNBO_BACKUP_DIR (.env) moves them to another disk (external D:);
if that disk is not attached the run is skipped (exit 1, no run marker).

2026-12-22 (online backup): kopya `shutil.copy2` (canli DB'nin ham dosya
kopyasi) yerine SQLite online backup API'si ile alinir. Ham kopya -wal'da duran
commit'li satirlari kaciriyor, kopya sirasinda checkpoint/yazma olursa yirtik
(bozuk) kopya uretebiliyordu (sqlite.org/howtocorrupt.html 1.2). Kopya adim adim
(BACKUP_STEP_PAGES) `<ad>.db.part` dosyasina yazilir, journal_mode=DELETE'e
cevrilir, -wal/-shm artiklari silinir, PRAGMA quick_check ile dogrulanir ve
ancak ondan sonra `<stem>_YYYYMMDD_HHMMSS.db` adini alir. Basarisiz denemenin
yarim kopyasi silinir; oldurulen kosunun `.part` dosyasini sonraki kosu siler.

2026-11-18: runs at most ONCE per UTC day (run marker) and keeps only the
newest N copies per prefix (KEEP_LAST_BY_PREFIX). The task fires every 6 hours,
so 3 of 4 runs are no-ops. Before: every run copied ~7 GB and kept 90 days
(~28 GB/day on C:, disk full in ~5 days). Manual extra run: --force.
"""

import logging
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Callable
import sys as _sys
from pathlib import Path as _Path

_sys.path.insert(0, str(_Path(__file__).resolve().parent.parent))
from utils.db_paths import get_backup_dir, get_data_dir, get_db_path  # noqa: E402

# Paths: consolidated data root. Override with env for tests.
DATA_DIR = Path(os.getenv("JUNBO_DATA_DIR", get_data_dir()))
ROOT = Path(__file__).resolve().parent.parent
BACKUP_DIR = Path(get_backup_dir())
try:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
except OSError:
    pass  # 2026-12-22: harici disk takili degil; main() loglar ve cikar
LOG_DIR = DATA_DIR / "logs"
LOG_DIR.mkdir(parents=True, exist_ok=True)

SOURCE_DBS = [
    Path(get_db_path()),
    DATA_DIR / "orderbook.db",
    DATA_DIR / "actuals.db",
    DATA_DIR / "backtest.db",
]

# ── Logging ───────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [BACKUP] %(levelname)s %(message)s",
    handlers=[
        logging.FileHandler(LOG_DIR / "backup_databases.log", encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
logger = logging.getLogger("backup_databases")

# ── Constants ─────────────────────────────────────────────────────────────
TIMEOUT = 180  # 3 minutes for file operations
MAX_RETRIES = 5  # retry count on failure
RETRY_DELAY = 60  # seconds between retries
RETENTION_DAYS = 90  # uzun backtest icin 3 aylik backup (2026-08-11: 30 -> 90)

# 2026-11-18: sayi bazli saklama -- SADECE bu script'in kendi dosyalari
# (<prefix>_YYYYMMDD_HHMMSS.db). db_backup.py dosyalari (bot_startup_*,
# bot_scheduled_*, bot_pre_test_*) kendi limitleriyle yonetilir, dokunulmaz.
# bot=7: db_backup.py zaten dogrulanmis bot_scheduled yedegi tutuyor (2026-12-22'den
# beri 7); ikinci bir 30'luk seri ~50 GB daha ederdi. Canli DB'ler tum gecmisi zaten
# tasidigi icin (append-only) uzun backtest yedege bagli degildir.
KEEP_LAST_BY_PREFIX = {"bot": 7, "orderbook": 7, "backtest": 7, "actuals": 7}
RUN_MARKER = DATA_DIR / ".last_backup_databases_run"

# 2026-12-22: online backup ayarlari (copy_with_retry -> _online_backup).
# Adim basina sayfa: 4 KB sayfada 16 MB. Rollback-journal (DELETE) modundaki
# kaynakta okuma kilidi yalnizca bir adim surer; yazarlar adim aralarinda commit
# eder (botun orderbook arsivi 10 sn, toplayici 30 sn bekleyebiliyor).
BACKUP_STEP_PAGES = 4096
# Kaynaga BASKA bir baglanti commit ettiginde SQLite yedegi 1. sayfadan yeniden
# baslatir. WAL kaynakta okuma islemi (anlik goruntu) en bastan acik tutulur:
# yeniden baslama olmaz ve yazarlar hic beklemez. DELETE kaynakta bu sayida
# yeniden baslamadan sonra kalan tur tek okuma kilidiyle biter (yazarlar o tur
# boyunca bekler); surekli yazilan bir DB'de yedek sonsuza kadar donmesin.
MAX_RESTARTS = 2
SOURCE_BUSY_TIMEOUT = 60  # sn; kaynak kilidi icin bekleme (sqlite3 timeout)
# Tek denemenin ust siniri: asilirsa deneme durur, yarim kopya silinir, tekrar
# denenmez. data_watchdog alt sureci 60 dk'da oldurur (run_script timeout).
BACKUP_MAX_SECONDS = 30 * 60
PART_SUFFIX = ".part"  # yazilirken ad: <stem>_YYYYMMDD_HHMMSS.db.part
# Bu yastan eski `.part` dosyalari oldurulmus kosunun artigidir (dosya adindaki
# zaman damgasina gore); calisan bir kosunun dosyasina dokunulmaz.
STALE_PART_SECONDS = 2 * 3600

# Regex: filename icinden YYYYMMDD_HHMMSS zaman damgasini cikar.
# Gercek dosya adlari cesitlidir:
#   bot_20260805_120000.db
#   bot_startup_20260806_184540_253224.db
#   bot_pre_test_20260807_045918.db
#   bot_scheduled_20260803_000137_627160.db
#   bot_manual_20260805_030954_533330.db
#   bot_test_20260802_204632_567647.db
#   orderbook_20260805_120000.db / actuals_... / backtest_...
TIMESTAMP_RE = re.compile(r"(\d{8})[_-](\d{6})")


def _parse_backup_ts(filename: str) -> datetime | None:
    """Dosya adindan UTC zaman damgasini cikar; bulunamazsa None."""
    m = TIMESTAMP_RE.search(filename)
    if not m:
        return None
    try:
        dt = datetime.strptime(f"{m.group(1)}_{m.group(2)}", "%Y%m%d_%H%M%S")
        return dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


class _BackupDeadline(Exception):
    """Tek yedek denemesi BACKUP_MAX_SECONDS'i asti (tekrar denenmez)."""


# sqlite3_backup_step durumu: SQLITE_BUSY=5, SQLITE_LOCKED=6 (sayfa kopyalanmadi).
_NO_PROGRESS_STATUS = (5, 6)


def _sqlite_uri(path: Path, mode: str) -> str:
    """SQLite URI'si; bosluklu Windows yolu (C:\\JUNBO data) dahil. mode=rw dosya yaratmaz."""
    return f"{Path(os.path.abspath(path)).as_uri()}?mode={mode}"


def _with_sidecars(path: Path) -> list[Path]:
    """DB dosyasi + SQLite'in yaninda acabildigi -journal/-wal/-shm dosyalari."""
    return [path, *(path.with_name(path.name + s) for s in ("-journal", "-wal", "-shm"))]


def _remove_quietly(paths: list[Path]) -> None:
    for p in paths:
        try:
            if p.exists():
                p.unlink()
        except OSError as exc:
            logger.warning("Silinemedi %s: %s", p.name, exc)


def _online_backup(
    src: Path,
    dst: Path,
    pages: int = BACKUP_STEP_PAGES,
    on_step: Callable[[int, int], None] | None = None,
) -> dict[str, Any]:
    """`src`'yi SQLite online backup API'si ile `dst`'ye adim adim kopyala.

    WAL kaynak: okuma islemi en bastan acik tutulur; kopya o anin commit'li
    durumudur (-wal'daki satirlar dahil), yeniden baslama olmaz, yazarlar
    beklemez. DELETE (rollback-journal) kaynak: her adim kendi kisa okuma kilidini
    alir, yazarlar adim aralarinda commit eder ve SQLite yedegi yeniden baslatir;
    MAX_RESTARTS'tan sonra kalan tur okuma kilidi tutularak biter. Kopya
    journal_mode=DELETE'e cevrilir: -wal/-shm gerektirmeyen tek dosya.
    `on_step(remaining, total)` her adimdan sonra cagrilir (testler adim arasina
    yazar sokar; uretimde kullanilmaz).
    """
    started = time.monotonic()
    stats: dict[str, Any] = {"journal_mode": "?", "steps": 0, "restarts": 0, "pinned": False, "pinned_seconds": 0.0}
    pinned_at: list[float] = []
    src_con = sqlite3.connect(_sqlite_uri(src, "rw"), uri=True, timeout=SOURCE_BUSY_TIMEOUT, isolation_level=None)
    try:
        stats["journal_mode"] = str(src_con.execute("PRAGMA journal_mode").fetchone()[0]).lower()

        def _pin() -> None:
            # Acik bir okuma islemi varken backup_step onu kullanir, kapatmaz:
            # WAL'da anlik goruntu, DELETE'te SHARED kilit yedek bitene kadar durur.
            src_con.execute("BEGIN")
            src_con.execute("SELECT count(*) FROM sqlite_master").fetchone()
            stats["pinned"] = True
            pinned_at.append(time.monotonic())

        if stats["journal_mode"] == "wal":
            _pin()
        prev_done: list[int] = []
        next_log = [0.25]

        def _progress(status: int, remaining: int, total: int) -> None:
            stats["steps"] += 1
            done = total - remaining  # kopyalanan sayfa (iNext - 1)
            # BUSY/LOCKED adimi hic sayfa kopyalamaz. Diger her adim `pages` kadar
            # ilerler; ilerlemediyse SQLite yedegi 1. sayfadan yeniden baslatmistir.
            if status not in _NO_PROGRESS_STATUS:
                if prev_done and done <= prev_done[0]:
                    stats["restarts"] += 1
                    next_log[0] = 0.25
                    logger.info("  %s: kaynaga yazildi, yedek bastan basladi (%d)", src.name, stats["restarts"])
                    if not stats["pinned"] and stats["restarts"] >= MAX_RESTARTS:
                        _pin()
                        logger.warning(
                            "  %s: %s modunda %d kez bastan basladi; kalan tur okuma kilidiyle biter (yazarlar bekler)",
                            src.name,
                            stats["journal_mode"],
                            stats["restarts"],
                        )
                prev_done[:] = [done]
            if total >= 250_000 and remaining and done >= next_log[0] * total:
                logger.info("  %s: %d%% (%d/%d sayfa)", src.name, 100 * done // total, done, total)
                next_log[0] += 0.25
            if time.monotonic() - started > BACKUP_MAX_SECONDS:
                raise _BackupDeadline(
                    f"{src.name}: {BACKUP_MAX_SECONDS} sn asildi "
                    f"({stats['steps']} adim, {stats['restarts']} bastan baslama)"
                )
            if on_step is not None:
                on_step(remaining, total)

        dst_con = sqlite3.connect(str(dst))
        try:
            src_con.backup(dst_con, pages=pages, progress=_progress)
            if src_con.in_transaction:
                src_con.execute("ROLLBACK")  # okuma kilidi / anlik goruntu birakilir
            if pinned_at:
                stats["pinned_seconds"] = time.monotonic() - pinned_at[0]
            # Kopya kaynagin basligini (WAL ise surum baytlari 2) tasir; DELETE'e
            # cevrilince katalog acsa da -wal/-shm olusmaz (db_backup.create_backup ile ayni).
            mode = str(dst_con.execute("PRAGMA journal_mode=DELETE").fetchone()[0]).lower()
        finally:
            dst_con.close()
        if mode != "delete":
            raise sqlite3.DatabaseError(f"kopya journal_mode={mode} kaldi (delete bekleniyordu)")
    finally:
        try:
            if src_con.in_transaction:
                src_con.execute("ROLLBACK")
        finally:
            src_con.close()
    stats["seconds"] = time.monotonic() - started
    return stats


def _quick_check(path: Path) -> str:
    """PRAGMA quick_check(1): 'ok' ya da ilk hata.

    Kopya duz yolla acilir: yedek klasoru `.env`'den gelir, ag yolu (\\\\sunucu\\pay)
    olabilir ve SQLite `file:` URI'si onu acmaz. Dosya yoksa sqlite3 bos DB
    yaratir ve 'ok' der: once varlik bakilir. query_only: kopyaya yazilmaz.
    Tam integrity_check indeks-tablo eslesmesini de dener (O(N log N)); 7.5 GB
    orderbook kopyasinda cok daha yavas (olcum: GELISTIRICI_NOTLARI, 2026-12-22).
    """
    if not path.is_file():
        return "kopya dosyasi yok"
    con = sqlite3.connect(str(path))
    try:
        con.execute("PRAGMA query_only=ON")
        row = con.execute("PRAGMA quick_check(1)").fetchone()
    finally:
        con.close()
    return str(row[0]) if row else "sonuc yok"


def _replace_with_retry(part: Path, dst: Path, tries: int = 5) -> None:
    """`.part` -> son ad. Windows'ta antivirus/indeksleyici yeni dosyayi kisa sure tutabilir."""
    for i in range(1, tries + 1):
        try:
            os.replace(part, dst)
            return
        except PermissionError:
            if i == tries:
                raise
            time.sleep(1)


def copy_with_retry(src: Path, dst: Path) -> bool:
    """Copy a live SQLite DB consistently (online backup API) with retry logic.

    2026-12-22: shutil.copy2 yerine `_online_backup`. Kopya `<dst>.part` adina
    yazilir, -journal/-wal/-shm artiklari silinir; PRAGMA quick_check 'ok'
    donerse `dst` adini alir. Basarisiz denemenin yarim kopyasi silinir. Zaman
    asimi (BACKUP_MAX_SECONDS) tekrar denenmez.
    """
    part = dst.with_name(dst.name + PART_SUFFIX)
    for attempt in range(1, MAX_RETRIES + 1):
        done = False
        try:
            _remove_quietly(_with_sidecars(part))
            stats = _online_backup(src, part)
            _remove_quietly(_with_sidecars(part)[1:])
            t0 = time.monotonic()
            check = _quick_check(part)
            check_s = time.monotonic() - t0
            if check != "ok":
                raise sqlite3.DatabaseError(f"quick_check: {check}")
            _replace_with_retry(part, dst)
            done = True
            secs = max(stats["seconds"], 0.001)
            logger.info(
                "  %s: online backup %.0f sn (%.0f MB/sn), journal_mode=%s, %d adim, %d bastan baslama, "
                "quick_check ok (%.0f sn)",
                src.name,
                stats["seconds"],
                get_size_mb(dst) / secs,
                stats["journal_mode"],
                stats["steps"],
                stats["restarts"],
                check_s,
            )
            if stats["pinned"] and stats["journal_mode"] != "wal":
                logger.warning(
                    "  %s: %s modunda son tur okuma kilidiyle bitti; yazarlar ~%.0f sn bekledi (WAL'de beklemezler)",
                    src.name,
                    stats["journal_mode"],
                    stats["pinned_seconds"],
                )
            return True
        except _BackupDeadline as exc:
            logger.error("Yedek zaman asimi, tekrar denenmeyecek: %s", exc)
            return False
        except (OSError, sqlite3.Error) as exc:
            logger.warning(
                "Attempt %d/%d failed copying %s -> %s: %s",
                attempt,
                MAX_RETRIES,
                src.name,
                dst.name,
                exc,
            )
        finally:
            if not done:
                _remove_quietly(_with_sidecars(part))  # yarim kopya diskte kalmasin
        if attempt < MAX_RETRIES:
            time.sleep(RETRY_DELAY)
    logger.error("All %d attempts failed for %s", MAX_RETRIES, src.name)
    return False


def get_size_mb(path: Path) -> float:
    """Get file size in MB."""
    return path.stat().st_size / (1024 * 1024)


def backup_once() -> dict[str, Any]:
    """Run one backup cycle. Returns stats dict."""
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    results: dict[str, Any] = {
        "timestamp": timestamp,
        "backed_up": [],
        "failed": [],
        "total_size_mb": 0.0,
    }

    logger.info("=== Backup started: %s ===", timestamp)
    stale = _remove_stale_parts()
    if stale:
        logger.warning("Yarim kalmis %d eski kopya silindi: %s", len(stale), ", ".join(p.name for p in stale))

    for src in SOURCE_DBS:
        if not src.exists():
            logger.warning("Source not found: %s, skipping", src)
            results["failed"].append({"file": src.name, "reason": "not_found"})
            continue

        size_mb = get_size_mb(src)
        dst = BACKUP_DIR / f"{src.stem}_{timestamp}.db"

        success = copy_with_retry(src, dst)
        if success:
            results["backed_up"].append(
                {
                    "file": src.name,
                    "backup": dst.name,
                    "size_mb": round(size_mb, 2),
                }
            )
            results["total_size_mb"] += size_mb
            logger.info("  %s -> %s (%.2f MB)", src.name, dst.name, size_mb)
        else:
            results["failed"].append({"file": src.name, "reason": "copy_failed"})

    # Purge old backups
    purged = purge_old_backups()
    if purged:
        logger.info("Purged %d old backups (>%d days)", len(purged), RETENTION_DAYS)
        for p in purged:
            logger.debug("  Deleted: %s", p.name)
    pruned = _prune_by_count()
    if pruned:
        logger.info("Pruned %d backups beyond keep-last limits %s", len(pruned), KEEP_LAST_BY_PREFIX)

    logger.info("=== Backup complete: %d files, %.2f MB total ===", len(results["backed_up"]), results["total_size_mb"])
    return results


def purge_old_backups() -> list[Path]:
    """Delete backup files older than RETENTION_DAYS. Returns list of deleted files.

    Tarih, dosya adindaki ilk YYYYMMDD_HHMMSS zaman damgasindan cikarilir
    (bot_startup_, bot_pre_test_, bot_scheduled_, bot_manual_, bot_test_ gibi
    tum adlandirma bicimleri desteklenir). Zaman damgasi yoksa dosya
    dokunulmadan birakilir.
    """
    cutoff = datetime.now(timezone.utc) - timedelta(days=RETENTION_DAYS)
    deleted = []

    for pattern in ["bot_*.db", "orderbook_*.db", "actuals_*.db", "backtest_*.db"]:
        for backup_file in BACKUP_DIR.glob(pattern):
            try:
                file_dt = _parse_backup_ts(backup_file.name)
                if file_dt is None:
                    logger.warning("No timestamp in %s - skipped", backup_file.name)
                    continue
                if file_dt < cutoff:
                    backup_file.unlink()
                    deleted.append(backup_file)
            except OSError as exc:
                logger.warning("Could not delete %s: %s", backup_file.name, exc)

    return deleted


def _prune_by_count() -> list[Path]:
    """Keep only the newest N files per prefix (this script's own naming only)."""
    deleted: list[Path] = []
    for prefix, keep in KEEP_LAST_BY_PREFIX.items():
        own = re.compile(rf"^{re.escape(prefix)}_\d{{8}}_\d{{6}}\.db$")
        files = sorted(f for f in BACKUP_DIR.glob(f"{prefix}_*.db") if own.match(f.name))
        for old in files[: max(0, len(files) - keep)]:
            # Sidecar dosyalar (-wal/-shm/-journal) da silinir; katalog taramasi
            # yedekleri acip bunlari olusturabiliyor.
            for p in (old, *(old.with_name(old.name + s) for s in ("-wal", "-shm", "-journal"))):
                try:
                    if p.exists():
                        p.unlink()
                        if p == old:
                            deleted.append(old)
                except OSError as exc:
                    logger.warning("Could not delete %s: %s", p.name, exc)
    return deleted


def _remove_stale_parts() -> list[Path]:
    """Oldurulen kosunun (watchdog 60 dk zaman asimi, elektrik kesintisi) `.part` artiklari.

    Yalnizca bu script'in `<stem>_YYYYMMDD_HHMMSS.db.part` (ve -journal/-wal/-shm)
    dosyalari; adindaki UTC zaman damgasi STALE_PART_SECONDS'tan eskiyse silinir.
    `.part` adlari saklama/budama desenlerine (`<prefix>_*.db`) girmez.
    """
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=STALE_PART_SECONDS)
    stems = "|".join(re.escape(s) for s in sorted({src.stem for src in SOURCE_DBS}))
    own = re.compile(rf"^(?:{stems})_\d{{8}}_\d{{6}}\.db{re.escape(PART_SUFFIX)}(?:-journal|-wal|-shm)?$")
    removed: list[Path] = []
    for p in BACKUP_DIR.glob(f"*.db{PART_SUFFIX}*"):
        ts = _parse_backup_ts(p.name)
        if not own.match(p.name) or ts is None or ts >= cutoff:
            continue
        try:
            p.unlink()
            removed.append(p)
        except OSError as exc:
            logger.warning("Silinemedi %s: %s", p.name, exc)
    return removed


def _ran_today(today: str) -> bool:
    try:
        return RUN_MARKER.read_text(encoding="utf-8").strip() == today
    except OSError:
        return False


def main(argv: list[str] | None = None) -> None:
    """Main entry point (once per UTC day unless --force)."""
    import argparse

    parser = argparse.ArgumentParser(description="Daily database backup")
    parser.add_argument("--force", action="store_true", help="run even if already ran today (UTC)")
    args = parser.parse_args(argv)

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if not args.force and _ran_today(today):
        logger.info("=== Backup skipped: already ran today (%s UTC); use --force ===", today)
        return
    # 2026-12-22: yedek klasoru harici D: diskinde olabilir. Disk takili degilse
    # kopya C:'ye yazilmaz; marker da yazilmaz -> data_watchdog sonra tekrar dener.
    try:
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.error("=== Backup skipped: backup dir unavailable (%s): %s ===", BACKUP_DIR, exc)
        sys.exit(1)
    # Marker KOPYADAN ONCE: yarim kalan/hatali bir kosu her watchdog tick'inde
    # 7 GB'lik yeniden kopya tetiklemesin; sonraki deneme ertesi gun.
    try:
        RUN_MARKER.write_text(today, encoding="utf-8")
    except OSError as exc:
        logger.warning("Run marker write failed: %s", exc)

    logger.info("=== Backup script started ===")
    results = backup_once()

    if results["failed"]:
        logger.error("Some backups failed: %s", results["failed"])
        sys.exit(1)

    logger.info("=== All backups successful ===")


if __name__ == "__main__":
    main()
