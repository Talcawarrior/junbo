"""Sonuclanmis betlerin marketlerine dogru terminal durumu geri yazar (2026-12-12).

Bug (2026-12-09'a kadar, GELISTIRICI_NOTLARI S29): tarama (`fetch_and_save`) durumu
kosulsuz yaziyordu; settler'in `settled_win` / `settled_loss` isaretledigi marketler
sonraki taramada `open`, ardindan settler tarafindan `expired` oluyordu. Bet sonucu ve
PnL dogru kaldi, yalniz market durumu kayboldu. Bu script durumu betlerin sonucundan
geri kurar; settler ile ayni kural: YES kazandiysa `settled_win`, NO kazandiysa
`settled_loss`.

Guvenlik:
  - Yalniz `expired` marketlere dokunur (gozlenen bozulma); baska durumdakiler raporlanir.
  - Ayni markette celiskili bet sonucu varsa (biri YES, biri NO diyor) atlanir.
  - raw_data'daki resmi Polymarket sonucu betle celisirse atlanir.
  - Dry-run DB'yi salt okunur acar. --apply once eski durumlari JSON'a yazar (veri
    klasorunde); UPDATE yalniz durum hala `expired` ise yazar.
  - Geri alma: JSON'daki id'leri yeniden `expired` yap.

Kullanim:
    python scripts/fix_settled_market_status.py          # dry-run
    python scripts/fix_settled_market_status.py --apply  # DB'ye yaz
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from utils.db_paths import get_data_dir, get_db_path  # noqa: E402
from utils.market_outcome import parse_resolved_outcome  # noqa: E402

REPAIRABLE_STATUS = "expired"

_CANDIDATES_SQL = """
SELECT wm.id, wm.status, wm.raw_data,
       SUM(CASE WHEN (UPPER(b.side) = 'YES' AND b.status = 'won')
                  OR (UPPER(b.side) = 'NO' AND b.status = 'lost') THEN 1 ELSE 0 END),
       SUM(CASE WHEN (UPPER(b.side) = 'YES' AND b.status = 'lost')
                  OR (UPPER(b.side) = 'NO' AND b.status = 'won') THEN 1 ELSE 0 END)
FROM weather_markets wm
JOIN bets b ON b.market_id = wm.id
WHERE b.status IN ('won', 'lost')
  AND wm.status NOT IN ('settled_win', 'settled_loss')
GROUP BY wm.id
ORDER BY wm.id
"""


def plan_repairs(conn: sqlite3.Connection) -> tuple[list[tuple[str, str, str]], dict[str, list[str]]]:
    """(id, eski durum, yeni durum) listesi ve nedene gore atlanan market id'leri."""
    plan: list[tuple[str, str, str]] = []
    skipped: dict[str, list[str]] = {"celiskili_bet": [], "raw_data_ters": [], "beklenmeyen_durum": []}
    for mid, status, raw, yes_won_n, no_won_n in conn.execute(_CANDIDATES_SQL).fetchall():
        mid = str(mid)
        if yes_won_n and no_won_n:
            skipped["celiskili_bet"].append(mid)
            continue
        yes_won = bool(yes_won_n)
        official = parse_resolved_outcome(raw) if raw else None
        if official is not None and official != yes_won:
            skipped["raw_data_ters"].append(mid)
            continue
        if status != REPAIRABLE_STATUS:
            skipped["beklenmeyen_durum"].append(mid)
            continue
        plan.append((mid, status, "settled_win" if yes_won else "settled_loss"))
    return plan, skipped


def apply_repairs(conn: sqlite3.Connection, plan: list[tuple[str, str, str]], backup_path: Path) -> int:
    """Eski durumlari backup_path'e yazar, sonra tek transaction'da gunceller; yazilan satir sayisi."""
    backup_path.write_text(
        json.dumps([{"id": mid, "old": old, "new": new} for mid, old, new in plan], indent=1),
        encoding="utf-8",
    )
    with conn:
        cur = conn.executemany(
            "UPDATE weather_markets SET status = ? WHERE id = ? AND status = ?",
            [(new, mid, old) for mid, old, new in plan],
        )
    return cur.rowcount


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sonuclanmis betlerin marketlerine settled_* durumunu geri yaz")
    parser.add_argument("--apply", action="store_true", help="DB'ye yaz (varsayilan dry-run)")
    parser.add_argument("--db", default=get_db_path(), help="bot.db yolu (varsayilan .env DB_PATH)")
    args = parser.parse_args(argv)

    db_path = Path(args.db).resolve()
    if args.apply:
        conn = sqlite3.connect(str(db_path), timeout=30)
    else:
        conn = sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)
    try:
        plan, skipped = plan_repairs(conn)
        counts = Counter(new for _, _, new in plan)
        label = "YAZILACAK" if args.apply else "DRY-RUN"
        print(
            f"{label}: {len(plan)} market (settled_win={counts['settled_win']}, settled_loss={counts['settled_loss']})"
        )
        for reason, ids in skipped.items():
            if ids:
                print(f"  atlandi ({reason}): {len(ids)} -> {ids[:10]}")
        if not args.apply or not plan:
            return 0
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        backup = Path(get_data_dir()) / f"fix_settled_market_status_{stamp}.json"
        changed = apply_repairs(conn, plan, backup)
        print(f"YAZILDI: {changed} market guncellendi. Eski durumlar: {backup}")
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
