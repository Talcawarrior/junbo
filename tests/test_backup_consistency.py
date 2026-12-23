"""Tutarli SQLite yedegi (2026-12-23, utils/sqlite_backup.py).

Kullanici: "Yedek isini duzelt". scripts/backup_databases.py canli DB'leri
shutil.copy2 ile duz kopyaliyordu: WAL DB'de -wal'daki islemler kopyaya
girmiyordu (asagidaki testte duz kopyada tablo bile yok) ve kopyayi acan bir
okuyucu yanina -wal/-shm olusturuyordu (PC'de bot_*/backtest_* yedeklerinin
yaninda gorulen dosyalar). db_backup.py dogru API'yi kullaniyordu ama dogrudan
gercek ada yaziyordu: restartta yarida kalan yedek (bot_startup_20261222_203728,
1.15 GB + -journal) gercek yedek gibi kaliyordu. Bot orderbook.db'ye 5 sn'de bir
yazar: kopya tek bir okuma islemi (anlik goruntu) icinde alinmazsa her yazista
bastan baslar ve hic bitmez.

Testler yalniz gecici klasore yazar; JUNBO_DATA_DIR gecici klasore verilir
(uretimde .env onu canli C:\\JUNBO data'ya ayarlar). Windows'ta acik dosya
silinemedigi icin her baglanti test icinde kapatilir.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import sqlite3
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import db_backup
from jobs import backup_job
from utils import sqlite_backup as sb
from utils.backup_mover import backup_files

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "backup_databases.py"
ROWS = 3000


def _live_wal_db(path: Path) -> sqlite3.Connection:
    """Bot gibi: WAL, checkpoint yok; satirlar yalniz -wal dosyasinda. Baglanti acik kalir."""
    con = sqlite3.connect(path)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA wal_autocheckpoint=0")
    con.execute("CREATE TABLE t (x INTEGER)")
    con.executemany("INSERT INTO t VALUES (?)", [(i,) for i in range(ROWS)])
    con.commit()
    return con


def _rollback_db(path: Path, rows: int = 20000) -> None:
    """orderbook.db gibi: varsayilan (DELETE) gunluk modu."""
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE t (x INTEGER)")
    con.executemany("INSERT INTO t VALUES (?)", [(i,) for i in range(rows)])
    con.commit()
    con.close()


def _count(path: Path) -> int:
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return con.execute("SELECT COUNT(*) FROM t").fetchone()[0]
    finally:
        con.close()


def _journal_mode(path: Path) -> str:
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return con.execute("PRAGMA journal_mode").fetchone()[0]
    finally:
        con.close()


def _names(directory: Path) -> set[str]:
    return {p.name for p in directory.iterdir()}


def _after_each_step(monkeypatch, hook) -> None:
    """online_backup'in her kopya adimindan sonra hook(kalan_sayfa) cagrilir (canli yazar taklidi)."""
    real = sqlite3.connect

    class _Conn(sqlite3.Connection):
        def backup(self, target, *, pages=-1, progress=None, name="main", sleep=0.25):
            def _progress(status, remaining, total):
                hook(remaining)
                if progress is not None:
                    progress(status, remaining, total)

            return super().backup(target, pages=pages, progress=_progress, name=name, sleep=sleep)

    monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: real(*a, factory=_Conn, **k))


def test_raw_copy_of_a_live_wal_db_loses_data_online_backup_does_not(tmp_path):
    live = tmp_path / "live.db"
    writer = _live_wal_db(live)
    try:
        shutil.copy2(live, tmp_path / "raw.db")  # eski yontem
        with pytest.raises(sqlite3.OperationalError, match="no such table"):
            _count(tmp_path / "raw.db")

        sb.online_backup(live, tmp_path / "safe.db")
    finally:
        writer.close()

    assert _count(tmp_path / "safe.db") == ROWS
    assert _journal_mode(tmp_path / "safe.db") == "delete", "tek dosya: okuyucu -wal/-shm olusturmaz"
    names = _names(tmp_path)
    assert not {"safe.db-wal", "safe.db-shm", "safe.db-journal", "safe.db.partial"} & names


