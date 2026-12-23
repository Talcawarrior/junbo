"""Tek seferlik: donen DB yedeklerini C:'den harici D: diskine tasir (2026-12-22).

Kullanici: "d yi taktim, backuplari oraya tasi". Repo kokunden calistir:

    python scripts/migrate_backups_to_d.py

Sira (yarida kalirsa yeniden calistir; yapilmis adimlar atlanir):
  1. On kontrol: hedef disk takili, hedef klasor olusturulabiliyor, .env var.
  2. Yedek testleri gecmeli (gecmezse hicbir sey degismez).
  3. Plan yazilir, "E" onayi beklenir:
     - yeni kurallarla budanacaklar (db_backup: etiket basina 7, startup 3),
     - test artiklari (bot_test_*, bot_pre_reset_test_*: testlerin canli DB
       kopyalari), C: yedek klasorunde ve JUNBO_OFFSITE_DIR'da,
     - tasinacak dosyalar ve hedef diskteki bos alan.
  4. Bot DURDURULUR (2026-12-23 kullanici: "botu durdur kopyayi yap, orijinal ve
     kopyayi karsilastir OK se orijinali sil"): <veri>/.bot_maintenance bayragi
     tutulur, JunboBotWatchdog (SYSTEM, dakikada bir) servisi durdurur ve bayrak
     tazeyken baslatmaz; yonetici izni gerekmez. Bot durmazsa hicbir sey degismez.
  5. Silinir (yeni sinirlarin disindakiler + test kopyalari), .env'e
     JUNBO_BACKUP_DIR yazilir.
  6. Kalan yedekler tasinir (utils/backup_mover.move_groups): kopyala (.partial,
     fsync) -> tekrar okuyup SHA-256 ile orijinalle karsilastir -> yeniden adlandir
     -> orijinal ancak AYNIYSA silinir. Son 10 dakikada degismis dosyalar (suren bir
     yedek) atlanir.
  7. Bayrak kaldirilir, bekci botu baslatir (betik cokerse bayrak 15 dk sonra
     bayatlar ve bot yine geri gelir).
Sonrasi (kullanici: "d her zaman takili degil, yokken c ye alinacak, varken, oraya
tasinacak"): D: yokken yedekler yine C:'ye alinir (etiket/prefix basina 2) ve D:
takilinca JunboDataWatchdog -> scripts/sync_backups.py onlari tasir.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import db_backup  # noqa: E402
from utils.backup_mover import GB, MoveLock, already_there, backup_files, move_groups, split_recent  # noqa: E402
from utils.db_paths import FALLBACK_KEEP, get_data_dir  # noqa: E402

DEFAULT_DEST = r"D:\JUNBO data\backups\gunluk"
ENV_KEY = "JUNBO_BACKUP_DIR"
# Testlerin canli bot.db'den aldigi kopyalar (GELISTIRICI_NOTLARI S33): hepsi silinir.
TEST_LABELS = ("test", "pre_reset_test")
SIDECARS = ("-wal", "-shm", "-journal", ".salt")
SPACE_MARGIN = 5 * 1024**3
LOCK_WAIT_S = 30 * 60  # bekci gorevinin tasimasi (sync_backups) bitene kadar
MAINT_NAME = ".bot_maintenance"  # scripts/bot_watchdog.py MAINT_FLAG
SERVICE = "JunboBot"
STOP_WAIT_S = 5 * 60  # JunboBotWatchdog dakikada bir calisir
UP_WAIT_S = 600
GATE_TESTS = [
    "tests/test_backup_location.py",
    "tests/test_backup_consistency.py",
    "tests/test_backup_mover.py",
    "tests/test_bot_watchdog_maintenance.py",
    "tests/test_backup_restore.py",
    "tests/test_backup_retention.py",
    "tests/test_critical_bugs.py::TestDBProtection::test_db_backup_function_works",
    "tests/test_critical_bugs.py::TestDBProtection::test_reset_endpoint_has_backup",
]
# 127.0.0.1 istekleri sistem proxy'sine (WARP PAC) gitmesin.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _gb(n: int) -> str:
    return f"{n / GB:.1f} GB"


def _files_of(primary: Path) -> list[Path]:
    """A backup's files: the primary and the sidecars that exist."""
    candidates = (primary, *(primary.with_name(primary.name + s) for s in SIDECARS))
    return [p for p in candidates if p.exists()]


