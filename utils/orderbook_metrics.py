"""CLOB emir defteri ozeti: tek kaynak (2026-12-15).

`scripts/collect_orderbook.py` (10 dk tam defter) ve botun REST yedegi (`bot_loop._clob_rest_poll_once`,
5 dk) ayni ozeti `orderbook_snapshots`'a yazar. Onceden yedek yalniz en iyi satisi (ask) yaziyordu;
2026-11-18'den beri canli tabloya giren arsiv satirlarinin hepsinde alis (bid) bostu.
"""

from __future__ import annotations

from typing import Any


def parse_orderbook(raw: dict[str, Any]) -> dict[str, Any]:
    """CLOB `/book` yanitindan en iyi alis/satis, derinlik (USD), fiyat araligi ve seviye sayilari."""
    bids = raw.get("bids", []) or []
    asks = raw.get("asks", []) or []

    bid_depth = 0.0
    best_bid = None
    for level in bids:
        try:
            price = float(level.get("price", 0))
            size = float(level.get("size", 0))
            if 0 < price < 1 and size > 0:
                bid_depth += price * size
                if best_bid is None or price > best_bid:
                    best_bid = price
        except (ValueError, TypeError, AttributeError):
            continue

    ask_depth = 0.0
    best_ask = None
    for level in asks:
        try:
            price = float(level.get("price", 0))
            size = float(level.get("size", 0))
            if 0 < price < 1 and size > 0:
                ask_depth += price * size
                if best_ask is None or price < best_ask:
                    best_ask = price
        except (ValueError, TypeError, AttributeError):
            continue

    spread = None
    if best_bid is not None and best_ask is not None:
        spread = best_ask - best_bid

    return {
        "bid_depth_usd": round(bid_depth, 2),
        "ask_depth_usd": round(ask_depth, 2),
        "best_bid": best_bid,
        "best_ask": best_ask,
        "spread": round(spread, 4) if spread is not None else None,
        "num_bid_levels": len(bids),
        "num_ask_levels": len(asks),
    }
