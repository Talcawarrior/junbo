"""scripts/migrate_backups_to_d.py: yedekleri C:'den D:'ye tasiyan tek seferlik betik (2026-12-22).

Betik dosya siler; bu testler yalnizca beklenen dosyalarin silindigini, kalanlarin
eksiksiz tasindigini, yer yetmezse hicbir seyin degismedigini ve yarida kalan
tasimanin tekrar calistirmada tamamlandigini dogrular. Ag yok: bot API'si yerel
sahte sunucudur.

2026-12-23 (kullanici: "botu durdur kopyayi yap, orijinal ve kopyayi karsilastir
OK se orijinali sil"): betik botu bakim bayragiyla durdurur. Testler GERCEK
JunboBot servisine ve bot API'sine dokunmaz: `mig` fixture'i servis/API
cagrilarini hata veren sahtelerle degistirir, bayrak gecici klasore yazilir
(uretimde .env JUNBO_DATA_DIR'i C:\\JUNBO data'ya ayarlar ve oradaki bayrak
canli botu durdurur).
"""

from __future__ import annotations

import importlib.util
import os
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from utils import backup_mover

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "migrate_backups_to_d.py"
_MOD_NAME = "migrate_backups_to_d_test"
HOUR_AGO = time.time() - 3600

SRC_FILES = {
    # db_backup: scheduled 10 -> 7, startup 5 -> 3, test kopyalari -> 0, pre_reset 2 kalir
    **{f"bot_scheduled_202612{d:02d}_000000_000000.db": 10 for d in range(1, 11)},
    **{f"bot_startup_202612{d:02d}_000000_000000.db": 20 for d in range(1, 6)},
    "bot_startup_20261201_000000_000000.db-wal": 5,
    "bot_test_20261201_000000_000000.db": 30,
    "bot_test_20261202_000000_000000.db": 30,
    "bot_pre_reset_test_20261201_000000_000000.db": 40,
    "bot_pre_reset_20261201_000000_000000.db": 7,
    "bot_pre_reset_20261202_000000_000000.db": 7,
    # backup_databases.py: kendi sinirini kendisi uygular, oldugu gibi tasinir
    "bot_20261201_031500.db": 50,
    "bot_20261201_031500.db-wal": 1,
    "bot_20261201_031500.db-shm": 1,
    "orderbook_20261201_031500.db": 70,
    "backtest_20261201_031500.db": 60,
    "backtest_20261201_031500.db-wal": 1,
    "actuals_20261201_031500.db": 3,
    # C:'de kalir
    "bias_params_pre_main_write_20261201.sqlite": 2,
    ".last_backup_run": 1,
}
DELETED = {
    *(f"bot_scheduled_202612{d:02d}_000000_000000.db" for d in (1, 2, 3)),
    "bot_startup_20261201_000000_000000.db",
    "bot_startup_20261201_000000_000000.db-wal",
    "bot_startup_20261202_000000_000000.db",
    "bot_test_20261201_000000_000000.db",
    "bot_test_20261202_000000_000000.db",
    "bot_pre_reset_test_20261201_000000_000000.db",
}
STAYS = {"bias_params_pre_main_write_20261201.sqlite", ".last_backup_run"}
MOVED = set(SRC_FILES) - DELETED - STAYS

OFFSITE_FILES = {
    **{f"bot_scheduled_202612{d:02d}_000000_000000.db.enc": 10 for d in range(1, 10)},
    **{f"bot_scheduled_202612{d:02d}_000000_000000.db.enc.salt": 1 for d in range(1, 10)},
    "bot_test_20261201_000000_000000.db.enc": 30,
    "bot_test_20261201_000000_000000.db.enc.salt": 1,
    "bot_startup_20261201_000000_000000.db": 20,
}
OFFSITE_KEPT = {
    *(f"bot_scheduled_202612{d:02d}_000000_000000.db.enc" for d in range(3, 10)),
    *(f"bot_scheduled_202612{d:02d}_000000_000000.db.enc.salt" for d in range(3, 10)),
    "bot_startup_20261201_000000_000000.db",
}


def _seed(directory: Path, files: dict[str, int]) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for name, size in files.items():
        p = directory / name
        p.write_bytes(name.encode()[:1] * size)
        os.utime(p, (HOUR_AGO, HOUR_AGO))


