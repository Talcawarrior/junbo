"""utils/backup_mover + scripts/sync_backups.py + data_watchdog adimi (2026-12-22).

Kullanici: "d her zaman takili degil, yokken c ye alinacak, varken, oraya
tasinacak". D: (JUNBO_BACKUP_DIR) yokken C:'ye (<veri>/backups) alinan yedekler
D: takilinca tasinir: bir yedek yan dosyalariyla birlikte, yazilmakta olan
atlanir, yarida kalan kopya tamamlanir, hedefte yer yoksa hicbir sey yazilmaz,
iki tasima ayni anda calismaz (kilit).

Her test JUNBO_DATA_DIR'i gecici klasore verir: uretim makinesinde .env onu
C:\\JUNBO data'ya ayarlar ve C: yedek klasoru CANLI yedeklerdir.
"""

from __future__ import annotations

import ast
import importlib.util
import os
import sys
import time
from pathlib import Path

import pytest

from utils import backup_mover as bm

ROOT = Path(__file__).resolve().parent.parent
HOUR_AGO = time.time() - 3600


def _make(directory: Path, files: dict[str, int], mtime: float = HOUR_AGO) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for name, size in files.items():
        p = directory / name
        p.write_bytes(name.encode()[:1] * size)
        os.utime(p, (mtime, mtime))


def _names(directory: Path) -> set[str]:
    return {p.name for p in directory.iterdir()} if directory.exists() else set()


GROUP = {
    "bot_scheduled_20261201_000000_000001.db": 30,
    "bot_scheduled_20261201_000000_000001.db-wal": 4,
    "bot_scheduled_20261201_000000_000001.db-shm": 2,
}
SINGLE = {"orderbook_20261201_031500.db": 70}


@pytest.fixture(autouse=True)
def _no_real_disk_checks(monkeypatch):
    """Gercek diskin bos alani (C: dolu olabilir) testi etkilemesin."""
    monkeypatch.setattr(bm, "MIN_FREE_AFTER", 0)


@pytest.fixture
def dirs(tmp_path, monkeypatch):
    """C: yedek klasoru (tmp/data/backups) ve takili olmayan D: (tmp/D/backups)."""
    data = tmp_path / "data"
    ext = tmp_path / "D" / "backups"
    monkeypatch.setenv("JUNBO_DATA_DIR", str(data))
    monkeypatch.setenv("JUNBO_BACKUP_DIR", str(ext))
    return data / "backups", ext


def test_move_groups_moves_backup_with_its_sidecars(tmp_path):
    src, dest = tmp_path / "src", tmp_path / "dest"
    _make(src, {**GROUP, **SINGLE})
    dest.mkdir()

    res = bm.move_groups(bm.backup_files(src), dest, log=None)

    assert res.errors == [] and not res.stopped
    assert _names(src) == set()
    assert _names(dest) == set(GROUP) | set(SINGLE)
    for name, size in {**GROUP, **SINGLE}.items():
        assert (dest / name).stat().st_size == size
        assert abs((dest / name).stat().st_mtime - HOUR_AGO) < 2
    assert res.moved_files == 4 and res.moved_bytes == 106


def test_backup_being_written_is_left_with_its_sidecars(tmp_path):
    src, dest = tmp_path / "src", tmp_path / "dest"
    _make(src, {**GROUP, **SINGLE})
    os.utime(src / "bot_scheduled_20261201_000000_000001.db-wal", None)  # simdi yaziliyor
    dest.mkdir()

    ready, recent = bm.split_recent(bm.backup_files(src))
    assert {p.name for p in recent} == set(GROUP)
    res = bm.move_groups(bm.backup_files(src), dest, log=None)

    assert _names(src) == set(GROUP)
    assert _names(dest) == set(SINGLE)
    assert {p.name for p in res.skipped_recent} == set(GROUP)