def test_wal_copy_is_one_snapshot_while_the_bot_keeps_writing(tmp_path, monkeypatch):
    """bot.db (WAL): adimlar arasinda yazilan satirlar kopyayi bastan baslatmaz."""
    live = tmp_path / "bot.db"
    writer = _live_wal_db(live)
    left: list[int] = []

    def _bot_writes(remaining):
        left.append(remaining)
        assert len(left) < 500, "kopya bitmiyor: her yazista bastan basliyor"
        writer.execute("INSERT INTO t VALUES (-1)")
        writer.commit()

    try:
        with monkeypatch.context() as m:
            _after_each_step(m, _bot_writes)
            sb.online_backup(live, tmp_path / "copy.db", step_pages=1)
    finally:
        writer.close()

    assert len(left) > 3 and left[-1] == 0
    assert all(a > b for a, b in zip(left, left[1:])), "kopya bastan baslamamali"
    assert _count(tmp_path / "copy.db") == ROWS, "kopya ilk anin goruntusu"
    assert _count(live) == ROWS + len(left), "bot yazmaya devam etti"


def test_rollback_db_writers_wait_during_the_copy_then_continue(tmp_path, monkeypatch):
    """orderbook.db (rollback journal): kopya boyunca yazar bekler, kopya bitince yazar."""
    src = tmp_path / "orderbook.db"
    _rollback_db(src)
    seen: list[str] = []

    def _bot_writes(_remaining):
        assert len(seen) < 500, "kopya bitmiyor: her yazista bastan basliyor"
        con = sqlite3.connect(src, timeout=0)
        try:
            con.execute("INSERT INTO t VALUES (-1)")
            con.commit()
            seen.append("yazdi")
        except sqlite3.OperationalError as exc:
            seen.append(str(exc))
        finally:
            con.rollback()
            con.close()

    with monkeypatch.context() as m:
        _after_each_step(m, _bot_writes)
        sb.online_backup(src, tmp_path / "copy.db", step_pages=5)

    assert len(seen) > 3 and set(seen) == {"database is locked"}
    assert _count(tmp_path / "copy.db") == 20000
    con = sqlite3.connect(src, timeout=0)
    try:
        con.execute("INSERT INTO t VALUES (-1)")
        con.commit()
    finally:
        con.close()
    assert _count(src) == 20001


def test_not_enough_space_writes_nothing(tmp_path, monkeypatch):
    src = tmp_path / "bot.db"
    _rollback_db(src, rows=10)
    monkeypatch.setattr(sb.shutil, "disk_usage", lambda p: SimpleNamespace(free=sb.MIN_FREE_MB * 2**20))

    with pytest.raises(sb.NotEnoughSpace):
        sb.online_backup(src, tmp_path / "copy.db")

    assert _names(tmp_path) == {"bot.db"}


def test_deadline_aborts_and_leaves_nothing(tmp_path):
    src = tmp_path / "orderbook.db"
    _rollback_db(src)

    with pytest.raises(TimeoutError):
        sb.online_backup(src, tmp_path / "copy.db", step_pages=1, deadline_s=0)

    assert _names(tmp_path) == {"orderbook.db"}


def test_failed_check_leaves_nothing_under_the_final_name(tmp_path, monkeypatch):
    src = tmp_path / "bot.db"
    _rollback_db(src, rows=10)
    monkeypatch.setattr(sb, "_check", lambda path, pragma: False)

    with pytest.raises(sqlite3.DatabaseError, match="quick_check failed"):
        sb.online_backup(src, tmp_path / "copy.db")

    assert _names(tmp_path) == {"bot.db"}


def test_source_that_is_not_a_database_fails_cleanly(tmp_path):
    src = tmp_path / "bot.db"
    src.write_bytes(b"bu bir veritabani degil" * 100)

    with pytest.raises(sqlite3.DatabaseError):
        sb.online_backup(src, tmp_path / "copy.db")

    assert _names(tmp_path) == {"bot.db"}


def test_stale_partials_are_removed_fresh_ones_and_others_kept(tmp_path):
    old = time.time() - sb.STALE_PARTIAL_S - 60
    for name in ("bot_startup_1.db.partial", "bot_startup_1.db.partial-journal", "orderbook_1.db.partial"):
        (tmp_path / name).write_bytes(b"x")
        os.utime(tmp_path / name, (old, old))
    (tmp_path / "bot_startup_2.db.partial").write_bytes(b"x")  # su an yaziliyor
    (tmp_path / "bot_startup_3.db").write_bytes(b"x")  # gercek yedek
    os.utime(tmp_path / "bot_startup_3.db", (old, old))

    removed = sb.remove_stale_partials(tmp_path, ["bot_"])

    assert sorted(p.name for p in removed) == ["bot_startup_1.db.partial", "bot_startup_1.db.partial-journal"]
    assert _names(tmp_path) == {"orderbook_1.db.partial", "bot_startup_2.db.partial", "bot_startup_3.db"}


