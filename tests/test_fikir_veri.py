"""fikir/veri.py: zaman-guvenli, salt okunur veri yardimcilari (gecici DB'ler)."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from fikir import veri
from utils.formulas import polymarket_fee_from_stake, settlement_pnl

YES = json.dumps({"closed": True, "resolutionStatus": "resolved", "outcomePrices": '["1", "0"]'})
NO = json.dumps({"closed": True, "resolutionStatus": "resolved", "outcomePrices": '["0", "1"]'})
ACIK = json.dumps({"closed": False, "resolutionStatus": "active", "outcomePrices": '["0.4", "0.6"]'})
SORU = "Will the highest temperature in London be 6°C on December 1?"

BOT_SEMA = """
CREATE TABLE weather_markets (id TEXT PRIMARY KEY, question TEXT, city TEXT, city_code TEXT, target_date TEXT,
    market_type TEXT, threshold REAL, raw_data TEXT, metric TEXT, status TEXT);
CREATE TABLE metar_observations (id INTEGER PRIMARY KEY, city_code TEXT, city TEXT, temp_c REAL, obs_time TEXT,
    day TEXT, recorded_at TEXT);
CREATE TABLE weather_forecasts (id INTEGER PRIMARY KEY, market_id TEXT, city TEXT, target_date TEXT, metric TEXT,
    source TEXT, predicted_value REAL, fetched_at TEXT);
CREATE TABLE historical_calibrations (id INTEGER PRIMARY KEY, city_code TEXT, city TEXT, date TEXT, metric TEXT,
    model TEXT, predicted_value REAL, actual_value REAL);