def test_interrupted_copy_is_redone_and_complete_copy_kept(tmp_path):
    src, dest = tmp_path / "src", tmp_path / "dest"
    _make(src, {**GROUP, **SINGLE})
    dest.mkdir()
    (dest / "orderbook_20261201_031500.db.partial").write_bytes(b"x" * 5)  # yarida kalmis
    (dest / "bot_scheduled_20261201_000000_000001.db").write_bytes(b"b" * 30)  # tam kopya

    res = bm.move_groups(bm.backup_files(src), dest, log=None)

    assert res.errors == []
    assert _names(src) == set()
    assert _names(dest) == set(GROUP) | set(SINGLE)
    assert (dest / "orderbook_20261201_031500.db").stat().st_size == 70


def test_sources_are_kept_until_the_whole_backup_is_copied(tmp_path, monkeypatch):
    src, dest = tmp_path / "src", tmp_path / "dest"
    _make(src, GROUP)
    dest.mkdir()
    real_copy = bm._copy_with_progress

    def fail_on_wal(s, d, size, log):
        if s.name.endswith("-wal"):
            raise OSError("disk cikarildi")
        return real_copy(s, d, size, log)

    monkeypatch.setattr(bm, "_copy_with_progress", fail_on_wal)

    res = bm.move_groups(bm.backup_files(src), dest, log=None)

    assert res.stopped and res.errors
    assert _names(src) == set(GROUP), "yedegin hicbir kaynak dosyasi silinmemeli"
    assert not any(p.name.endswith(".partial") for p in dest.iterdir())


def test_backup_pruned_during_the_move_is_skipped_not_an_error(tmp_path, monkeypatch):
    src, dest = tmp_path / "src", tmp_path / "dest"
    _make(src, {**GROUP, **SINGLE})
    dest.mkdir()
    real_copy = bm._copy_with_progress

    def copy_then_vanish(s, d, size, log):
        if s.name in SINGLE:
            s.unlink()  # bot sonraki yedekte budadi
            raise FileNotFoundError(s)
        return real_copy(s, d, size, log)

    monkeypatch.setattr(bm, "_copy_with_progress", copy_then_vanish)

    res = bm.move_groups(bm.backup_files(src), dest, log=None)

    assert res.errors == [] and not res.stopped
    assert _names(dest) == set(GROUP)
    assert _names(src) == set()


def test_corrupt_copy_is_caught_and_the_original_kept(tmp_path, monkeypatch):
    """Kopya tekrar okununca orijinalle ayni degilse orijinal SILINMEZ, bozuk kopya kalmaz."""
    src, dest = tmp_path / "src", tmp_path / "dest"
    _make(src, {**GROUP, **SINGLE})
    dest.mkdir()
    real_copy = bm._copy_with_progress

    def flip_a_byte(s, d, size, log):
        digest = real_copy(s, d, size, log)
        if s.name in SINGLE:  # USB yazarken bir bayt bozuldu
            data = bytearray(d.read_bytes())
            data[0] ^= 0xFF
            d.write_bytes(bytes(data))
        return digest

    monkeypatch.setattr(bm, "_copy_with_progress", flip_a_byte)

    res = bm.move_groups(bm.backup_files(src), dest, log=None)

    assert res.stopped and "ayni degil" in res.errors[0]
    assert (src / "orderbook_20261201_031500.db").exists(), "orijinal silinmemeli"
    assert not (dest / "orderbook_20261201_031500.db").exists()
    assert not (dest / "orderbook_20261201_031500.db.partial").exists()
    assert _names(dest) == set(GROUP) and res.verified_files == len(GROUP)


def test_same_size_but_different_copy_on_destination_is_replaced(tmp_path):
    src, dest = tmp_path / "src", tmp_path / "dest"
    _make(src, SINGLE)
    dest.mkdir()
    (dest / "orderbook_20261201_031500.db").write_bytes(b"z" * 70)  # boyut ayni, icerik farkli

    res = bm.move_groups(bm.backup_files(src), dest, log=None)

    assert res.errors == []
    assert (dest / "orderbook_20261201_031500.db").read_bytes() == b"o" * 70
    assert _names(src) == set()


