"""Yedek dosyalarini klasorler arasinda guvenle tasir (2026-12-22).

Kullanici: "d her zaman takili degil, yokken c ye alinacak, varken, oraya
tasinacak". Harici D: (JUNBO_BACKUP_DIR) yokken yedekler C:'ye
(<veri>/backups, `utils.db_paths.resolve_backup_dir`) yazilir; D: takilinca
`sync_fallback_backups` onlari D:'ye tasir (JunboDataWatchdog ->
scripts/sync_backups.py). Ilk tasima (scripts/migrate_backups_to_d.py) ayni
`move_groups`'u kullanir.

Tasima: kopya `<ad>.partial` -> boyut kontrolu -> yeniden adlandirma -> kaynagi
sil. Yarida kalan kopya sonraki turda bastan yapilir; hedefte ayni boyutta tam
kopya varsa yalniz kaynak silinir. Bir yedek yan dosyalariyla (-wal, -shm,
-journal, .salt) birlikte tasinir; birinin son RECENT_S saniyede degismesi
(suren bir yedek) o turda grubu atlatir. Ayni anda iki tasima olmasin diye
kaynak klasorde kilit dosyasi tutulur.
"""

from __future__ import annotations

import os
import shutil
import threading
import time
from pathlib import Path

from utils.db_paths import get_backup_dir, get_fallback_backup_dir, same_dir

# db_backup.py (bot_<etiket>_*) ve backup_databases.py (<prefix>_YYYYMMDD_*) adlari.
# HEAT runner'in kucuk *.sqlite yedekleri ve .last_backup_run isareti eslesmez.
BACKUP_PATTERNS = ("bot_*", "orderbook_*", "backtest_*", "actuals_*")
SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal", ".salt")
RECENT_S = 600
LOCK_NAME = ".backup_move.lock"
# Kilit sahibi kilidi dakikada bir tazeler (start_heartbeat); bu kadar iz
# birakmayan sahip olmus sayilir (gorev sonlandirildi, pencere kapatildi vb.).
LOCK_STALE_S = 15 * 60
HEARTBEAT_S = 60
CHUNK = 16 * 1024 * 1024
GB = 1024**3
# Hedef diske yazmadan once bu kadar bos alan kalmali; yoksa tur durur (dolu diske
# her 6 dk'da GB'larca yazip silmesin).
MIN_FREE_AFTER = 1 * GB


def _group_key(name: str) -> str:
    """Primary file name of a backup file (sidecar suffix removed)."""
    for suffix in SIDECAR_SUFFIXES:
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def _groups(paths) -> list[list[Path]]:
    by_key: dict[str, list[Path]] = {}
    for p in paths:
        by_key.setdefault(_group_key(p.name), []).append(p)
    return [sorted(files, key=lambda p, k=key: (p.name != k, p.name)) for key, files in sorted(by_key.items())]


def backup_files(directory: Path) -> list[Path]:
    """Backup files (top level only) in a directory, sorted by name."""
    seen: set[Path] = set()
    out: list[Path] = []
    for pattern in BACKUP_PATTERNS:
        for p in sorted(Path(directory).glob(pattern)):
            if p.is_file() and p not in seen and not p.name.endswith(".partial"):
                seen.add(p)
                out.append(p)
    return sorted(out)


def split_recent(paths, now: float | None = None) -> tuple[list[Path], list[Path]]:
    """(ready, recent): a group is recent if any of its files changed in the last RECENT_S."""
    now = time.time() if now is None else now
    ready: list[Path] = []
    recent: list[Path] = []
    for group in _groups(paths):
        try:
            busy = any(now - p.stat().st_mtime < RECENT_S for p in group)
        except FileNotFoundError:
            continue
        (recent if busy else ready).extend(group)
    return ready, recent


class MoveLock:
    """O_EXCL lock file in the source directory; stale after LOCK_STALE_S without a touch."""

    def __init__(self, directory: Path):
        self.path = Path(directory) / LOCK_NAME
        self.held = False
        self._stop: threading.Event | None = None

    def acquire(self) -> bool:
        for _ in range(3):
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                try:
                    age = time.time() - self.path.stat().st_mtime
                except FileNotFoundError:
                    continue  # az once birakildi
                if age < LOCK_STALE_S:
                    return False
                try:
                    self.path.unlink()  # bayat kilit
                except FileNotFoundError:
                    pass
                continue
            with os.fdopen(fd, "w") as fh:
                fh.write(f"pid={os.getpid()} t={time.time():.0f}\n")
            self.held = True
            return True
        return False

    def touch(self) -> None:
        if self.held:
            try:
                os.utime(self.path, None)
            except OSError:
                pass

    def start_heartbeat(self, every_s: float = HEARTBEAT_S) -> None:
        """Keep the lock fresh from a daemon thread until release()."""
        stop = self._stop = threading.Event()

        def beat() -> None:
            while not stop.wait(every_s):
                self.touch()

        threading.Thread(target=beat, name="backup-move-lock", daemon=True).start()

    def release(self) -> None:
        if self._stop is not None:
            self._stop.set()
            self._stop = None
        if self.held:
            self.held = False
            try:
                self.path.unlink()
            except FileNotFoundError:
                pass


