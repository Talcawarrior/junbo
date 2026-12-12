"""scripts/fix_settled_market_status.py: settled_* durumunu betlerin sonucundan geri kurma (2026-12-12).

Tarama hatasi (GELISTIRICI_NOTLARI S29) yuzunden won/lost beti olan marketler `expired`
gorunuyordu. Script settler ile ayni kurali uygular (YES kazandi -> settled_win, NO
kazandi -> settled_loss) ve yalniz `expired` marketlere dokunur; celiskili bet, betle
celisen resmi sonuc ve baska durumdaki marketler atlanir.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from scripts import fix_settled_market_status as fix

_YES_RESOLVED = json.dumps({"closed": True, "resolutionStatus": "resolved", "outcomePrices": '["1", "0"]'})
_NO_RESOLVED = json.dumps({"closed": True, "resolutionStatus": "resolved", "outcomePrices": '["0", "1"]'})

# (market id, durum, raw_data, [(side, bet durumu), ...])
_MARKETS = [
    ("yes-won", "expired", None, [("YES", "won")]),
    ("yes-lost", "expired", None, [("YES", "lost")]),
    ("no-won", "expired", None, [("NO", "won")]),
    ("no-lost", "expired", None, [("NO", "lost")]),
    ("raw-agrees", "expired", _YES_RESOLVED, [("YES", "won"), ("YES", "won"), ("YES", "closed")]),
    ("conflict", "expired", None, [("YES", "won"), ("YES", "lost")]),
    ("raw-disagrees", "expired", _NO_RESOLVED, [("YES", "won")]),
    ("still-open", "open", None, [("YES", "won")]),
    ("already-settled", "settled_loss", None, [("YES", "lost")]),
    ("rotation-only", "expired", None, [("YES", "closed")]),
    ("no-bets", "expired", None, []),
]

_EXPECTED_PLAN = [
    ("no-lost", "expired", "settled_win"),
    ("no-won", "expired", "settled_loss"),
    ("raw-agrees", "expired", "settled_win"),
    ("yes-lost", "expired", "settled_loss"),
    ("yes-won", "expired", "settled_win"),
]


@pytest.fixture
def mini_db(tmp_path) -> Path:
    path = tmp_path / "bot.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE weather_markets (id TEXT PRIMARY KEY, status TEXT, raw_data TEXT);"
        "CREATE TABLE bets (id INTEGER PRIMARY KEY, market_id TEXT, side TEXT, status TEXT);"
    )
    for mid, status, raw, bets in _MARKETS:
        conn.execute("INSERT INTO weather_markets VALUES (?, ?, ?)", (mid, status, raw))
        conn.executemany(
            "INSERT INTO bets (market_id, side, status) VALUES (?, ?, ?)",
            [(mid, side, st) for side, st in bets],
        )
    conn.commit()
    conn.close()
    return path


def _statuses(path: Path) -> dict[str, str]:
    conn = sqlite3.connect(path)
    try:
        return dict(conn.execute("SELECT id, status FROM weather_markets").fetchall())
    finally:
        conn.close()


def test_plan_follows_settler_rule_and_skips_unsafe(mini_db):
    conn = sqlite3.connect(mini_db)
    try:
        plan, skipped = fix.plan_repairs(conn)
    finally:
        conn.close()
    assert plan == _EXPECTED_PLAN
    assert skipped == {
        "celiskili_bet": ["conflict"],
        "raw_data_ters": ["raw-disagrees"],
        "beklenmeyen_durum": ["still-open"],
    }


def test_apply_writes_backup_then_statuses(mini_db, tmp_path):
    backup = tmp_path / "backup.json"
    conn = sqlite3.connect(mini_db)
    try:
        plan, _ = fix.plan_repairs(conn)
        changed = fix.apply_repairs(conn, plan, backup)
    finally:
        conn.close()
    assert changed == 5
    st = _statuses(mini_db)
    assert [st[m] for m in ("yes-won", "no-lost", "raw-agrees")] == ["settled_win"] * 3
    assert [st[m] for m in ("yes-lost", "no-won")] == ["settled_loss"] * 2
    # atlananlar ve aday olmayanlar degismez
    assert [st[m] for m in ("conflict", "raw-disagrees", "rotation-only", "no-bets")] == ["expired"] * 4
    assert st["still-open"] == "open"
    assert st["already-settled"] == "settled_loss"
    saved = json.loads(backup.read_text(encoding="utf-8"))
    assert [(b["id"], b["old"], b["new"]) for b in saved] == _EXPECTED_PLAN


def test_apply_skips_row_changed_after_plan(mini_db, tmp_path):
    """Plan ile yazim arasinda durumu degisen satir ezilmez (UPDATE eski durumu da sartlar)."""
    conn = sqlite3.connect(mini_db)
    try:
        plan, _ = fix.plan_repairs(conn)
        conn.execute("UPDATE weather_markets SET status = 'open' WHERE id = 'yes-won'")
        conn.commit()
        changed = fix.apply_repairs(conn, plan, tmp_path / "backup.json")
    finally:
        conn.close()
    assert changed == len(plan) - 1
    assert _statuses(mini_db)["yes-won"] == "open"


def test_main_dry_run_does_not_write(mini_db, capsys):
    before = _statuses(mini_db)
    assert fix.main(["--db", str(mini_db)]) == 0
    assert _statuses(mini_db) == before
    assert "DRY-RUN: 5 market (settled_win=3, settled_loss=2)" in capsys.readouterr().out


def test_main_apply_writes_backup_and_second_run_finds_nothing(mini_db, tmp_path, monkeypatch, capsys):
    out_dir = tmp_path / "data"
    out_dir.mkdir()
    monkeypatch.setattr(fix, "get_data_dir", lambda: str(out_dir))
    assert fix.main(["--db", str(mini_db), "--apply"]) == 0
    assert "YAZILDI: 5 market guncellendi" in capsys.readouterr().out
    assert _statuses(mini_db)["yes-won"] == "settled_win"
    assert len(list(out_dir.glob("fix_settled_market_status_*.json"))) == 1
    assert fix.main(["--db", str(mini_db)]) == 0
    assert "DRY-RUN: 0 market" in capsys.readouterr().out
