"""Yedek klasoru (JUNBO_BACKUP_DIR) ve harici disk davranisi (2026-12-22).

Olay: C:\\JUNBO data\\backups 152 GB'a cikti (30 x 2.4 GB scheduled, 7 x 7.3 GB
orderbook, ...) ve C: doldu. Yedekler harici D: diskine tasindi (.env
JUNBO_BACKUP_DIR). Disk takili degilken bot cokmemeli, kopya C:'ye yazilmamali.
Ayrica `pre_reset` budamasi `pre_reset_test` / `pre_reset_cli` dosyalarini
saymamali (glob onek cakismasi gercek reset oncesi yedegi siliyordu).
"""

from __future__ import annotations

import importlib.util
import os
import sqlite3
import sys
from pathlib import Path

import pytest

import db_backup
from utils import db_paths

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "backup_databases.py"
_MOD_NAME = "backup_databases_location_test"


def _seed_db(path: Path) -> None:
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE t (x INTEGER)")
    con.execute("INSERT INTO t VALUES (1)")
    con.commit()
    con.close()


def _blocked_dir(tmp_path: Path) -> Path:
    """Olusturulamayan bir klasor yolu: takili olmayan D: diskinin yerine."""
    blocker = tmp_path / "D_yok"
    blocker.write_text("dosya, klasor degil", encoding="utf-8")
    return blocker / "backups"


@pytest.fixture
def live_like(tmp_path, monkeypatch):
    """Uretimdeki gibi: `db_backup` modul override'i yok, DB yolu ortamdan gelir.

    conftest `db_backup.DB_PATH`'i oturum boyunca gecici test DB'sine baglar;
    burada kaldirilir ve DB `JUNBO_BOT_DB` ile gecici bir dosyaya gosterilir.
    """
    db = tmp_path / "data" / "bot.db"
    db.parent.mkdir()
    _seed_db(db)
    monkeypatch.setattr(db_backup, "DB_PATH", None)
    monkeypatch.setattr(db_backup, "DB_DIR", None)
    monkeypatch.setattr(db_backup, "BACKUP_DIR", None)
    monkeypatch.setenv("JUNBO_BOT_DB", str(db))
    return db


@pytest.fixture
def load_bdb():
    def _load():
        spec = importlib.util.spec_from_file_location(_MOD_NAME, SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[_MOD_NAME] = mod
        spec.loader.exec_module(mod)
        return mod

    yield _load
    sys.modules.pop(_MOD_NAME, None)


def test_get_backup_dir_default_is_data_dir_backups(tmp_path, monkeypatch):
    monkeypatch.delenv("JUNBO_BACKUP_DIR", raising=False)
    monkeypatch.setenv("JUNBO_DATA_DIR", str(tmp_path))
    assert db_paths.get_backup_dir() == str(tmp_path / "backups")


def test_get_backup_dir_honors_env(tmp_path, monkeypatch):
    monkeypatch.setenv("JUNBO_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("JUNBO_BACKUP_DIR", str(tmp_path / "harici"))
    assert db_paths.get_backup_dir() == str(tmp_path / "harici")


def test_suite_never_backs_up_the_live_db():
    """conftest: testlerde `db_backup` gecici test DB'sini yedekler, offsite kapali."""
    assert db_backup.DB_PATH and os.path.basename(db_backup.DB_PATH) != "bot.db"
    assert "JUNBO_BACKUP_DIR" not in os.environ
    assert "JUNBO_OFFSITE_DIR" not in os.environ
    assert db_backup._backup_dir() == os.path.join(os.path.dirname(db_backup.DB_PATH), "backups")


def test_max_backups_is_one_week():
    assert db_backup.MAX_BACKUPS == 7
    assert db_backup.MAX_BACKUPS_BY_LABEL["startup"] == 3


def test_create_backup_writes_to_junbo_backup_dir(tmp_path, monkeypatch, live_like):
    """Modul override'i yokken yedek JUNBO_BACKUP_DIR'a gider, DB klasorune degil."""
    monkeypatch.setenv("JUNBO_BACKUP_DIR", str(tmp_path / "harici"))

    path = db_backup.create_backup("scheduled")

    assert path is not None
    assert os.path.dirname(path) == str(tmp_path / "harici")
    assert db_backup._verify_sqlite(path) is True
    assert not (tmp_path / "data" / "backups").exists()


def test_create_backup_skips_when_backup_dir_unavailable(tmp_path, monkeypatch, capsys, live_like):
    """D: takili degil -> istisna yok, None doner, hicbir yere kopya yazilmaz."""
    monkeypatch.setenv("JUNBO_BACKUP_DIR", str(_blocked_dir(tmp_path)))

    assert db_backup.create_backup("scheduled") is None

    assert "backup dir unavailable" in capsys.readouterr().out
    assert sorted(p.name for p in tmp_path.iterdir()) == ["D_yok", "data"]
    assert sorted(p.name for p in (tmp_path / "data").iterdir()) == ["bot.db"]


def test_prune_keeps_labels_apart(tmp_path, monkeypatch):
    """`pre_reset` budamasi `pre_reset_test` / `pre_reset_cli` dosyalarini saymaz."""
    bdir = tmp_path / "backups"
    bdir.mkdir()
    real = [f"bot_pre_reset_202612{d:02d}_000000_000000.db" for d in (1, 2)]
    cli = ["bot_pre_reset_cli_20261201_000000_000000.db"]
    # Sinirdan fazla test kopyasi: eski glob hepsini `pre_reset` sayardi.
    test_copies = [f"bot_pre_reset_test_20261201_{i:06d}_000000.db" for i in range(db_backup.MAX_BACKUPS + 2)]
    for name in real + cli + test_copies:
        (bdir / name).write_bytes(b"x")
    monkeypatch.setattr(db_backup, "BACKUP_DIR", str(bdir))

    db_backup._prune_backups("pre_reset")
    assert all((bdir / n).exists() for n in real + cli + test_copies)

    db_backup._prune_backups("pre_reset_test")
    left = sorted(p.name for p in bdir.glob("bot_pre_reset_test_*"))
    assert left == test_copies[-db_backup.MAX_BACKUPS :]
    assert all((bdir / n).exists() for n in real + cli)


def test_backup_databases_uses_junbo_backup_dir(tmp_path, monkeypatch, load_bdb):
    monkeypatch.setenv("JUNBO_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("JUNBO_BACKUP_DIR", str(tmp_path / "harici"))
    monkeypatch.delenv("JUNBO_BOT_DB", raising=False)

    mod = load_bdb()

    assert mod.BACKUP_DIR == tmp_path / "harici"
    assert mod.BACKUP_DIR.is_dir()


def test_backup_databases_exits_without_marker_when_dir_unavailable(tmp_path, monkeypatch, load_bdb):
    """Disk takili degil: import cokmez, kopya alinmaz, marker yazilmaz (watchdog tekrar dener)."""
    monkeypatch.setenv("JUNBO_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("JUNBO_BACKUP_DIR", str(_blocked_dir(tmp_path)))
    monkeypatch.delenv("JUNBO_BOT_DB", raising=False)

    mod = load_bdb()
    with pytest.raises(SystemExit) as exc:
        mod.main([])

    assert exc.value.code == 1
    assert not mod.RUN_MARKER.exists()
