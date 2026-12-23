"""scripts/bot_watchdog.py bakim bayragi (2026-12-23).

Kullanici: "botu durdur kopyayi yap, orijinal ve kopyayi karsilastir OK se
orijinali sil". scripts/migrate_backups_to_d.py yedekleri tasirken
<veri>/.bot_maintenance bayragini tutar: bayrak tazeyken bekci servisi durdurur
ve yeniden BASLATMAZ; bayrak bayatlarsa (sahibi coktu) bot normal sekilde geri
gelir. Testler gercek servise dokunmaz: `_run` ve `service_state` sahtedir,
bayrak gecici klasordedir.
"""

from __future__ import annotations

import importlib.util
import os
import sys
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "bot_watchdog.py"


@pytest.fixture
def bw(tmp_path, monkeypatch):
    name = "bot_watchdog_maintenance_test"
    spec = importlib.util.spec_from_file_location(name, SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "LOG", str(tmp_path / "watchdog.log"))
    monkeypatch.setattr(mod, "BOT_LOG", str(tmp_path / "bot.log"))
    monkeypatch.setattr(mod, "MAINT_FLAG", str(tmp_path / ".bot_maintenance"))
    calls: list[list[str]] = []
    monkeypatch.setattr(mod, "_run", lambda cmd: calls.append(cmd) or 0)
    yield mod, tmp_path / ".bot_maintenance", calls
    sys.modules.pop(name, None)


def _state(mod, monkeypatch, value: str) -> None:
    monkeypatch.setattr(mod, "service_state", lambda: value)


def _flag(path: Path, age_s: float = 0) -> None:
    path.write_text("pid=1234 t=0\n", encoding="utf-8")
    t = time.time() - age_s
    os.utime(path, (t, t))


def test_fresh_flag_stops_a_running_bot(bw, monkeypatch):
    mod, flag, calls = bw
    _flag(flag)
    _state(mod, monkeypatch, ": 4  RUNNING")

    mod.ensure_running()

    assert calls == [["net", "stop", "JunboBot"]]
    assert "MAINTENANCE (pid=1234" in Path(mod.LOG).read_text(encoding="utf-8")


def test_fresh_flag_keeps_a_stopped_bot_stopped(bw, monkeypatch):
    mod, flag, calls = bw
    _flag(flag, age_s=60)
    _state(mod, monkeypatch, ": 1  STOPPED")

    mod.ensure_running()

    assert calls == [], "bakim suruyor: servis baslatilmamali"


def test_stale_flag_is_ignored_and_the_bot_comes_back(bw, monkeypatch):
    mod, flag, calls = bw
    _flag(flag, age_s=mod.MAINT_STALE + 60)  # sahibi coktu
    _state(mod, monkeypatch, ": 1  STOPPED")

    mod.ensure_running()

    assert ["net", "start", "JunboBot"] in calls


def test_without_flag_a_stopped_bot_is_started(bw, monkeypatch):
    mod, flag, calls = bw
    _state(mod, monkeypatch, ": 1  STOPPED")

    mod.ensure_running()

    assert calls == [["sc", "config", "JunboBot", "start=", "auto"], ["net", "start", "JunboBot"]]


def test_flag_staleness_matches_the_lock_heartbeat():
    """Bayrak sahibi (utils/backup_mover.MoveLock) dakikada bir tazeler; bekci ayni esigi kullanir."""
    from utils import backup_mover

    text = SCRIPT.read_text(encoding="utf-8")
    assert "MAINT_STALE = 15 * 60" in text
    assert backup_mover.LOCK_STALE_S == 15 * 60
    assert backup_mover.HEARTBEAT_S < backup_mover.LOCK_STALE_S
