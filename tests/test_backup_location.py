"""Yedek klasoru (JUNBO_BACKUP_DIR) ve harici disk davranisi (2026-12-22).

Olay: C:\\JUNBO data\\backups 152 GB'a cikti (30 x 2.4 GB scheduled, 7 x 7.3 GB
orderbook, ...) ve C: doldu. Yedekler harici D: diskine tasindi (.env
JUNBO_BACKUP_DIR). Kullanici: "d her zaman takili degil, yokken c ye alinacak,
varken, oraya tasinacak". Disk takili degilken bot cokmemeli; yedek C:
klasorune (<veri>/backups) yazilmali ve orada etiket/prefix basina yalniz
FALLBACK_KEEP kopya kalmali. Harici klasor yoksa OLUSTURULMAMALI (ayni harfi
alan baska bir diske yazilmasin). Ayrica `pre_reset` budamasi `pre_reset_test` /
`pre_reset_cli` dosyalarini saymamali (glob onek cakismasi gercek reset oncesi
yedegi siliyordu).

Her test JUNBO_DATA_DIR'i gecici klasore verir: uretim makinesinde .env onu
C:\\JUNBO data'ya ayarlar ve C: yedek klasoru CANLI yedeklerdir.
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


def _blocked_dir(tmp_path: Path, name: str = "D_yok") -> Path:
    """Olusturulamayan bir klasor yolu (bir dosyanin altinda)."""
    blocker = tmp_path / name
    blocker.write_text("dosya, klasor degil", encoding="utf-8")
    return blocker / "backups"


def _fake_backups(directory: Path, label: str, n: int) -> list[str]:
    directory.mkdir(parents=True, exist_ok=True)
    names = [f"bot_{label}_202612{d:02d}_000000_000000.db" for d in range(1, n + 1)]
    for name in names:
        (directory / name).write_bytes(b"x")
    return names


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
    monkeypatch.setenv("JUNBO_DATA_DIR", str(db.parent))  # C: yedek klasoru = tmp/data/backups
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
    assert db_paths.FALLBACK_KEEP == 2


def test_resolve_backup_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("JUNBO_DATA_DIR", str(tmp_path / "data"))
    ext = tmp_path / "D" / "backups"
    monkeypatch.setenv("JUNBO_BACKUP_DIR", str(ext))

    # D: yok: C: yedek klasoru, harici klasor olusturulmaz
    assert db_paths.resolve_backup_dir() == (str(tmp_path / "data" / "backups"), True)
    assert not (tmp_path / "D").exists()

    ext.mkdir(parents=True)  # D: takili
    assert db_paths.resolve_backup_dir() == (str(ext), False)

    monkeypatch.delenv("JUNBO_BACKUP_DIR")  # ayar yok: eskisi gibi <veri>/backups, sinir normal
    assert db_paths.resolve_backup_dir() == (str(tmp_path / "data" / "backups"), False)


def test_create_backup_writes_to_junbo_backup_dir(tmp_path, monkeypatch, live_like):
    """Modul override'i yokken yedek JUNBO_BACKUP_DIR'a gider, DB klasorune degil."""
    (tmp_path / "harici").mkdir()
    monkeypatch.setenv("JUNBO_BACKUP_DIR", str(tmp_path / "harici"))

    path = db_backup.create_backup("scheduled")

    assert path is not None
    assert os.path.dirname(path) == str(tmp_path / "harici")
    assert db_backup._verify_sqlite(path) is True
    assert not (tmp_path / "data" / "backups").exists()


def test_create_backup_falls_back_to_data_disk_when_external_missing(tmp_path, monkeypatch, capsys, live_like):
    """D: takili degil -> yedek C: klasorune, orada etiket basina FALLBACK_KEEP kopya."""
    monkeypatch.setenv("JUNBO_BACKUP_DIR", str(tmp_path / "D" / "backups"))
    fallback = tmp_path / "data" / "backups"
    old = _fake_backups(fallback, "scheduled", 5)
    other = _fake_backups(fallback, "pre_reset", 3)

    path = db_backup.create_backup("scheduled")

    assert path is not None and os.path.dirname(path) == str(fallback)
    assert db_backup._verify_sqlite(path) is True
    assert "yedek C: klasorune" in capsys.readouterr().out
    assert not (tmp_path / "D").exists(), "takili olmayan diskin klasoru olusturulmamali"
    left = sorted(p.name for p in fallback.glob("bot_scheduled_*.db"))
    assert left == sorted([old[-1], os.path.basename(path)])
    assert all((fallback / n).exists() for n in other), "baska etiketlere dokunulmaz"


def test_startup_backups_are_capped_on_fallback_too(tmp_path, monkeypatch, live_like):
    monkeypatch.setenv("JUNBO_BACKUP_DIR", str(tmp_path / "D" / "backups"))
    fallback = tmp_path / "data" / "backups"
    _fake_backups(fallback, "startup", 3)

    db_backup.create_backup("startup")

    assert len(list(fallback.glob("bot_startup_*.db"))) == db_paths.FALLBACK_KEEP


def test_create_backup_skips_when_no_backup_dir_is_usable(tmp_path, monkeypatch, capsys, live_like):
    """D: yok ve C: yedek klasoru de olusturulamiyor -> istisna yok, None doner."""
    monkeypatch.setenv("JUNBO_BACKUP_DIR", str(_blocked_dir(tmp_path)))
    monkeypatch.setenv("JUNBO_DATA_DIR", str(_blocked_dir(tmp_path, "C_yok").parent))

    assert db_backup.create_backup("scheduled") is None

    assert "backup dir unavailable" in capsys.readouterr().out
    assert sorted(p.name for p in tmp_path.iterdir()) == ["C_yok", "D_yok", "data"]
    assert sorted(p.name for p in (tmp_path / "data").iterdir()) == ["bot.db"]


def test_reading_backups_creates_no_directory(tmp_path, monkeypatch, capsys, live_like):
    """list/restore D: varsa D:'den, yoksa C:'den okur; okurken klasor olusturmaz."""
    ext = tmp_path / "D" / "backups"
    monkeypatch.setenv("JUNBO_BACKUP_DIR", str(ext))
    fallback = tmp_path / "data" / "backups"

    assert db_backup._backup_dir() == str(fallback)
    assert db_backup.list_backups() == []
    assert "No backups found" in capsys.readouterr().out
    assert not fallback.exists() and not ext.parent.exists()

    ext.mkdir(parents=True)
    assert db_backup._backup_dir() == str(ext)


def test_delete_backup_tolerates_missing_and_locked_files(tmp_path, monkeypatch, capsys):
    """Tasima ya da ikinci budama ayni dosyayi silmis / aciksa budama cokmez."""
    gone = tmp_path / "bot_scheduled_20261201_000000_000000.db"
    db_backup._delete_backup(str(gone))  # hic yok

    locked = tmp_path / "bot_scheduled_20261202_000000_000000.db"
    locked.write_bytes(b"x")
    (tmp_path / (locked.name + "-wal")).write_bytes(b"w")
    real_unlink = os.unlink

    def unlink(path, *a, **kw):
        if str(path) == str(locked):
            raise PermissionError("kopyalaniyor")
        return real_unlink(path, *a, **kw)

    monkeypatch.setattr(db_backup.os, "unlink", unlink)
    db_backup._delete_backup(str(locked))

    assert "could not delete old backup" in capsys.readouterr().out
    assert locked.exists() and not (tmp_path / (locked.name + "-wal")).exists()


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


def _seed_sources(data: Path) -> None:
    data.mkdir(parents=True, exist_ok=True)
    for name in ("bot.db", "orderbook.db", "actuals.db", "backtest.db"):
        _seed_db(data / name)


def test_backup_databases_uses_junbo_backup_dir(tmp_path, monkeypatch, load_bdb):
    monkeypatch.setenv("JUNBO_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("JUNBO_BACKUP_DIR", str(tmp_path / "harici"))
    monkeypatch.delenv("JUNBO_BOT_DB", raising=False)
    _seed_sources(tmp_path / "data")

    mod = load_bdb()
    assert mod.BACKUP_DIR == tmp_path / "harici"
    assert not (tmp_path / "harici").exists(), "import harici klasoru olusturmaz"

    (tmp_path / "harici").mkdir()
    mod.main(["--force"])

    assert sorted(p.name.split("_")[0] for p in (tmp_path / "harici").glob("*.db")) == [
        "actuals",
        "backtest",
        "bot",
        "orderbook",
    ]
    assert not (tmp_path / "data" / "backups").exists()


def test_backup_databases_falls_back_to_data_disk_and_caps_copies(tmp_path, monkeypatch, load_bdb):
    """D: takili degil: kopyalar C: klasorune, prefix basina FALLBACK_KEEP; marker yazilir."""
    data = tmp_path / "data"
    monkeypatch.setenv("JUNBO_DATA_DIR", str(data))
    monkeypatch.setenv("JUNBO_BACKUP_DIR", str(tmp_path / "D" / "backups"))
    monkeypatch.delenv("JUNBO_BOT_DB", raising=False)
    _seed_sources(data)
    fallback = data / "backups"
    fallback.mkdir()
    old = [f"orderbook_202612{d:02d}_031500.db" for d in range(1, 5)]
    for name in old:
        (fallback / name).write_bytes(b"x")

    mod = load_bdb()
    mod.main([])

    assert mod.BACKUP_DIR == fallback and mod.FALLBACK is True
    orderbook = sorted(p.name for p in fallback.glob("orderbook_*.db"))
    assert len(orderbook) == db_paths.FALLBACK_KEEP and orderbook[0] == old[-1]
    for prefix in ("bot", "actuals", "backtest"):
        assert len(list(fallback.glob(f"{prefix}_2*.db"))) == 1
    assert mod.RUN_MARKER.exists(), "C:'ye alinan yedek de gunun yedegidir"
    assert not (tmp_path / "D").exists()


def test_backup_databases_exits_without_marker_when_no_dir_is_usable(tmp_path, monkeypatch, load_bdb):
    """D: yok, C: yedek klasoru de olusturulamiyor: import cokmez, marker yazilmaz."""
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setenv("JUNBO_DATA_DIR", str(data))
    monkeypatch.setenv("JUNBO_BACKUP_DIR", str(_blocked_dir(tmp_path)))
    monkeypatch.delenv("JUNBO_BOT_DB", raising=False)
    (data / "backups").write_text("dosya, klasor degil", encoding="utf-8")

    mod = load_bdb()
    with pytest.raises(SystemExit) as exc:
        mod.main([])

    assert exc.value.code == 1
    assert not mod.RUN_MARKER.exists()
