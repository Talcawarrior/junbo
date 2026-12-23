"""Single-source DB path regression tests.

The live bot DB lives outside the repo (DB_PATH in .env). Hardcoded
``data/bot.db`` reads silently return an empty/stale DB, so every runtime
and audit module must go through ``utils.db_paths``.
"""

from pathlib import Path

from utils.activity_log import _db_path as activity_log_db_path
from utils.db_paths import get_data_dir, get_db_path

REPO_ROOT = Path(__file__).resolve().parent.parent

HARDCODED_SNIPPETS = [
    'sqlite3.connect("data/bot.db")',
    'sqlite3.connect("file:data/bot.db',
    'sqlite3.connect("data/actuals.db")',
    'sqlite3.connect("data/orderbook.db")',
    'os.path.join(_repo_root, "data", "orderbook.db")',
    'sqlite3.connect("data/backtest_prices.db")',
    'sqlite3.connect(r"data\\bot.db"',
    'os.path.join(_REPO_ROOT, "data", "bot.db")',
    'os.path.join(ROOT, "data", "bot.db")',
    'str(ROOT / "data" / "bot.db")',
    "str(ROOT / 'data' / 'bot.db')",
    'BOT_DB = r"C:\\Users',
    'DB_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "bot.db")',
    '"data/actuals.db"',
]


def test_activity_log_uses_configured_db_path(monkeypatch):
    monkeypatch.setattr("utils.activity_log._DB_PATH", "")  # conftest yonlendirmesi olmadan (uretim)
    assert Path(activity_log_db_path()) == Path(get_db_path())


def test_suite_aktivite_akisini_canli_dbye_yazmaz():
    """2026-12-23: JUNBO_DATA_DIR yuzunden suite canli activity_events/peak_watch'a yaziyordu."""
    import tempfile

    import utils.activity_log as activity_log

    yol = Path(activity_log._db_path()).resolve()
    assert yol.parent == Path(tempfile.gettempdir()).resolve(), yol
    activity_log.log_event("bet_blocked", "Testville", "conftest yonlendirme testi")
    assert any(e.get("detail") == "conftest yonlendirme testi" for e in activity_log.recent_events(5))


def test_data_dir_is_db_parent():
    assert Path(get_data_dir()) == Path(get_db_path()).parent


def test_backup_uses_configured_db_path():
    import db_backup

    assert Path(db_backup._db_path()) == Path(get_db_path())
    assert Path(db_backup._db_dir()) == Path(get_data_dir())


def test_paths_follow_runtime_config_swap(monkeypatch):
    """The test harness swaps config.DB_PATH mid-suite; cached paths must not win."""
    monkeypatch.delenv("JUNBO_BOT_DB", raising=False)
    monkeypatch.delenv("JUNBO_DATA_DIR", raising=False)
    monkeypatch.setattr("utils.activity_log._DB_PATH", "")  # conftest yonlendirmesi olmadan (uretim)
    from config.settings import bot_config

    old_path = bot_config.db_path
    swapped = str(Path(get_db_path()).with_name("swap-test.db"))
    try:
        bot_config.db_path = swapped
        import db_backup

        assert Path(activity_log_db_path()) == Path(swapped)
        assert Path(db_backup._db_path()) == Path(swapped)
        assert Path(db_backup._db_dir()) == Path(swapped).parent
    finally:
        bot_config.db_path = old_path


def test_no_hardcoded_runtime_db_paths():
    files = list((REPO_ROOT / "scripts").glob("*.py"))
    files += list((REPO_ROOT / "jobs").glob("*.py"))
    files += [REPO_ROOT / "executor" / "settler.py", REPO_ROOT / "db_backup.py", REPO_ROOT / "bot_loop.py"]

    offenders = []
    for path in files:
        text = path.read_text(encoding="utf-8")
        for snippet in HARDCODED_SNIPPETS:
            if snippet in text:
                offenders.append(f"{path.relative_to(REPO_ROOT)}: {snippet}")

    assert not offenders, "Hardcoded DB paths found:\n" + "\n".join(offenders)


def test_archive_clob_price_writes_to_configured_data_dir(tmp_path, monkeypatch):
    """CLOB arsivi repo data/orderbook.db'ye degil, JUNBO_DATA_DIR'e yazmali."""
    import sqlite3
    from types import SimpleNamespace

    monkeypatch.setenv("JUNBO_DATA_DIR", str(tmp_path))
    con = sqlite3.connect(tmp_path / "orderbook.db")
    con.execute(
        """CREATE TABLE orderbook_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            market_id TEXT, token_id TEXT, city TEXT, metric TEXT, target_date TEXT,
            threshold REAL, bid_depth_usd REAL, ask_depth_usd REAL, best_bid REAL,
            best_ask REAL, spread REAL, num_bid_levels INTEGER, num_ask_levels INTEGER,
            snapshot_time TEXT, created_at TEXT
        )"""
    )
    con.commit()
    con.close()

    import bot_loop

    wm = SimpleNamespace(id="m-test", city="Testville", metric="temperature_max", target_date=None, threshold=10.0)
    bot_loop._archive_clob_price(wm, 0.42)

    con = sqlite3.connect(tmp_path / "orderbook.db")
    row = con.execute("SELECT market_id, best_ask FROM orderbook_snapshots").fetchone()
    con.close()
    assert row == ("m-test", 0.42)