def _names(directory: Path) -> set[str]:
    return {p.name for p in directory.iterdir()}


@pytest.fixture
def mig(monkeypatch):
    spec = importlib.util.spec_from_file_location(_MOD_NAME, SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[_MOD_NAME] = mod
    spec.loader.exec_module(mod)

    def _no_real_bot(*args, **kwargs):
        raise AssertionError("test gercek JunboBot servisine / bot API'sine dokunmamali")

    for name in ("_bot_state", "_net_stop", "_status_ok"):
        monkeypatch.setattr(mod, name, _no_real_bot)
    yield mod
    sys.modules.pop(_MOD_NAME, None)


@pytest.fixture
def layout(tmp_path, monkeypatch):
    src = tmp_path / "C" / "JUNBO data" / "backups"
    dest = tmp_path / "D" / "JUNBO data" / "backups" / "gunluk"
    offsite = tmp_path / "D" / "JUNBO data" / "offsite_backups"
    env = tmp_path / "repo" / ".env"
    _seed(src, SRC_FILES)
    _seed(offsite, OFFSITE_FILES)
    env.parent.mkdir()
    env.write_bytes(b"DB_PATH=C:\\JUNBO data\\bot.db\r\nJUNBO_DATA_DIR=C:\\JUNBO data\r\n")
    monkeypatch.setenv("JUNBO_OFFSITE_DIR", str(offsite))
    monkeypatch.setenv("JUNBO_DATA_DIR", str(src.parent))  # bakim bayragi buraya, canli veri klasorune degil
    # Gercek diskin bos alani (testin gecici klasoru dolu C:'de olabilir) sonucu etkilemesin.
    monkeypatch.setattr(backup_mover, "MIN_FREE_AFTER", 0)
    args = ["--src", str(src), "--dest", str(dest), "--env", str(env), "--yes", "--no-restart", "--skip-tests"]
    return src, dest, offsite, env, args


def test_full_run_prunes_cleans_and_moves(mig, layout):
    src, dest, offsite, env, args = layout

    assert mig.main(args) == 0

    assert _names(src) == STAYS
    assert _names(dest) == MOVED
    for name in MOVED:
        assert (dest / name).stat().st_size == SRC_FILES[name]
        assert abs((dest / name).stat().st_mtime - HOUR_AGO) < 2  # copystat
    assert _names(offsite) == OFFSITE_KEPT
    text = env.read_bytes().decode()
    assert text == f"DB_PATH=C:\\JUNBO data\\bot.db\r\nJUNBO_DATA_DIR=C:\\JUNBO data\r\nJUNBO_BACKUP_DIR={dest}\r\n"


def test_second_run_changes_nothing(mig, layout):
    src, dest, offsite, env, args = layout
    assert mig.main(args) == 0
    before = (_names(src), _names(dest), _names(offsite), env.read_bytes())

    assert mig.main(args) == 0

    assert (_names(src), _names(dest), _names(offsite), env.read_bytes()) == before


def test_not_enough_space_changes_nothing(mig, layout, monkeypatch):
    src, dest, offsite, env, args = layout
    env_before = env.read_bytes()
    monkeypatch.setattr(mig, "_free_bytes", lambda path: 0)

    assert mig.main(args) == 1

    assert _names(src) == set(SRC_FILES)
    assert _names(offsite) == set(OFFSITE_FILES)
    assert env.read_bytes() == env_before
    assert _names(dest) == set()


def test_answer_no_changes_nothing(mig, layout, monkeypatch):
    src, dest, offsite, env, args = layout
    env_before = env.read_bytes()
    answers = iter(["", "h"])  # yapistirmadan gelen bos satir atlanir
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))

    assert mig.main([a for a in args if a != "--yes"]) == 0

    assert _names(src) == set(SRC_FILES)
    assert _names(offsite) == set(OFFSITE_FILES)
    assert env.read_bytes() == env_before


def test_recent_file_is_left_for_next_run(mig, layout):
    src, dest, offsite, env, args = layout
    busy = src / "orderbook_20261201_031500.db"
    os.utime(busy, None)  # simdi yaziliyor

    assert mig.main(args) == 0

    assert busy.exists()
    assert not (dest / busy.name).exists()
    os.utime(busy, (HOUR_AGO, HOUR_AGO))
    assert mig.main(args) == 0
    assert not busy.exists()
    assert (dest / busy.name).stat().st_size == SRC_FILES[busy.name]


