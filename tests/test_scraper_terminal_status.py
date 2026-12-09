"""Tarama sonuclanmis / expired marketi yeniden 'open' yapmaz (2026-12-09).

Canli: 2026-07-14'ten beri `scrapers/polymarket.py::fetch_and_save` guncelleme dalinda
kosulsuz ``existing.status = status`` satiri vardi; 2026-07-18'de eklenen terminal durum
korumasi bu yuzden hic calismadi. Son 30 gunde sonuclanan 232 betin 211'inin marketi
'settled_*' yerine 'expired' gorunuyordu: tarama 'open' yapiyor, settler beti olmayan
marketi yeniden 'expired' isaretliyordu. Fiyat ve raw_data yine guncellenir; yalniz durum
korunur.
"""

from __future__ import annotations

from datetime import datetime
from unittest.mock import patch

import pytest

from scrapers.polymarket import PolymarketScraper


def _raw(mid: str) -> dict:
    return {
        "id": mid,
        "question": "Will the highest temperature in Moscow be 6°C on December 9?",
        "title": "Highest temperature in Moscow on December 9?",
        "description": "This market will resolve to the temperature range",
        "outcomePrices": '["0.999", "0.001"]',
        "endDate": "2026-12-09T12:00:00Z",
        "resolutionSource": (
            "https://aviationweather.gov/api/data/metar?ids=UUWW&format=raw&date=2026-12-10T09:00:00Z&hours=30"
        ),
    }


def _scan(market_factory, mid: str, status: str) -> tuple:
    """Durumu verilen marketi DB'ye yaz, taramayi calistir, (durum, yes_price) don."""
    from database.db import get_session
    from database.models import WeatherMarket

    with get_session() as db:
        db.query(WeatherMarket).filter(WeatherMarket.id == mid).delete()
        db.commit()
    market_factory(
        id=mid,
        question=_raw(mid)["question"],
        city="Moscow",
        city_code="UUWW",
        threshold=6.0,
        market_type="RANGE",
        target_date=datetime(2026, 12, 9, 12, 0, 0),
        yes_price=0.40,
        no_price=0.60,
        status=status,
    )
    scraper = PolymarketScraper()
    with patch.object(scraper, "_fetch_raw_markets", return_value=[_raw(mid)]):
        scraper.fetch_and_save()
    with get_session() as db:
        market = db.get(WeatherMarket, mid)
        got = (market.status, market.yes_price)
        # Satir kalirsa ayni sehir/kova/gunu kullanan baska testlerin marketi kopya sanilir.
        db.delete(market)
        db.commit()
    return got


@pytest.mark.parametrize("status", ["settled_win", "settled_loss", "expired"])
def test_terminal_status_survives_scan(market_factory, status):
    got_status, got_price = _scan(market_factory, f"scan-term-{status}", status)
    assert got_status == status
    assert got_price == pytest.approx(0.999)  # fiyat yine tazelenir


@pytest.mark.parametrize("status", ["open", "no_coords"])
def test_live_market_status_still_tracked(market_factory, status):
    got_status, got_price = _scan(market_factory, f"scan-live-{status}", status)
    assert got_status == "open"
    assert got_price == pytest.approx(0.999)