def _size(paths) -> int:
    return sum(p.stat().st_size for p in paths)


def _group(path: Path) -> str:
    """Report group: bot_scheduled, bot_startup, bot (backup_databases), orderbook, ..."""
    if path.name.startswith("bot_"):
        label = db_backup._label_of(path.name)
        return "bot" if label == "auto" else f"bot_{label}"
    return path.name.split("_")[0]


def _victims(directory: Path) -> list[Path]:
    """Primaries to delete: beyond the new per-label limit, and every test copy."""
    names = [*directory.glob("bot_*.db"), *directory.glob("bot_*.db.enc")]
    out: list[Path] = []
    for label in sorted({db_backup._label_of(p.name) for p in names}):
        primaries = [Path(p) for p in db_backup._primary_backups(str(directory), label)]
        keep = 0 if label in TEST_LABELS else db_backup.MAX_BACKUPS_BY_LABEL.get(label, db_backup.MAX_BACKUPS)
        out.extend(primaries[: max(0, len(primaries) - keep)])
    return out


def _existing(path: Path) -> Path:
    while not path.exists() and path.parent != path:
        path = path.parent
    return path


def _free_bytes(path: Path) -> int:
    return shutil.disk_usage(_existing(path)).free


def _same_device(a: Path, b: Path) -> bool:
    return os.stat(_existing(a)).st_dev == os.stat(_existing(b)).st_dev


class Plan:
    """What the migration will delete and move (computed, nothing changed)."""

    def __init__(self, src: Path, dest: Path, offsite: Path | None):
        self.src, self.dest, self.offsite = src, dest, offsite
        self.local_victims = _victims(src)
        self.offsite_victims = _victims(offsite) if offsite else []
        victim_files = {f for v in self.local_victims for f in _files_of(v)}
        # Yalniz yedek dosyalari; HEAT runner'in *.sqlite'lari ve .last_backup_run C:'de kalir.
        self.moves, self.recent = split_recent(p for p in backup_files(src) if p not in victim_files)
        self.to_copy = sum(p.stat().st_size for p in self.moves if not already_there(p, dest))

    def freed_on_dest(self) -> int:
        """Bytes the deletions free on the destination drive."""
        freed = 0
        if self.offsite and _same_device(self.offsite, self.dest):
            freed += _size(f for v in self.offsite_victims for f in _files_of(v))
        if _same_device(self.src, self.dest):
            freed += _size(f for v in self.local_victims for f in _files_of(v))
        return freed

    def print(self) -> None:
        print(f"Kaynak : {self.src}")
        print(f"Hedef  : {self.dest}")
        print(f"Offsite: {self.offsite or '(yok)'}")
        for title, victims in (("C: yedek klasoru", self.local_victims), ("offsite", self.offsite_victims)):
            if not victims:
                print(f"\nSILINECEK ({title}): yok")
                continue
            size = _size(f for v in victims for f in _files_of(v))
            print(f"\nSILINECEK ({title}): {len(victims)} yedek, {_gb(size)}")
            _print_groups(victims, expand=True)
        print(f"\nTASINACAK: {len(self.moves)} dosya, {_gb(_size(self.moves))}")
        _print_groups(self.moves)
        if self.recent:
            print("\nBU TURDA ATLANACAK (son 10 dakikada degisti, suren bir yedek olabilir):")
            for p in self.recent:
                print(f"    {p.name}  {_gb(p.stat().st_size)}")


def _print_groups(paths, expand: bool = False) -> None:
    groups: dict[str, list[int]] = {}
    for p in paths:
        size = _size(_files_of(p)) if expand else p.stat().st_size
        g = groups.setdefault(_group(p), [0, 0])
        g[0] += 1
        g[1] += size
    for name in sorted(groups):
        count, size = groups[name]
        print(f"    {name:<22} {count:>3} x  {_gb(size):>9}")


def _delete(primaries) -> tuple[int, list[str]]:
    freed, errors = 0, []
    for primary in primaries:
        for f in _files_of(primary):
            try:
                size = f.stat().st_size
                f.unlink()
                freed += size
            except OSError as exc:
                errors.append(f"{f.name}: silinemedi ({exc})")
    return freed, errors