def test_interrupted_copy_is_completed(mig, layout):
    src, dest, offsite, env, args = layout
    dest.mkdir(parents=True)
    (dest / "orderbook_20261201_031500.db.partial").write_bytes(b"x" * 5)  # yarida kalmis kopya
    (dest / "backtest_20261201_031500.db").write_bytes(b"x" * 3)  # boyutu tutmayan eski kopya
    (dest / "actuals_20261201_031500.db").write_bytes(b"a" * 3)  # tam kopya: yalniz kaynak silinir

    assert mig.main(args) == 0

    assert _names(dest) == MOVED
    for name in MOVED:
        assert (dest / name).stat().st_size == SRC_FILES[name]
    assert _names(src) == STAYS


def test_blocked_destination_changes_nothing(mig, layout, tmp_path):
    src, dest, offsite, env, args = layout
    blocker = tmp_path / "D_yok"
    blocker.write_text("dosya", encoding="utf-8")
    args[args.index("--dest") + 1] = str(blocker / "gunluk")
    env_before = env.read_bytes()

    assert mig.main(args) == 1

    assert _names(src) == set(SRC_FILES)
    assert env.read_bytes() == env_before


def test_waits_for_the_watchdog_move_and_gives_up_without_changes(mig, layout, monkeypatch):
    """Bekci gorevi (sync_backups) ayni klasoru tasiyorken betik beklemeli, hicbir sey degistirmemeli."""
    src, dest, offsite, env, args = layout
    env_before = env.read_bytes()
    held = backup_mover.MoveLock(src)
    assert held.acquire()
    monkeypatch.setattr(mig, "LOCK_WAIT_S", 0)
    try:
        assert mig.main(args) == 1
    finally:
        held.release()

    assert _names(src) == set(SRC_FILES)
    assert _names(offsite) == set(OFFSITE_FILES)
    assert env.read_bytes() == env_before
    assert mig.main(args) == 0  # kilit birakilinca normal calisir
    assert _names(src) == STAYS, "kilit dosyasi geride kalmamali"


def test_set_env_var_keeps_bom_crlf_and_other_lines(mig, tmp_path):
    env = tmp_path / ".env"
    env.write_bytes(b"\xef\xbb\xbfDB_PATH=C:\\JUNBO data\\bot.db\r\nJUNBO_BACKUP_DIR=eski\r\nX=1")

    assert mig._set_env_var(env, "JUNBO_BACKUP_DIR", r"D:\JUNBO data\backups\gunluk") is True
    assert env.read_bytes() == (
        b"\xef\xbb\xbfDB_PATH=C:\\JUNBO data\\bot.db\r\nJUNBO_BACKUP_DIR=D:\\JUNBO data\\backups\\gunluk\r\nX=1"
    )
    assert mig._set_env_var(env, "JUNBO_BACKUP_DIR", r"D:\JUNBO data\backups\gunluk") is False

    from dotenv import dotenv_values

    assert dotenv_values(env)["JUNBO_BACKUP_DIR"] == r"D:\JUNBO data\backups\gunluk"
    assert dotenv_values(env)["X"] == "1"


def test_set_env_var_appends_after_missing_newline(mig, tmp_path):
    env = tmp_path / ".env"
    env.write_bytes(b"A=1\nB=2")

    assert mig._set_env_var(env, "JUNBO_BACKUP_DIR", "/x y") is True
    assert env.read_bytes() == b"A=1\nB=2\nJUNBO_BACKUP_DIR=/x y\n"


# -- Botu yeniden baslatma: yerel sahte API ----------------------------------


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _server(port: int, calls: list) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            calls.append(self.path)
            self.send_response(200 if self.path == "/api/status" else 404)
            self.end_headers()

        def log_message(self, *args):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def _fake_watchdog(mig, monkeypatch, src: Path, stops: bool = True) -> list[str]:
    """JunboBotWatchdog gibi: taze bakim bayragi varken servis STOPPED, yokken RUNNING ve API acik."""
    flag = src.parent / mig.MAINT_NAME
    seen: list[str] = []

    def state() -> str:
        value = "1  STOPPED" if stops and flag.exists() else "4  RUNNING"
        seen.append(value)
        return value

    monkeypatch.setattr(mig, "_bot_state", state)
    monkeypatch.setattr(mig, "_net_stop", lambda: seen.append("net stop"))
    monkeypatch.setattr(mig, "_status_ok", lambda base: not flag.exists())
    return seen


