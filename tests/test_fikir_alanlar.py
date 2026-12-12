"""fikir/alanlar.py: Polymarket alan bekcisi (sahte Gamma yanitlari, ag yok)."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone

import pytest

from fikir import alanlar, kutu

ESKI = ["id", "closed", "umaResolutionStatus", "outcomePrices"]
YENI = ["id", "closed", "resolutionStatus", "outcomePrices"]
ACIK = ["id", "closed", "outcomePrices"]


@pytest.fixture
def ortam(tmp_path):
    kutu_conn = kutu.ac(tmp_path / "fikir.db")
    bot = sqlite3.connect(":memory:")
    bot.execute("CREATE TABLE weather_markets (id TEXT, target_date TEXT, status TEXT)")
    bot.executemany(
        "INSERT INTO weather_markets VALUES (?, ?, ?)",
        [
            ("k71", "2026-12-07 12:00:00", "expired"),
            ("k72", "2026-12-07 12:00:00", "settled_win"),
            ("k81", "2026-12-08 12:00:00", "expired"),
            ("k82", "2026-12-08 12:00:00", "settled_loss"),
            ("a91", "2026-12-09 12:00:00", "open"),
            ("a92", "2026-12-09 12:00:00", "open"),
            ("a01", "2026-12-10 12:00:00", "open"),
            ("a02", "2026-12-10 12:00:00", "open"),
        ],
    )
    yield kutu_conn, bot
    kutu_conn.close()
    bot.close()


def _getter(alanlar_haritasi: dict[str, list[str]]):
    def al(url: str) -> bytes:
        mid = url.rsplit("/", 1)[1]
        if mid not in alanlar_haritasi:
            raise OSError(f"{mid} yok")
        return json.dumps({a: 1 for a in alanlar_haritasi[mid]}).encode()

    return al


def test_cozum_alani_degisimini_yakalar(ortam):
    """2026-12-03 olayinin tekrari: umaResolutionStatus gider, resolutionStatus gelir."""
    kutu_conn, bot = ortam
    dun = {"k71": ESKI, "k72": ESKI, "a91": ACIK, "a92": ACIK}
    kayitlar, hatalar = alanlar.gozle(kutu_conn, bot, datetime(2026, 12, 9, 6, tzinfo=timezone.utc), _getter(dun))
    assert kayitlar == [] and hatalar == []  # ilk gun: kiyas yok

    bugun = {"k81": YENI, "k82": YENI + ["istege_bagli"], "a01": ACIK, "a02": ACIK}
    kayitlar, hatalar = alanlar.gozle(kutu_conn, bot, datetime(2026, 12, 10, 6, tzinfo=timezone.utc), _getter(bugun))
    assert hatalar == []
    assert len(kayitlar) == 1
    assert kayitlar[0].kaynak == "polymarket-alan"
    assert "eklenen: resolutionStatus; cikan: umaResolutionStatus" in kayitlar[0].metin


def test_tek_ornekle_karar_verilmez_hata_kaydedilir(ortam):
    kutu_conn, bot = ortam
    kayitlar, hatalar = alanlar.gozle(
        kutu_conn, bot, datetime(2026, 12, 9, 6, tzinfo=timezone.utc), _getter({"k71": ESKI, "a91": ACIK})
    )
    assert kayitlar == [] and len(hatalar) == 2
    assert kutu.son_alanlar(kutu_conn, "kapali", "2026-12-10") is None


def test_alan_degisimi_yalniz_tutarli_degisimi_sayar():
    assert alanlar._alan_degisimi(None, {"a"}, {"a"}) == ([], [])
    assert alanlar._alan_degisimi(({"a", "b"}, {"a", "b", "c"}), {"a", "d"}, {"a", "c", "d"}) == (["d"], ["b"])