def test_original_changed_during_the_copy_is_not_deleted(tmp_path, monkeypatch):
    src, dest = tmp_path / "src", tmp_path / "dest"
    _make(src, SINGLE)
    dest.mkdir()
    real_copy = bm._copy_with_progress

    def copy_then_touch(s, d, size, log):
        digest = real_copy(s, d, size, log)
        with open(s, "ab") as f:  # biri orijinale yazdi
            f.write(b"+")
        return digest

    monkeypatch.setattr(bm, "_copy_with_progress", copy_then_touch)

    res = bm.move_groups(bm.backup_files(src), dest, log=None)

    assert (src / "orderbook_20261201_031500.db").exists(), "degisen orijinal silinmemeli"
    assert {p.name for p in res.skipped_recent} == set(SINGLE)
    assert res.moved_files == 0


def test_copy_error_stops_and_keeps_sources(tmp_path):
    src = tmp_path / "src"
    _make(src, {**GROUP, **SINGLE})
    blocker = tmp_path / "D_cikarildi"
    blocker.write_text("dosya", encoding="utf-8")

    res = bm.move_groups(bm.backup_files(src), blocker / "backups", log=None)

    assert res.stopped and res.errors
    assert _names(src) == set(GROUP) | set(SINGLE)


def test_no_space_on_destination_writes_nothing(tmp_path, monkeypatch):
    src, dest = tmp_path / "src", tmp_path / "dest"
    _make(src, {**GROUP, **SINGLE})
    dest.mkdir()
    monkeypatch.setattr(bm, "MIN_FREE_AFTER", 10**15)  # hicbir disk bu kadar bos degil

    res = bm.move_groups(bm.backup_files(src), dest, log=None)

    assert res.stopped and "yer yok" in res.errors[0]
    assert _names(src) == set(GROUP) | set(SINGLE)
    assert _names(dest) == set()


def test_time_budget_stops_before_next_backup(tmp_path):
    src, dest = tmp_path / "src", tmp_path / "dest"
    _make(src, {**GROUP, **SINGLE})
    dest.mkdir()

    res = bm.move_groups(bm.backup_files(src), dest, log=None, budget_s=0)

    assert res.out_of_time and res.errors == []
    assert _names(dest) == set(GROUP)  # ilk yedek (yan dosyalariyla) tasindi, sonraki turda devam
    assert _names(src) == set(SINGLE)


def test_backup_files_ignores_other_files(tmp_path):
    src = tmp_path / "src"
    _make(
        src,
        {
            **SINGLE,
            "bias_params_pre_main_write_20261201.sqlite": 2,
            ".last_backup_run": 1,
            ".backup_move.lock": 1,
            "bot_scheduled_20261202_000000_000001.db.partial": 3,
        },
    )
    (src / "bot_klasor").mkdir()

    assert [p.name for p in bm.backup_files(src)] == list(SINGLE)


def test_lock_is_exclusive_and_stale_lock_is_taken_over(tmp_path):
    first, second = bm.MoveLock(tmp_path), bm.MoveLock(tmp_path)
    assert first.acquire()
    assert not second.acquire()

    old = time.time() - bm.LOCK_STALE_S - 5  # sahibi oldu (gorev sonlandirildi)
    os.utime(first.path, (old, old))
    assert second.acquire()
    second.release()
    assert not second.path.exists()


def test_heartbeat_keeps_the_lock_fresh(tmp_path):
    lock = bm.MoveLock(tmp_path)
    assert lock.acquire()
    old = time.time() - 3600
    os.utime(lock.path, (old, old))

    lock.start_heartbeat(every_s=0.05)
    deadline = time.time() + 5
    while lock.path.stat().st_mtime < time.time() - 60 and time.time() < deadline:
        time.sleep(0.05)

    assert lock.path.stat().st_mtime > time.time() - 60
    lock.release()
    assert not lock.path.exists()


