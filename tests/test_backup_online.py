"""scripts/backup_databases.py -- SQLite online backup (2026-12-22).

Olay: yedek `shutil.copy2` ile canli DB'nin ham dosya kopyasiydi. WAL'da -wal
dosyasinda duran commit'li satirlar kopyaya girmiyordu; kopya sirasinda
checkpoint/yazma olursa kopya yirtik (bozuk) olabiliyordu
(sqlite.org/howtocorrupt.html 1.2). orderbook.db, actuals.db ve backtest.db icin
bu kopyalar TEK yedek. Artik: sqlite3 backup API'si (adim adim), kopyada
journal_mode=DELETE, -wal/-shm artiklari silinir, PRAGMA quick_check, `.part` ->
son ad; basarisiz denemenin yarim kopyasi silinir. Dosya adi, saklama (prefix
basina 7), 90 gun silme ve marker davranisi degismedi.
"""

from __future__ import annotations

import importlib.util
import re
import shutil
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "backup_databases.py"
_MOD_NAME = "backup_databases_online_test"
OWN_NAME = re.compile(r"^(bot|orderbook|actuals|backtest)_\d{8}_\d{6}\.db$")


@pytest.fixture
def bdb(tmp_path, monkeypatch):
    """Script'i gecici veri + yedek klasoruyle yukle (canli DB'ye dokunmaz)."""
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setenv("JUNBO_DATA_DIR", str(data))
    monkeypatch.setenv("JUNBO_BACKUP_DIR", str(tmp_path / "harici"))
    monkeypatch.setenv("JUNBO_BOT_DB", str(data / "bot.db"))
    spec = importlib.util.spec_from_file_location(_MOD_NAME, SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[_MOD_NAME] = mod
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "RETRY_DELAY", 0)
    yield mod
    sys.modules.pop(_MOD_NAME, None)


def _make_db(path: Path, mode: str, rows: int) -> None:
    con = sqlite3.connect(path)
    con.execute(f"PRAGMA journal_mode={mode}")
    con.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
    con.executemany("INSERT INTO t (v) VALUES (?)", [("x" * 100,) for _ in range(rows)])
    con.commit()
    con.close()  # son baglanti: WAL ana dosyaya checkpoint edilir