def test_mover_ignores_copies_still_being_written(tmp_path):
    for name in ("bot_20261223_001301.db", "bot_20261224_001301.db.partial", "bot_20261224_001301.db.partial-journal"):
        (tmp_path / name).write_bytes(b"x")

    assert [p.name for p in backup_files(tmp_path)] == ["bot_20261223_001301.db"]


_MOD_NAME = "backup_databases_consistency_test"


def _load_script(monkeypatch):
    spec = importlib.util.spec_from_file_location(_MOD_NAME, SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[_MOD_NAME] = mod
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "RETRY_DELAY", 0)
    return mod


@pytest.fixture
def bdb(tmp_path, monkeypatch):
    """scripts/backup_databases.py, veri klasoru gecici; D: klasoru tanimsiz (C: yedek klasoru)."""
    monkeypatch.setenv("JUNBO_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("JUNBO_BACKUP_DIR", raising=False)
    monkeypatch.delenv("JUNBO_BOT_DB", raising=False)
    yield _load_script(monkeypatch)
    sys.modules.pop(_MOD_NAME, None)


def test_daily_backup_removes_stale_partials_on_d_and_on_c(tmp_path, monkeypatch):
    """D: takiliyken yedek D:'ye gider; C:'de kalan yarim kopyayi (7 GB'a kadar) da bu is siler."""
    data, d_dir = tmp_path / "data", tmp_path / "D"
    c_dir = data / "backups"
    c_dir.mkdir(parents=True)
    d_dir.mkdir()
    for name in ("bot.db", "orderbook.db", "actuals.db", "backtest.db"):
        _rollback_db(data / name, rows=10)
    old = time.time() - sb.STALE_PARTIAL_S - 60
    stale = [c_dir / "bot_startup_20261222_203728_798543.db.partial", d_dir / "orderbook_20261222_031500.db.partial"]
    for p in stale:
        p.write_bytes(b"x")
        os.utime(p, (old, old))
    (c_dir / "bot_scheduled_20261223_120000_000000.db.partial").write_bytes(b"x")  # su an yaziliyor
    monkeypatch.setenv("JUNBO_DATA_DIR", str(data))
    monkeypatch.setenv("JUNBO_BACKUP_DIR", str(d_dir))
    monkeypatch.delenv("JUNBO_BOT_DB", raising=False)
    try:
        mod = _load_script(monkeypatch)
        mod.main(["--force"])
    finally:
        sys.modules.pop(_MOD_NAME, None)

    assert mod.BACKUP_DIR == d_dir and not any(p.exists() for p in stale)
    assert _names(c_dir) == {"bot_scheduled_20261223_120000_000000.db.partial"}
    assert sorted(p.name.split("_")[0] for p in d_dir.glob("*.db")) == ["actuals", "backtest", "bot", "orderbook"]


def test_daily_backup_copies_the_live_wal_db_consistently(tmp_path, bdb):
    writer = _live_wal_db(tmp_path / "bot.db")
    try:
        for name in ("orderbook.db", "actuals.db", "backtest.db"):
            _rollback_db(tmp_path / name, rows=50)
        bdb.main(["--force"])
    finally:
        writer.close()

    backups = tmp_path / "backups"
    bot = [p for p in backups.glob("bot_2*.db")]
    assert len(bot) == 1 and _count(bot[0]) == ROWS
    assert sorted(p.name.split("_")[0] for p in backups.glob("*.db")) == ["actuals", "backtest", "bot", "orderbook"]
    assert not [n for n in _names(backups) if n.endswith(("-wal", "-shm", "-journal")) or ".partial" in n]


def test_daily_backup_skips_a_db_that_would_fill_the_disk(tmp_path, bdb, monkeypatch):
    for name in ("bot.db", "orderbook.db", "actuals.db", "backtest.db"):
        _rollback_db(tmp_path / name, rows=10)
    monkeypatch.setattr(sb.shutil, "disk_usage", lambda p: SimpleNamespace(free=10 * 2**20))

    with pytest.raises(SystemExit) as exc:
        bdb.main(["--force"])

    assert exc.value.code == 1
    assert not list((tmp_path / "backups").glob("*_2*.db*"))


def test_copy_with_retry_retries_io_errors_not_a_deadline_or_full_disk(bdb, tmp_path, monkeypatch):
    calls = []

    def flaky(src, dst, **kw):
        calls.append(kw)
        raise OSError("disk cikarildi")

    monkeypatch.setattr(bdb, "MAX_RETRIES", 3)
    monkeypatch.setattr(bdb, "online_backup", flaky)
    assert bdb.copy_with_retry(tmp_path / "a.db", tmp_path / "b.db") is False
    assert len(calls) == 3 and calls[0]["deadline_s"] == bdb.BACKUP_DEADLINE_S

    calls.clear()

    def slow(src, dst, **kw):
        calls.append(kw)
        raise TimeoutError("45 dk")

    monkeypatch.setattr(bdb, "online_backup", slow)
    assert bdb.copy_with_retry(tmp_path / "a.db", tmp_path / "b.db") is False
    assert len(calls) == 1

    calls.clear()

    def full(src, dst, **kw):
        calls.append(kw)
        raise sb.NotEnoughSpace("C: dolu")

    monkeypatch.setattr(bdb, "online_backup", full)
    assert bdb.copy_with_retry(tmp_path / "a.db", tmp_path / "b.db") is False
    assert len(calls) == 1


@pytest.fixture
def bot_db(tmp_path, monkeypatch):
    """db_backup gecici bir bot DB'sini gecici bir klasore yedekler."""
    db = tmp_path / "bot.db"
    _rollback_db(db, rows=25)
    backups = tmp_path / "yedek"
    backups.mkdir()
    monkeypatch.setattr(db_backup, "DB_PATH", str(db))
    monkeypatch.setattr(db_backup, "BACKUP_DIR", str(backups))
    monkeypatch.delenv("JUNBO_OFFSITE_DIR", raising=False)
    return backups


def test_bot_backup_is_renamed_only_after_the_check(bot_db):
    path = db_backup.create_backup("manual")

    assert path and Path(path).parent == bot_db and _count(Path(path)) == 25
    assert _names(bot_db) == {Path(path).name}


def test_bot_backup_that_fails_the_check_is_not_kept(bot_db, monkeypatch, capsys):
    monkeypatch.setattr(sb, "_check", lambda path, pragma: False)

    assert db_backup.create_backup("manual") is None

    assert _names(bot_db) == set(), "eskiden kontrolu gecemeyen yedek de saklaniyordu"
    assert "integrity_check failed" in capsys.readouterr().out


def test_bot_backup_skips_when_the_disk_would_fill(bot_db, monkeypatch, capsys):
    monkeypatch.setattr(sb.shutil, "disk_usage", lambda p: SimpleNamespace(free=10 * 2**20))

    assert db_backup.create_backup("manual") is None

    assert _names(bot_db) == set()
    assert "MB free" in capsys.readouterr().out


def test_scheduled_backup_is_tried_once_a_day_even_when_it_fails(tmp_path, monkeypatch):
    """Ayar dongusu 120 sn'de bir cagirir; basarisiz yedek 2 dk'da bir 2.4 GB yeniden yaziliyordu."""
    monkeypatch.setattr(backup_job, "BACKUP_DIR", str(tmp_path))
    monkeypatch.setattr(backup_job, "MARKER_PATH", str(tmp_path / ".last_backup_run"))
    calls: list[str] = []
    monkeypatch.setattr(db_backup, "create_backup", lambda label: calls.append(label))  # None = basarisiz

    assert backup_job.run_backup_once() is None
    assert backup_job.run_backup_once() is None

    assert calls == ["scheduled"]


def test_bot_backup_removes_partials_left_by_a_killed_backup(bot_db):
    old = time.time() - sb.STALE_PARTIAL_S - 60
    killed = "bot_startup_20261222_203728_798543.db.partial"
    for name in (killed, killed + "-journal"):
        (bot_db / name).write_bytes(b"x" * 1000)
        os.utime(bot_db / name, (old, old))

    path = db_backup.create_backup("manual")

    assert _names(bot_db) == {Path(path).name}