def test_nothing_pending_while_external_disk_missing(dirs):
    fallback, ext = dirs
    _make(fallback, {**GROUP, **SINGLE})

    assert bm.pending_fallback_files() == []
    assert bm.sync_fallback_backups(log=None) is None
    assert _names(fallback) == set(GROUP) | set(SINGLE)
    assert not ext.parent.exists(), "takili olmayan diskin klasoru olusturulmamali"


def test_nothing_pending_without_external_dir_setting(dirs, monkeypatch):
    fallback, _ = dirs
    monkeypatch.delenv("JUNBO_BACKUP_DIR")
    _make(fallback, SINGLE)

    assert bm.pending_fallback_files() == []


def test_sync_moves_fallback_backups_once_disk_is_back(dirs):
    fallback, ext = dirs
    _make(fallback, {**GROUP, **SINGLE, "bias_params_pre_main_write_20261201.sqlite": 2})
    _make(fallback, {"orderbook_20261202_031500.db": 9}, mtime=time.time())  # yaziliyor
    ext.mkdir(parents=True)  # D: takildi

    assert {p.name for p in bm.pending_fallback_files()} == set(GROUP) | set(SINGLE)
    res = bm.sync_fallback_backups(log=None)

    assert res is not None and res.errors == []
    assert _names(ext) == set(GROUP) | set(SINGLE)
    assert _names(fallback) == {"bias_params_pre_main_write_20261201.sqlite", "orderbook_20261202_031500.db"}


def test_sync_waits_while_another_move_holds_the_lock(dirs):
    fallback, ext = dirs
    _make(fallback, SINGLE)
    ext.mkdir(parents=True)
    held = bm.MoveLock(fallback)
    assert held.acquire()
    try:
        assert bm.sync_fallback_backups(log=None) is None
        assert _names(fallback) == set(SINGLE) | {bm.LOCK_NAME}
    finally:
        held.release()


def _load(rel: str, name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_sync_backups_script_moves_and_logs(dirs, tmp_path):
    fallback, ext = dirs
    _make(fallback, SINGLE)
    ext.mkdir(parents=True)
    mod = _load("scripts/sync_backups.py", "sync_backups_under_test")
    try:
        assert mod.main([]) == 0
    finally:
        sys.modules.pop("sync_backups_under_test", None)

    assert _names(ext) == set(SINGLE)
    log = (tmp_path / "data" / "logs" / "backup_sync.log").read_text(encoding="utf-8")
    assert "tasindi: 1 dosya" in log


def test_sync_backups_script_is_quiet_when_nothing_to_do(dirs, tmp_path):
    mod = _load("scripts/sync_backups.py", "sync_backups_under_test")
    try:
        assert mod.main([]) == 0
    finally:
        sys.modules.pop("sync_backups_under_test", None)
    assert not (tmp_path / "data" / "logs" / "backup_sync.log").exists()


@pytest.fixture
def watchdog(dirs):
    mod = _load("scripts/data_watchdog.py", "data_watchdog_under_test")
    yield mod
    sys.modules.pop("data_watchdog_under_test", None)


def test_watchdog_runs_sync_only_when_disk_is_back_and_backups_wait(dirs, watchdog, monkeypatch):
    fallback, ext = dirs
    calls = []
    monkeypatch.setattr(watchdog, "run_script", lambda rel: calls.append(rel) or True)
    _make(fallback, SINGLE)

    watchdog._sync_backups_if_pending()  # D: yok
    assert calls == []

    ext.mkdir(parents=True)  # D: takildi
    watchdog._sync_backups_if_pending()
    assert calls == [r"scripts\sync_backups.py"]


def test_watchdog_sync_step_runs_last():
    """Tasima uzun surebilir: veri tazeligi, yedek ve DB bakim adimlarini bekletmemeli."""
    tree = ast.parse((ROOT / "scripts" / "data_watchdog.py").read_text(encoding="utf-8"))
    main = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "main")
    last = main.body[-1]
    assert isinstance(last, ast.Expr) and isinstance(last.value, ast.Call)
    assert getattr(last.value.func, "id", None) == "_sync_backups_if_pending"