class MoveResult:
    def __init__(self) -> None:
        self.moved_files = 0
        self.moved_bytes = 0
        self.errors: list[str] = []
        self.skipped_recent: list[Path] = []
        self.stopped = False  # kopya hatasi ya da hedefte yer yok
        self.out_of_time = False  # sure doldu: kalanlar sonraki turda


def _copy_with_progress(src: Path, dst: Path, size: int, log) -> None:
    done, start, last = 0, time.time(), time.time()
    with open(src, "rb") as fin, open(dst, "wb") as fout:
        while True:
            buf = fin.read(CHUNK)
            if not buf:
                break
            fout.write(buf)
            done += len(buf)
            if time.time() - last >= 10:
                last = time.time()
                if log and size:
                    log(f"      %{done * 100 // size} ({done / max(last - start, 1e-6) / 1e6:.0f} MB/sn)")
    shutil.copystat(src, dst)


def already_there(path: Path, dest: Path) -> bool:
    target = dest / path.name
    return target.exists() and target.stat().st_size == path.stat().st_size


def move_groups(paths, dest: Path, log=print, budget_s: float | None = None) -> MoveResult:
    """Move backup files into dest, each backup together with its sidecars.

    A backup's source files are deleted only after all of its files are on
    the destination. Stops at the first copy error (destination full or
    unplugged) and before a backup that would leave less than MIN_FREE_AFTER
    free on the destination. A source file that disappears meanwhile (pruned
    by the next backup) is skipped. With budget_s, no new backup is started
    once that many seconds have passed.
    """
    res = MoveResult()
    dest = Path(dest)
    groups = _groups(paths)
    start = time.time()
    attempted = False
    for i, group in enumerate(groups, 1):
        group = [p for p in group if p.exists()]
        if not group:
            continue
        if budget_s is not None and attempted and time.time() - start >= budget_s:
            res.out_of_time = True
            break
        try:
            now = time.time()
            if any(now - p.stat().st_mtime < RECENT_S for p in group):
                res.skipped_recent.extend(group)
                continue
            size = sum(p.stat().st_size for p in group)
        except FileNotFoundError:
            continue
        try:
            to_write = sum(p.stat().st_size for p in group if not already_there(p, dest))
            free = shutil.disk_usage(dest).free
        except OSError as exc:
            res.errors.append(f"hedef klasor kullanilamiyor: {dest} ({exc})")
            res.stopped = True
            return res
        if free - to_write < MIN_FREE_AFTER:
            res.errors.append(
                f"{group[0].name}: hedefte yer yok ({free / GB:.1f} GB bos, {to_write / GB:.1f} GB gerekli)"
            )
            res.stopped = True
            return res
        attempted = True
        if log:
            extra = f" (+{len(group) - 1} yan dosya)" if len(group) > 1 else ""
            log(f"  [{i}/{len(groups)}] {group[0].name}{extra}  {size / GB:.1f} GB")
        copied: list[tuple[Path, int]] = []
        for p in group:
            try:
                fsize = p.stat().st_size
            except FileNotFoundError:
                continue  # budandi
            if not already_there(p, dest):
                target = dest / p.name
                tmp = target.with_name(target.name + ".partial")
                try:
                    _copy_with_progress(p, tmp, fsize, log)
                    if tmp.stat().st_size != fsize:
                        raise OSError("kopya boyutu kaynakla ayni degil")
                    os.replace(tmp, target)
                except OSError as exc:
                    try:
                        tmp.unlink()
                    except OSError:
                        pass
                    if not p.exists():
                        continue  # kopya sirasinda budandi: hata degil
                    res.errors.append(f"{p.name}: kopyalanamadi ({exc})")
                    res.stopped = True
                    return res
            copied.append((p, fsize))
        # Kaynaklar ancak yedegin tum dosyalari hedefteyken silinir.
        for p, fsize in copied:
            try:
                p.unlink()
            except FileNotFoundError:
                pass  # baska bir surec sildi; kopyasi hedefte
            except OSError as exc:
                res.errors.append(f"{p.name}: hedefe kopyalandi ama kaynaktan silinemedi, acik olabilir ({exc})")
                continue
            res.moved_files += 1
            res.moved_bytes += fsize
    return res


def pending_fallback_files() -> list[Path]:
    """C: fallback backups ready to move; empty unless the configured dir exists (D: attached)."""
    primary, fallback = Path(get_backup_dir()), Path(get_fallback_backup_dir())
    if same_dir(primary, fallback) or not primary.is_dir() or not fallback.is_dir():
        return []
    return split_recent(backup_files(fallback))[0]


def sync_fallback_backups(budget_s: float | None = 480, log=print) -> MoveResult | None:
    """Move the backups written to C: while D: was missing into the configured dir.

    None when there is nothing to do (D: missing, nothing waiting) or another
    move holds the lock. The configured dir's normal limits (7 per label /
    prefix) prune any excess at the next backup.
    """
    files = pending_fallback_files()
    if not files:
        return None
    primary, fallback = Path(get_backup_dir()), Path(get_fallback_backup_dir())
    lock = MoveLock(fallback)
    if not lock.acquire():
        if log:
            log("baska bir yedek tasima suruyor; sonraki turda")
        return None
    lock.start_heartbeat()
    try:
        if log:
            log(f"{len(files)} yedek dosyasi tasiniyor: {fallback} -> {primary}")
        return move_groups(files, primary, log=log, budget_s=budget_s)
    finally:
        lock.release()