def _ro(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


def _count(path: Path) -> int:
    con = _ro(path)
    try:
        return con.execute("SELECT count(*) FROM t").fetchone()[0]
    finally:
        con.close()


def _ts(dt: datetime) -> str:
    return dt.strftime("%Y%m%d_%H%M%S")


def test_copy_contains_rows_committed_while_source_has_open_wal(bdb, tmp_path):
    """Commit'li ama checkpoint edilmemis (-wal'daki) satirlar kopyada olmali."""
    src = Path(bdb.SOURCE_DBS[0])
    _make_db(src, "wal", rows=100)
    writer = sqlite3.connect(src)
    try:
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.executemany("INSERT INTO t (v) VALUES (?)", [("wal",) for _ in range(250)])
        writer.commit()
        assert src.with_name(src.name + "-wal").stat().st_size > 0, "satirlar yalnizca -wal'da olmali"
        # Eski yontem (ana dosyanin ham kopyasi) bu 250 satiri kaybederdi.
        raw = tmp_path / "ham_kopya.db"
        shutil.copy2(src, raw)
        raw_con = sqlite3.connect(raw)  # WAL basligi: salt-okunur acis platforma bagli
        try:
            assert raw_con.execute("SELECT count(*) FROM t").fetchone()[0] == 100
        finally:
            raw_con.close()

        dst = bdb.BACKUP_DIR / "bot_20261222_120000.db"
        assert bdb.copy_with_retry(src, dst) is True
    finally:
        writer.close()

    assert _count(dst) == 350


def test_copy_passes_quick_check_and_is_self_contained(bdb):
    """Kopya quick_check'ten gecer, rollback-journal modundadir, artik dosya birakmaz."""
    src = Path(bdb.SOURCE_DBS[0])
    _make_db(src, "wal", rows=500)
    dst = bdb.BACKUP_DIR / "bot_20261222_120000.db"

    assert bdb.copy_with_retry(src, dst) is True

    assert bdb._quick_check(dst) == "ok"
    con = _ro(dst)
    try:
        assert con.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert con.execute("SELECT count(*) FROM t").fetchone()[0] == 500
    finally:
        con.close()
    # Baslik surum baytlari 1/1 = rollback journal; WAL kopyasi (2/2) katalog
    # salt-okunur actiginda -wal/-shm buyutuyordu.
    assert dst.read_bytes()[18:20] == b"\x01\x01"
    assert sorted(p.name for p in bdb.BACKUP_DIR.iterdir()) == [dst.name], ".part/-wal/-shm kalmamali"


def test_backup_once_keeps_naming_and_retention(bdb):
    """backup_once: <stem>_YYYYMMDD_HHMMSS.db, prefix basina 7, 90 gun, yabanci dosyalar."""
    assert bdb.KEEP_LAST_BY_PREFIX == {"bot": 7, "orderbook": 7, "backtest": 7, "actuals": 7}
    assert bdb.RETENTION_DAYS == 90
    data = bdb.DATA_DIR
    _make_db(Path(bdb.SOURCE_DBS[0]), "wal", rows=10)
    _make_db(data / "orderbook.db", "delete", rows=10)
    _make_db(data / "actuals.db", "delete", rows=10)
    _make_db(data / "backtest.db", "wal", rows=10)
    bdir = bdb.BACKUP_DIR
    now = datetime.now(timezone.utc)
    old = [bdir / f"orderbook_{_ts(now - timedelta(days=d))}.db" for d in range(10, 0, -1)]
    ancient = bdir / f"actuals_{_ts(now - timedelta(days=bdb.RETENTION_DAYS + 5))}.db"
    foreign = [
        bdir / f"bot_scheduled_{_ts(now - timedelta(days=1))}_000001.db",
        bdir / f"bot_startup_{_ts(now - timedelta(days=1))}_000001.db",
    ]
    for p in (*old, ancient, *foreign):
        p.write_bytes(b"x")

    res = bdb.backup_once()

    assert res["failed"] == []
    ts = res["timestamp"]
    new = sorted(b["backup"] for b in res["backed_up"])
    assert new == [f"{s}_{ts}.db" for s in ("actuals", "backtest", "bot", "orderbook")]
    assert all(OWN_NAME.match(n) for n in new)
    keep = bdb.KEEP_LAST_BY_PREFIX["orderbook"]
    assert sorted(p.name for p in bdir.glob("orderbook_*.db")) == sorted(
        [p.name for p in old[-(keep - 1) :]] + [f"orderbook_{ts}.db"]
    )
    assert not ancient.exists(), "90 gunden eski kopya silinmeli"
    assert all(p.exists() for p in foreign), "db_backup.py dosyalarina dokunulmamali"
    assert not list(bdir.glob("*.part*"))
    for name in new:
        assert _count(bdir / name) == 10


def test_stale_part_from_killed_run_is_removed(bdb):
    """Oldurulen kosunun `.part` artigi silinir; calisan kosununki ve yabanci dosya kalir."""
    now = datetime.now(timezone.utc)
    bdir = bdb.BACKUP_DIR
    stale_ts = _ts(now - timedelta(seconds=bdb.STALE_PART_SECONDS + 600))
    stale = [bdir / f"orderbook_{stale_ts}.db.part", bdir / f"orderbook_{stale_ts}.db.part-journal"]
    fresh = bdir / f"orderbook_{_ts(now - timedelta(minutes=5))}.db.part"
    foreign = bdir / f"baska_{stale_ts}.db.part"
    for p in (*stale, fresh, foreign):
        p.write_bytes(b"x")

    removed = bdb._remove_stale_parts()

    assert sorted(p.name for p in removed) == sorted(p.name for p in stale)
    assert fresh.exists() and foreign.exists()


def test_failed_backup_removes_partial_copy(bdb, monkeypatch):
    """Kopya yarida hata verirse `.part` ve -journal silinir; son ad hic olusmaz."""
    src = bdb.DATA_DIR / "orderbook.db"
    _make_db(src, "delete", rows=3000)
    dst = bdb.BACKUP_DIR / "orderbook_20261222_120000.db"
    real = bdb._online_backup
    partial_seen = []

    def _fails_midway(s, d, pages=bdb.BACKUP_STEP_PAGES, on_step=None):
        def _boom(remaining, total):
            partial_seen.append(d.exists() and remaining > 0)
            raise OSError("D: dolu (test)")

        return real(s, d, pages=8, on_step=_boom)

    monkeypatch.setattr(bdb, "_online_backup", _fails_midway)
    monkeypatch.setattr(bdb, "MAX_RETRIES", 2)

    assert bdb.copy_with_retry(src, dst) is False

    assert partial_seen == [True, True], "her denemede yarim kopya diskteydi"
    assert list(bdb.BACKUP_DIR.iterdir()) == []


def test_quick_check_failure_rejects_copy(bdb, monkeypatch):
    src = bdb.DATA_DIR / "orderbook.db"
    _make_db(src, "delete", rows=50)
    dst = bdb.BACKUP_DIR / "orderbook_20261222_120000.db"
    monkeypatch.setattr(bdb, "_quick_check", lambda p: "*** in database main *** Page 2: btreeInitPage error 11")
    monkeypatch.setattr(bdb, "MAX_RETRIES", 1)

    assert bdb.copy_with_retry(src, dst) is False
    assert list(bdb.BACKUP_DIR.iterdir()) == []


def test_quick_check_catches_damage_and_missing_copy(bdb):
    """Gercek bozulma 'ok' sayilmaz; kayip kopya icin bos DB yaratilip 'ok' denmez."""
    src = bdb.DATA_DIR / "orderbook.db"
    _make_db(src, "delete", rows=2000)
    dst = bdb.BACKUP_DIR / "orderbook_20261222_120000.db"
    assert bdb.copy_with_retry(src, dst) is True
    assert bdb._quick_check(dst) == "ok"

    con = sqlite3.connect(dst)
    page_size = con.execute("PRAGMA page_size").fetchone()[0]
    root = con.execute("SELECT rootpage FROM sqlite_master WHERE name = 't'").fetchone()[0]
    con.close()
    data = bytearray(dst.read_bytes())
    start = (root - 1) * page_size
    data[start : start + page_size] = b"\xff" * page_size  # tablonun kok sayfasi cop
    dst.write_bytes(bytes(data))
    assert bdb._quick_check(dst) != "ok"

    missing = bdb.BACKUP_DIR / "orderbook_20261222_130000.db.part"
    assert bdb._quick_check(missing) != "ok"
    assert not missing.exists(), "quick_check yeni (bos) DB yaratmamali"


def test_deadline_stops_without_retry(bdb, monkeypatch):
    src = bdb.DATA_DIR / "orderbook.db"
    _make_db(src, "delete", rows=3000)
    dst = bdb.BACKUP_DIR / "orderbook_20261222_120000.db"
    real = bdb._online_backup
    calls = []
    monkeypatch.setattr(bdb, "_online_backup", lambda s, d: calls.append(1) or real(s, d, pages=8))
    monkeypatch.setattr(bdb, "BACKUP_MAX_SECONDS", -1)

    assert bdb.copy_with_retry(src, dst) is False
    assert calls == [1], "zaman asimi tekrar denenmemeli"
    assert list(bdb.BACKUP_DIR.iterdir()) == []


def test_wal_source_snapshot_no_restart_writer_not_blocked(bdb):
    """WAL: adim aralarinda commit eden yazar beklemez, yedek bastan baslamaz."""
    src = Path(bdb.SOURCE_DBS[0])
    _make_db(src, "wal", rows=2000)
    writer = sqlite3.connect(src, timeout=0.05)
    commits = []

    def _write_between_steps(remaining, total):
        writer.execute("INSERT INTO t (v) VALUES ('adim arasi')")
        writer.commit()  # kilitlenirse OperationalError -> test kirilir
        commits.append(remaining)

    dst = bdb.BACKUP_DIR / "bot_20261222_120000.db"
    try:
        stats = bdb._online_backup(src, dst, pages=4, on_step=_write_between_steps)
    finally:
        writer.close()

    assert stats["journal_mode"] == "wal"
    assert stats["steps"] >= 10 and len(commits) == stats["steps"]
    assert stats["restarts"] == 0
    assert _count(dst) == 2000, "kopya yedegin basladigi anin goruntusu"
    assert _count(src) == 2000 + len(commits)


def test_rollback_source_restarts_then_locks_and_completes(bdb):
    """DELETE: yazar her adim arasinda commit eder -> bastan baslama; MAX_RESTARTS'tan sonra
    kalan tur okuma kilidiyle biter (sonsuz dongu yok), kopya tutarli."""
    src = bdb.DATA_DIR / "orderbook.db"
    _make_db(src, "delete", rows=2000)
    writer = sqlite3.connect(src, timeout=0.05)
    result = {"ok": 0, "locked": 0}

    def _write_between_steps(remaining, total):
        try:
            writer.execute("INSERT INTO t (v) VALUES ('adim arasi')")
            writer.commit()
            result["ok"] += 1
        except sqlite3.OperationalError:
            writer.rollback()
            result["locked"] += 1

    dst = bdb.BACKUP_DIR / "orderbook_20261222_120000.db"
    try:
        stats = bdb._online_backup(src, dst, pages=8, on_step=_write_between_steps)
    finally:
        writer.close()

    assert stats["journal_mode"] == "delete"
    assert stats["restarts"] == bdb.MAX_RESTARTS
    assert stats["pinned"] is True
    assert result["ok"] == bdb.MAX_RESTARTS, "kilitten once her commit bir bastan baslama"
    assert result["locked"] > 0, "kilitli turda yazar bekler"
    assert bdb._quick_check(dst) == "ok"
    assert _count(dst) == 2000 + result["ok"], "kopya kilit anindaki commit'li durum"