CREATE TABLE bets (id INTEGER PRIMARY KEY, market_id TEXT, order_id TEXT, status TEXT, realized_pnl REAL, pnl REAL);
"""


@pytest.fixture
def bot(tmp_path, monkeypatch):
    yol = tmp_path / "bot.db"
    c = sqlite3.connect(yol)
    c.executescript(BOT_SEMA)
    c.executemany(
        "INSERT INTO weather_markets VALUES (?, ?, 'London', 'EGLC', ?, ?, 6.0, ?, ?, 'expired')",
        [
            ("m1", SORU, "2026-12-01 12:00:00.000000", "RANGE", YES, "temperature_max"),
            ("m2", SORU, "2026-12-02 12:00:00.000000", "RANGE", NO, "temperature_max"),
            ("m3", SORU, "2026-12-03 12:00:00.000000", "RANGE", ACIK, "temperature_max"),
            ("m4", SORU, "2026-11-17 12:00:00.000000", "RANGE", YES, "temperature_max"),
            ("m5", SORU, "2026-12-01 12:00:00.000000", "HIGH", YES, "temperature_max"),
            ("m6", SORU, "2026-12-01 12:00:00.000000", "RANGE", YES, "temperature_min"),
        ],
    )
    c.executemany(
        "INSERT INTO metar_observations (city_code, temp_c, obs_time, day, recorded_at) VALUES ('EGLC', ?, ?, ?, ?)",
        [
            (5.0, "2026-12-01 10:00:00.000000", "2026-12-01", "2026-12-01 10:20:00.000000"),
            (6.0, "2026-12-01 13:00:00.000000", "2026-12-01", "2026-12-01 13:25:00.000000"),
            (7.0, "2026-12-01 14:00:00.000000", "2026-12-01", "2026-12-01 14:20:00.000000"),
            (9.0, "2026-12-02 01:00:00.000000", "2026-12-02", "2026-12-02 01:20:00.000000"),
        ],
    )
    c.executemany(
        "INSERT INTO weather_forecasts (city, target_date, metric, source, predicted_value, fetched_at) "
        "VALUES ('EGLC', '2026-12-01 12:00:00.000000', ?, ?, ?, ?)",
        [
            ("temperature_max", "icon_global", 5.5, "2026-11-30 06:00:00.000000"),
            ("temperature_max", "icon_global", 6.4, "2026-12-01 06:00:00.000000"),
            ("temperature_max", "icon_global", 7.9, "2026-12-01 18:00:00.000000"),
            ("temperature_max", "gfs_seamless", 6.1, "2026-12-01 00:00:00.000000"),
            ("temperature_min", "icon_global", 1.0, "2026-12-01 00:00:00.000000"),
        ],
    )
    c.executemany(
        "INSERT INTO historical_calibrations (city_code, city, date, metric, model, predicted_value, actual_value) "
        "VALUES ('EGLC', 'London', ?, 'temperature_max', 'icon_global', ?, 7.0)",
        [("2026-12-01 00:00:00.000000", 6.4), ("2026-11-17 00:00:00.000000", 6.0)],
    )
    c.executemany(
        "INSERT INTO bets (market_id, order_id, status, realized_pnl, pnl) VALUES (?, ?, ?, ?, ?)",
        [
            ("m1", "metar_m1_1", "won", 1.5, 1.5),
            ("m1", "metar_m1_2", "closed", -0.4, -0.4),
            ("m2", "metar_m2_1", "lost", None, -3.1),
            ("m2", "spread_m2_1", "lost", -2.0, -2.0),
            ("m2", "metar_m2_9", "cancelled", None, None),
            ("m4", "metar_m4_1", "won", 9.0, 9.0),
        ],
    )
    c.commit()
    c.close()
    monkeypatch.setenv("JUNBO_BOT_DB", str(yol))
    return yol


@pytest.fixture
def ob(tmp_path, monkeypatch):
    yol = tmp_path / "orderbook.db"
    c = sqlite3.connect(yol)
    c.execute(
        "CREATE TABLE orderbook_snapshots (id INTEGER PRIMARY KEY, market_id TEXT, best_bid REAL, best_ask REAL, "
        "snapshot_time TEXT)"
    )
    c.executemany(
        "INSERT INTO orderbook_snapshots (market_id, best_bid, best_ask, snapshot_time) VALUES (?, ?, ?, ?)",
        [
            ("m1", 0.20, 0.25, "2026-12-01T11:50:00.000000+00:00"),  # karardan once: kullanilmamali
            ("m1", 0.30, 0.34, "2026-12-01T12:05:00.000000+00:00"),
            ("m1", 0.50, 0.55, "2026-12-01T12:20:00.000000+00:00"),
            ("m2", None, 0.0, "2026-12-02T12:01:00.000000+00:00"),  # gecersiz fiyat
            ("m3", 0.40, 0.45, "2026-12-03T13:00:00.000000+00:00"),  # 60 dk sonra
        ],
    )
    c.commit()
    c.close()
    monkeypatch.setenv("JUNBO_ORDERBOOK_DB", str(yol))
    return yol


def test_baglantilar_salt_okunur(bot, ob):
    for conn in (veri.bot_db(), veri.orderbook_db()):
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("CREATE TABLE yaz (x)")
        conn.close()


def test_marketler_resmi_sonuc_kirli_gun_ve_tip(bot):
    c = veri.bot_db()
    m = veri.marketler(c, "2026-11-15", "2026-12-03")
    assert [(r["id"], r["yes_kazandi"]) for r in m] == [("m1", True), ("m2", False)]
    assert m[0]["istasyon"] == "EGLC" and m[0]["gun"] == "2026-12-01"
    assert [r["id"] for r in veri.marketler(c, "2026-12-01", "2026-12-01", tip=None)] == ["m1", "m5"]
    c.close()


def test_kovada_mi(bot):
    c = veri.bot_db()
    market = veri.marketler(c, "2026-12-01", "2026-12-01")[0]
    c.close()
    assert veri.kovada_mi(market, 6.4) and not veri.kovada_mi(market, 6.6)


def test_ilk_fiyat_karar_anindan_sonraki_ilk_goruntu(ob):
    c = veri.orderbook_db()
    an = datetime(2026, 12, 1, 12, 0)
    assert veri.ilk_fiyat(c, "m1", an) == (0.34, datetime(2026, 12, 1, 12, 5, tzinfo=timezone.utc))
    assert veri.ilk_fiyat(c, "m1", an, taraf="NO")[0] == pytest.approx(0.70)
    assert veri.ilk_fiyat(c, "m2", datetime(2026, 12, 2, 12, 0)) is None
    assert veri.ilk_fiyat(c, "m3", datetime(2026, 12, 3, 12, 0)) is None
    assert veri.ilk_fiyat(c, "m3", datetime(2026, 12, 3, 12, 0), maks_dk=90)[0] == 0.45
    with pytest.raises(ValueError):
        veri.ilk_fiyat(c, "m1", an, taraf="X")
    c.close()


def test_ilk_fiyat_taraf_icin_dolu_kaydi_secer(tmp_path):
    """Bot arsivinin yalniz-ask satiri NO dolumunu engellemez (2026-12-15: arsiv satirlarinda bid yoktu)."""
    yol = tmp_path / "ob2.db"
    c = sqlite3.connect(yol)
    c.execute(
        "CREATE TABLE orderbook_snapshots (id INTEGER PRIMARY KEY, market_id TEXT, best_bid REAL, best_ask REAL, "
        "snapshot_time TEXT)"
    )
    c.executemany(
        "INSERT INTO orderbook_snapshots (market_id, best_bid, best_ask, snapshot_time) VALUES (?, ?, ?, ?)",
        [
            ("n1", None, 0.30, "2026-12-01T12:01:00.000000+00:00"),  # bot arsivi: yalniz ask
            ("n1", 0.25, 0.31, "2026-12-01T12:05:00.000000+00:00"),  # tam defter
        ],
    )
    c.commit()
    c.close()
    ob = sqlite3.connect(yol)
    an = datetime(2026, 12, 1, 12, 0)
    assert veri.ilk_fiyat(ob, "n1", an, taraf="YES") == (0.30, datetime(2026, 12, 1, 12, 1, tzinfo=timezone.utc))
    assert veri.ilk_fiyat(ob, "n1", an, taraf="NO") == (0.75, datetime(2026, 12, 1, 12, 5, tzinfo=timezone.utc))
    ob.close()


def test_metar_yalniz_sisteme_dusmus_gozlemler(bot):
    c = veri.bot_db()
    gozlem = veri.metar(c, "EGLC", datetime(2026, 12, 1), datetime(2026, 12, 2), an=datetime(2026, 12, 1, 13, 30))
    c.close()
    assert [t for _, t in gozlem] == [5.0, 6.0]


def test_tahminler_karar_anindaki_son_deger(bot):
    c = veri.bot_db()
    assert veri.tahminler(c, "EGLC", "2026-12-01", datetime(2026, 12, 1, 12, 0)) == {
        "icon_global": 6.4,
        "gfs_seamless": 6.1,
    }
    assert veri.tahminler(c, "EGLC", "2026-12-01", datetime(2026, 11, 30, 12, 0)) == {"icon_global": 5.5}
    c.close()


def test_gecmis_hatalar_kirli_gunu_atlar(bot):
    c = veri.bot_db()
    assert veri.gecmis_hatalar(c, "2026-11-01", "2026-12-31") == [
        {"istasyon": "EGLC", "gun": "2026-12-01", "model": "icon_global", "tahmin": 6.4, "gercek": 7.0}
    ]
    c.close()


def test_yerel_gun_araligi():
    from scrapers.metar import city_utc_offset

    bas, son = veri.yerel_gun_araligi("KLAX", "2026-12-01")
    ofset = city_utc_offset("KLAX", "2026-12-01")
    assert bas == datetime(2026, 12, 1, tzinfo=timezone.utc) - timedelta(hours=ofset)
    assert son - bas == timedelta(days=1)


def test_islem_pnl_canli_formul():
    ucret = polymarket_fee_from_stake(3.0, 0.4, 0.05)
    assert veri.islem_pnl(3.0, 0.4, True, 0.05) == pytest.approx(settlement_pnl(3.0, 0.4, ucret, True))
    assert veri.islem_pnl(3.0, 0.4, True, 0.05) == pytest.approx(3.0 / 0.4 - 3.0 - ucret)
    assert veri.islem_pnl(3.0, 0.4, False, 0.05) == pytest.approx(-(3.0 + ucret))


def test_canli_metar_gunluk_taban(bot):
    c = veri.bot_db()
    taban = veri.canli_metar_gunluk(c, "2026-11-15", "2026-12-03")
    c.close()
    assert taban == pytest.approx({"2026-12-01": 1.1, "2026-12-02": -3.1, "2026-12-03": 0.0})