def _set_env_var(env_path: Path, key: str, value: str) -> bool:
    """Set KEY=value in .env: replace the first active line or append. True if changed.

    BOM ve satir sonu (CRLF/LF) korunur; deger tirnaksiz yazilir (DB_PATH gibi).
    """
    raw = env_path.read_bytes()
    bom = raw.startswith(b"\xef\xbb\xbf")
    text = (raw[3:] if bom else raw).decode("utf-8")
    newline = "\r\n" if "\r\n" in text else "\n"
    line = f"{key}={value}"
    match = re.compile(rf"^[ \t]*{re.escape(key)}[ \t]*=[^\r\n]*", re.M).search(text)
    if match:
        if match.group(0) == line:
            return False
        text = text[: match.start()] + line + text[match.end() :]
    else:
        if text and not text.endswith("\n"):
            text += newline
        text += line + newline
    env_path.write_bytes((b"\xef\xbb\xbf" if bom else b"") + text.encode("utf-8"))
    return True


def _windows_env_override(key: str) -> str | None:
    """A machine/user environment value would override .env (load_dotenv does not override)."""
    if sys.platform != "win32":
        return None
    import winreg

    places = (
        (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
        (winreg.HKEY_CURRENT_USER, "Environment"),
    )
    for hive, sub in places:
        try:
            with winreg.OpenKey(hive, sub) as k:
                return str(winreg.QueryValueEx(k, key)[0])
        except OSError:
            continue
    return None


def _api_base(env: dict) -> str:
    host = (env.get("HOST") or "127.0.0.1").strip()
    if host in ("", "0.0.0.0", "::"):
        host = "127.0.0.1"
    return f"http://{host}:{(env.get('PORT') or '8093').strip()}"


def _status_ok(base: str) -> bool:
    try:
        with _OPENER.open(base + "/api/status", timeout=20) as resp:
            return resp.status == 200
    except (urllib.error.URLError, OSError, ValueError):
        return False


def _wait(cond, timeout_s: float, note: str = "") -> bool:
    deadline = time.time() + timeout_s
    last_note = time.time()
    while time.time() < deadline:
        if cond():
            return True
        if note and time.time() - last_note >= 30:
            print(f"    ... {note}", flush=True)
            last_note = time.time()
        time.sleep(1)
    return cond()


def _wait_quiet(src: Path, quiet_s: int = 120, max_s: int = 900) -> None:
    """Botun suren bir yedegi varsa (bot_* dosyasi yaziliyor) yeniden baslatmadan once bekle."""

    def quiet() -> bool:
        now = time.time()
        return all(now - p.stat().st_mtime >= quiet_s for p in src.glob("bot_*.db") if p.exists())

    if not quiet():
        print("    bot su an bir yedek yaziyor gibi; bitmesi bekleniyor (en fazla 15 dk)", flush=True)
        _wait(quiet, max_s, "yedek bitmesi bekleniyor")


def _bot_state() -> str:
    """`sc query JunboBot` STATE text (RUNNING, STOPPED, ...); '' if unknown."""
    try:
        out = subprocess.run(["sc", "query", SERVICE], capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.SubprocessError):
        return ""
    for line in out.splitlines():
        if "STATE" in line:
            return line.split("STATE", 1)[1].strip()
    return ""


def _net_stop() -> None:
    """Direct stop; works only from an elevated PowerShell, otherwise the watchdog does it."""
    try:
        subprocess.run(["net", "stop", SERVICE], capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.SubprocessError):
        pass


def _stop_bot(flag: MoveLock) -> str | None:
    """Hold the maintenance flag until the service is STOPPED; None on success, else the problem."""
    if not flag.acquire():
        return f"baska bir bakim bayragi var ({flag.path})"
    flag.start_heartbeat()
    _net_stop()
    if _wait(lambda: "STOPPED" in _bot_state(), STOP_WAIT_S, "bot duruyor (JunboBotWatchdog dakikada bir bakar)"):
        return None
    return "bot 5 dk icinde durmadi (JunboBotWatchdog gorevi calisiyor mu? Get-ScheduledTask JunboBotWatchdog)"


def _start_bot(flag: MoveLock, env_path: Path) -> str:
    """Drop the maintenance flag; JunboBotWatchdog starts the service within a minute."""
    from dotenv import dotenv_values

    flag.release()
    base = _api_base(dotenv_values(env_path))
    if _wait(lambda: _status_ok(base), UP_WAIT_S, "bot aciliyor (acilis yedegi aliniyor olabilir)"):
        return "bot yeniden basladi, API yanit veriyor"
    return "UYARI: bot 10 dk icinde geri gelmedi. Durum: Get-Service JunboBot"


def _run_gate_tests() -> bool:
    print("Yedek testleri calisiyor...", flush=True)
    cmd = [sys.executable, "-m", "pytest", *GATE_TESTS, "-q", "-p", "no:cacheprovider"]
    return subprocess.run(cmd, cwd=ROOT).returncode == 0


def _confirm() -> bool:
    while True:
        answer = input("\nDevam etmek icin E yazip Enter'a bas (vazgecmek icin H): ").strip().lower()
        if answer:  # yapistirmadan gelen bos satiri atla
            return answer in ("e", "evet")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Donen DB yedeklerini harici diske tasir (tek seferlik).")
    ap.add_argument("--src", default=str(Path(get_data_dir()) / "backups"), help="eski yedek klasoru")
    ap.add_argument("--dest", default=DEFAULT_DEST, help="yeni yedek klasoru")
    ap.add_argument("--env", default=str(ROOT / ".env"), help=".env dosyasi")
    ap.add_argument("--yes", action="store_true", help="onay sorma")
    ap.add_argument("--no-restart", action="store_true", help="botu durdurma/baslatma (test)")
    ap.add_argument("--skip-tests", action="store_true", help="yedek testlerini calistirma")
    args = ap.parse_args(argv)
    src, dest, env_path = Path(args.src), Path(args.dest), Path(args.env)

    # 1. On kontrol
    if not src.is_dir():
        print(f"HATA: kaynak klasor yok: {src}")
        return 1
    if dest.anchor and not Path(dest.anchor).exists():
        print(f"HATA: {dest.anchor} yok. Harici disk takili mi?")
        return 1
    try:
        dest.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(f"HATA: hedef klasor olusturulamadi: {dest} ({exc})")
        return 1
    if src.resolve() == dest.resolve():
        print("HATA: kaynak ve hedef ayni klasor")
        return 1
    if not env_path.is_file():
        print(f"HATA: .env yok: {env_path}")
        return 1
    override = _windows_env_override(ENV_KEY)
    if override and Path(override) != dest:
        print(f"HATA: Windows ortam degiskeni {ENV_KEY}={override} .env'deki degeri ezer. Once onu kaldir.")
        return 1
    offsite = None
    off = os.environ.get("JUNBO_OFFSITE_DIR")
    if off and Path(off).is_dir():
        if Path(off).resolve() in (src.resolve(), dest.resolve()):
            print(f"NOT: offsite klasoru ({off}) kaynak/hedefle ayni, ayrica budanmayacak")
        else:
            offsite = Path(off)

    # 2. Testler
    if not args.skip_tests and not _run_gate_tests():
        print("HATA: yedek testleri gecmedi. Hicbir sey degismedi; ciktiyi Claude'a gonder.")
        return 1

    # Tasima kilidi: D: takiliyken bekci gorevinin tasimasiyla (sync_backups) cakismasin.
    lock = MoveLock(src)
    if not _acquire(lock):
        print("HATA: baska bir yedek tasima 30 dakikadir suruyor. Hicbir sey degismedi; sonra tekrar calistir.")
        return 1
    lock.start_heartbeat()
    try:
        return _plan_and_run(args, src, dest, env_path, offsite)
    finally:
        lock.release()


def _acquire(lock: MoveLock) -> bool:
    if lock.acquire():
        return True
    print("Bekci gorevi su an yedek tasiyor; bitmesi bekleniyor (en fazla 30 dk)...", flush=True)
    return _wait(lock.acquire, LOCK_WAIT_S, "tasima kilidi bekleniyor")


def _plan_and_run(args, src: Path, dest: Path, env_path: Path, offsite: Path | None) -> int:
    # 3. Plan + onay
    plan = Plan(src, dest, offsite)
    print()
    plan.print()
    free = _free_bytes(dest)
    expected = free + plan.freed_on_dest()
    need = plan.to_copy + SPACE_MARGIN
    print(f"\nHedef disk bos alan: {_gb(free)} (silmelerden sonra ~{_gb(expected)}); gereken: {_gb(need)}")
    if expected < need:
        print("HATA: hedef diskte yer yetmiyor. Hicbir sey degismedi.")
        return 1
    if not args.yes and not _confirm():
        print("Vazgecildi: hicbir sey degismedi.")
        return 0

    # 4. Botu durdur
    if args.no_restart:
        return _apply(plan, src, dest, env_path, need, lambda: "atlandi (--no-restart)")
    print("\nBot durduruluyor...", flush=True)
    _wait_quiet(src)
    flag = MoveLock(Path(get_data_dir()), MAINT_NAME)
    problem = _stop_bot(flag)
    if problem:
        flag.release()
        print(f"HATA: {problem}. Hicbir sey degismedi; bot calismaya devam ediyor.")
        return 1
    print("Bot durdu.", flush=True)
    try:
        return _apply(plan, src, dest, env_path, need, lambda: _start_bot(flag, env_path))
    finally:
        if flag.held:  # hata ya da Ctrl+C: bot her durumda geri gelsin
            print("Bot baslatiliyor...", flush=True)
            print(f"Bot: {_start_bot(flag, env_path)}", flush=True)


def _apply(plan: Plan, src: Path, dest: Path, env_path: Path, need: int, start_bot) -> int:
    # 5. Sil, .env
    c_free_before = _free_bytes(src)
    freed_local, errors = _delete(plan.local_victims)
    freed_off, errors_off = _delete(plan.offsite_victims)
    errors += errors_off
    print(f"\nSilindi: C: {_gb(freed_local)}, offsite {_gb(freed_off)}")
    if _free_bytes(dest) < need:
        print(f"HATA: hedef diskte yer yetmiyor ({_gb(_free_bytes(dest))} bos). Tasima yapilmadi.")
        return 1
    changed = _set_env_var(env_path, ENV_KEY, str(dest))
    print(f".env: {ENV_KEY}={dest} ({'yazildi' if changed else 'zaten ayarliydi'})")
    from dotenv import dotenv_values

    if dotenv_values(env_path).get(ENV_KEY) != str(dest):
        print("HATA: .env geri okunurken deger farkli cikti. Tasima yapilmadi; ciktiyi Claude'a gonder.")
        return 1

    # 6. Kopyala, karsilastir, ayniysa orijinali sil
    print(f"\nTasiniyor: {len(plan.moves)} dosya, {_gb(_size(p for p in plan.moves if p.exists()))}", flush=True)
    print("  (her kopya tekrar okunup SHA-256 ile orijinalle karsilastirilir; ayniysa orijinal silinir)", flush=True)
    res = move_groups(plan.moves, dest, log=lambda msg: print(msg, flush=True))
    errors += res.errors
    skipped = [p for p in plan.recent + res.skipped_recent if p.exists()]

    # 7. Botu baslat
    print("\nBot baslatiliyor...", flush=True)
    restart = start_bot()
    print(f"Bot: {restart}", flush=True)

    # Ozet
    print("\nOZET")
    print(f"  Karsilastirma       : {res.verified_files} dosya orijinaliyle ayni (SHA-256)")
    print(f"  C:'de bosalan       : {_gb(freed_local + res.moved_bytes)}")
    print(f"  C: bos alan         : {_gb(_free_bytes(src))} (once {_gb(c_free_before)})")
    print(f"  Hedef disk bos alan : {_gb(_free_bytes(dest))}")
    print(f"  Yeni yedek klasoru  : {dest}")
    print(f"  Bot                 : {restart}")
    print(f"  {dest} icerigi:")
    _print_groups(sorted(p for p in dest.iterdir() if p.is_file() and not p.name.endswith(".partial")))
    if skipped:
        print(f"  Atlanan {len(skipped)} dosya (yaziliyordu): D: takili kaldikca bekci gorevi birkac dakikada tasir.")
    if errors:
        print("  SORUNLAR:")
        for e in errors:
            print(f"    {e}")
    if res.stopped:
        print("  Tasima yarida durdu: diski kontrol et. Betigi tekrar calistirabilirsin; D: takiliyken bekci gorevi de")
        print("  kalanlari kendisi tasir.")
    print(f"  Not: D: takili degilken yedekler C:'ye alinir (her turden en yeni {FALLBACK_KEEP} kopya);")
    print("  D: takilinca bekci gorevi (JunboDataWatchdog, 6 dk'da bir) onlari D:'ye tasir.")
    return 1 if errors else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nYarida kesildi. Betigi tekrar calistirabilirsin; kaldigi yerden devam eder.")
        sys.exit(130)