def test_bot_is_stopped_during_the_copy_and_started_after(mig, layout, monkeypatch):
    src, dest, offsite, env, args = layout
    args.remove("--no-restart")
    seen = _fake_watchdog(mig, monkeypatch, src)
    flag = src.parent / mig.MAINT_NAME
    during = []
    real_move = mig.move_groups

    def move(*a, **kw):
        during.append((flag.exists(), mig._bot_state()))
        return real_move(*a, **kw)

    monkeypatch.setattr(mig, "move_groups", move)

    assert mig.main(args) == 0

    assert during == [(True, "1  STOPPED")], "kopya bot dururken yapilmali"
    assert not flag.exists(), "bayrak kalkmali: bekci botu geri acar"
    assert "net stop" in seen
    assert _names(src) == STAYS
    assert _names(dest) == MOVED
    assert env.read_bytes().decode().endswith(f"JUNBO_BACKUP_DIR={dest}\r\n")


def test_bot_that_does_not_stop_changes_nothing(mig, layout, monkeypatch):
    src, dest, offsite, env, args = layout
    args.remove("--no-restart")
    env_before = env.read_bytes()
    _fake_watchdog(mig, monkeypatch, src, stops=False)
    monkeypatch.setattr(mig, "STOP_WAIT_S", 0)

    assert mig.main(args) == 1

    assert _names(src) == set(SRC_FILES)
    assert _names(offsite) == set(OFFSITE_FILES)
    assert env.read_bytes() == env_before
    assert not (src.parent / mig.MAINT_NAME).exists()


def test_bot_is_started_again_when_the_move_crashes(mig, layout, monkeypatch):
    src, dest, offsite, env, args = layout
    args.remove("--no-restart")
    _fake_watchdog(mig, monkeypatch, src)

    def boom(*a, **kw):
        raise RuntimeError("beklenmeyen hata")

    monkeypatch.setattr(mig, "move_groups", boom)

    with pytest.raises(RuntimeError):
        mig.main(args)

    assert not (src.parent / mig.MAINT_NAME).exists(), "bot her durumda geri acilmali"
    assert _names(src) & MOVED == MOVED, "tasinmamis orijinaller yerinde"


def test_start_bot_waits_for_the_api(mig, tmp_path, monkeypatch):
    monkeypatch.setattr(mig, "_status_ok", lambda base: True)
    flag = mig.MoveLock(tmp_path, mig.MAINT_NAME)
    assert flag.acquire()
    env = tmp_path / ".env"
    env.write_text("PORT=8093\n", encoding="utf-8")

    assert mig._start_bot(flag, env) == "bot yeniden basladi, API yanit veriyor"
    assert not flag.path.exists()


def test_start_bot_reports_when_the_api_stays_down(mig, tmp_path, monkeypatch):
    monkeypatch.setattr(mig, "_status_ok", lambda base: False)
    monkeypatch.setattr(mig, "UP_WAIT_S", 0)
    flag = mig.MoveLock(tmp_path, mig.MAINT_NAME)
    assert flag.acquire()
    env = tmp_path / ".env"
    env.write_text("PORT=8093\n", encoding="utf-8")

    assert "geri gelmedi" in mig._start_bot(flag, env)
    assert not flag.path.exists()


def test_status_ok_talks_to_the_local_api(tmp_path):
    """_status_ok (gercek fonksiyon): yerel sahte sunucu acikken True, kapaliyken False."""
    spec = importlib.util.spec_from_file_location(_MOD_NAME + "_real", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    port, calls = _free_port(), []
    srv = _server(port, calls)
    try:
        assert mod._status_ok(f"http://127.0.0.1:{port}") is True
    finally:
        srv.shutdown()
        srv.server_close()
    assert mod._status_ok(f"http://127.0.0.1:{_free_port()}") is False
