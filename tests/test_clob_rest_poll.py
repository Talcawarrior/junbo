"""CLOB REST yedegi + arsiv kilidi regresyonlari (2026-11-18).

1. _clob_rest_poll_once: marketler get_session() icinde ORM nesnesi olarak
   yukleniyor, raw_data session kapandiktan sonra okunuyordu ->
   DetachedInstanceError yutuluyor, HIC HTTP istegi atilmiyordu.
2. _archive_clob_prices: tek baglanti + tek transaction ile JUNBO_DATA_DIR
   altindaki orderbook.db'ye yazar.
3. WS _on_event: arsiv yazimi event loop DISINDA (asyncio.to_thread).
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from database.db import get_session
from database.models import WeatherMarket

_IDS = ("rest-poll-t1", "rest-poll-t2", "rest-poll-t3")


def _seed(ids, status="open"):
    tgt = datetime(2030, 1, 2, 0, 0, 0)
    with get_session() as s:
        for i, mid in enumerate(ids):
            s.add(
                WeatherMarket(
                    id=mid,
                    question=f"q-{mid}",
                    city="Testville",
                    metric="temperature_max",
                    threshold=10.0 + i,
                    target_date=tgt,
                    status=status,
                    yes_price=0.10,
                    last_updated=datetime(2030, 1, 1) - timedelta(hours=3),
                    raw_data=json.dumps({"clobTokenIds": json.dumps([f"tok-{mid}", f"no-{mid}"])}),
                )
            )


def _cleanup(ids):
    with get_session() as s:
        s.query(WeatherMarket).filter(WeatherMarket.id.in_(list(ids))).delete(synchronize_session=False)


@pytest.fixture
def seeded():
    _cleanup(_IDS)
    _seed(_IDS)
    yield _IDS
    _cleanup(_IDS)


class _Resp:
    status_code = 200

    def __init__(self, ask):
        self._ask = ask

    def json(self):
        return {
            "asks": [{"price": str(self._ask), "size": "10"}, {"price": "0.99", "size": "5"}],
            "bids": [{"price": "0.38", "size": "5"}, {"price": "0.40", "size": "20"}],
        }


def test_rest_poll_reaches_network_archives_and_refreshes_prices(seeded, monkeypatch):
    import requests

    import bot_loop

    urls = []

    def _fake_get(url, *a, **k):
        urls.append(url)
        return _Resp(0.42)

    archived = []
    monkeypatch.setattr(requests, "get", _fake_get)
    monkeypatch.setattr(bot_loop, "_archive_clob_prices", lambda items: archived.extend(items) or len(items))

    bot_loop._clob_rest_poll_once()

    hit = [u for u in urls if any(f"tok-{mid}" in u for mid in seeded)]
    assert len(hit) == len(seeded), "REST yedegi her acik market icin /book istegi atmali"
    assert {str(m.id) for m, *_ in archived} >= set(seeded)
    # 2026-12-15: yedek tam defteri cekiyor; alis tarafi da arsive gitmeli (onceden yalniz ask yaziliyordu)
    kitaplar = [item[2] for item in archived if str(item[0].id) in seeded]
    assert len(kitaplar) == len(seeded)
    assert all(k["best_bid"] == 0.40 and k["best_ask"] == 0.42 and k["num_bid_levels"] == 2 for k in kitaplar)
    with get_session() as s:
        rows = s.query(WeatherMarket.id, WeatherMarket.yes_price).filter(WeatherMarket.id.in_(list(seeded))).all()
    assert all(abs(float(p) - 0.42) < 1e-9 for _id, p in rows), "yes_price canli ask ile tazelenmeli"


def test_archive_clob_prices_single_transaction_to_data_dir(tmp_path, monkeypatch):
    import bot_loop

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

    items = [
        (
            SimpleNamespace(
                id=f"m{i}", city="X", metric="temperature_max", target_date=datetime(2030, 1, 2), threshold=float(i)
            ),
            0.1 * (i + 1),
        )
        for i in range(3)
    ]
    assert bot_loop._archive_clob_prices(items) == 3

    con = sqlite3.connect(tmp_path / "orderbook.db")
    rows = con.execute(
        "SELECT market_id, token_id, target_date, best_ask FROM orderbook_snapshots ORDER BY id"
    ).fetchall()
    con.close()
    assert [r[0] for r in rows] == ["m0", "m1", "m2"]
    assert {r[1] for r in rows} == {"0"}
    assert rows[0][2] == "2030-01-02 00:00:00"


def test_archive_clob_prices_writes_bid_side_when_book_given(tmp_path, monkeypatch):
    """REST yedeginin tam defteri: alis, derinlik ve seviye sayilari da yazilir (2026-12-15)."""
    import bot_loop
    from utils.orderbook_metrics import parse_orderbook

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

    wm = SimpleNamespace(
        id="kitap", city="X", metric="temperature_max", target_date=datetime(2030, 1, 2), threshold=1.0
    )
    kitap = parse_orderbook({"bids": [{"price": "0.40", "size": "20"}], "asks": [{"price": "0.42", "size": "10"}]})
    assert bot_loop._archive_clob_prices([(wm, 0.42, kitap), (wm, 0.43)]) == 2

    con = sqlite3.connect(tmp_path / "orderbook.db")
    rows = con.execute(
        "SELECT token_id, best_bid, best_ask, bid_depth_usd, ask_depth_usd, spread, num_bid_levels, num_ask_levels "
        "FROM orderbook_snapshots ORDER BY id"
    ).fetchall()
    con.close()
    assert rows[0] == ("0", 0.40, 0.42, 8.0, 4.2, 0.02, 1, 1)
    assert rows[1] == ("0", None, 0.43, None, None, None, None, None)  # yalniz fiyat (WS olayi)


def test_parse_orderbook_best_levels_and_depth():
    from utils.orderbook_metrics import parse_orderbook

    m = parse_orderbook(
        {
            "bids": [{"price": "0.38", "size": "5"}, {"price": "0.40", "size": "20"}, {"price": "0", "size": "9"}],
            "asks": [{"price": "0.99", "size": "5"}, {"price": "0.42", "size": "10"}, {"price": "x", "size": "1"}],
        }
    )
    assert (m["best_bid"], m["best_ask"], m["spread"]) == (0.40, 0.42, 0.02)
    assert (m["bid_depth_usd"], m["ask_depth_usd"]) == (9.9, 9.15)
    assert (m["num_bid_levels"], m["num_ask_levels"]) == (3, 3)
    assert parse_orderbook({})["best_bid"] is None


def _price_change(tok, bid, ask):
    """Polymarket belgesindeki `price_change` bicimi (docs.polymarket.com/market-data/realtime-data)."""
    return {
        "event_type": "price_change",
        "market": "0xkosul",  # kosul kimligi: bot market numarasi DEGIL
        "price_changes": [
            {"asset_id": tok, "price": bid, "size": "10", "side": "BUY", "hash": "", "best_bid": bid, "best_ask": ask}
        ],
        "timestamp": "1797609900001",
    }


def test_yes_token_raw_data_bicimleri():
    import bot_loop

    assert bot_loop._yes_token(json.dumps({"clobTokenIds": json.dumps(["111", "222"])})) == "111"
    assert bot_loop._yes_token(json.dumps({"clobTokenIds": ["333", "444"]})) == "333"
    assert bot_loop._yes_token(None) is None
    assert bot_loop._yes_token("bozuk") is None
    assert bot_loop._yes_token(json.dumps({"clobTokenIds": []})) is None


def test_ws_defter_ozetleri_resmi_bicimler():
    """Market kanali olaylari belgedeki bicimle (2026-12-22); yalniz en iyi satisi olanlar fiyat tazeler."""
    import bot_loop

    book = {
        "event_type": "book",
        "market": "0xabc",
        "asset_id": "A",
        "timestamp": "1",
        "hash": "",
        "bids": [{"price": "0.08", "size": "100"}, {"price": "0.09", "size": "50"}],
        "asks": [{"price": "0.99", "size": "10"}, {"price": "0.98", "size": "20"}],
    }
    ((tok, oz),) = bot_loop._ws_defter_ozetleri(book)
    assert tok == "A" and (oz["best_bid"], oz["best_ask"], oz["num_bid_levels"]) == (0.09, 0.98, 2)
    assert oz["bid_depth_usd"] == 12.5

    pc = _price_change("A", bid="0.09", ask="0.98")
    pc["price_changes"] += [
        {"asset_id": "B", "price": "0.5", "side": "SELL", "best_bid": "0", "best_ask": "1"},  # satis yok
        {"price": "0.5", "best_bid": "0.4", "best_ask": "0.6"},  # asset_id yok
    ]
    assert bot_loop._ws_defter_ozetleri(pc) == [("A", {"best_bid": 0.09, "best_ask": 0.98, "spread": 0.89})]

    bba = {"event_type": "best_bid_ask", "market": "0xabc", "asset_id": "C", "best_bid": "0.73", "best_ask": "0.77"}
    assert bot_loop._ws_defter_ozetleri(bba) == [("C", {"best_bid": 0.73, "best_ask": 0.77, "spread": 0.04})]
    tek = {"event_type": "best_bid_ask", "asset_id": "D", "best_bid": "0", "best_ask": "0.4"}
    assert bot_loop._ws_defter_ozetleri(tek) == [("D", {"best_bid": None, "best_ask": 0.4, "spread": None})]

    for diger in (
        {"event_type": "last_trade_price", "asset_id": "A", "price": "0.08"},
        {"event_type": "tick_size_change", "asset_id": "A"},
        {"event_type": "new_market", "assets_ids": ["A"]},
        {"event_type": "book", "asset_id": "A", "bids": [], "asks": []},
        {"event_type": "best_bid_ask", "asset_id": "A", "best_ask": "x"},
        {},
    ):
        assert bot_loop._ws_defter_ozetleri(diger) == []


@pytest.mark.asyncio
async def test_ws_archive_write_runs_off_event_loop(monkeypatch):
    """WS fiyat + arsiv yazimi event loop DISINDA ve toplu (2026-11-18; WS duzeltmesi 2026-12-22)."""
    import asyncio

    import bot_loop
    import scrapers.clob_stream as cs

    mid = "ws-arch-t1"
    _cleanup([mid])
    _seed([mid])
    state = SimpleNamespace(is_running=True)
    offloaded = []

    class _FakeStream:
        def __init__(self, assets, on_event, **_k):
            self.on_event = on_event

        async def run(self, stop=None, max_retries=None):
            await self.on_event(_price_change(f"tok-{mid}", bid="0.33", ask="0.37"))
            for _ in range(300):
                if getattr(bot_loop, "_ws_fiyat_yaz", None) in offloaded:
                    break
                await asyncio.sleep(0.01)
            state.is_running = False

    async def _fake_to_thread(fn, *args, **kwargs):
        offloaded.append(fn)
        return None

    monkeypatch.setattr(cs, "CLOBMarketStream", _FakeStream)
    monkeypatch.setattr(asyncio, "to_thread", _fake_to_thread)
    monkeypatch.setattr(bot_loop, "_CLOB_WS_YAZ_SN", 0.01, raising=False)
    direct = []
    monkeypatch.setattr(bot_loop, "_archive_clob_prices", lambda items: direct.extend(items) or 0)
    try:
        await asyncio.wait_for(bot_loop.clob_stream_loop(state), timeout=20)
        with get_session() as s:
            fiyat = s.query(WeatherMarket.yes_price).filter(WeatherMarket.id == mid).scalar()
    finally:
        _cleanup([mid])

    assert getattr(bot_loop, "_ws_fiyat_yaz", None) in offloaded, "WS yazimi to_thread ile event loop disina alinmali"
    assert direct == [], "arsiv event loop icinde senkron cagrilmamali"
    assert abs(fiyat - 0.10) < 1e-9, "olay isleyici DB'ye senkron yazmamali"


@pytest.mark.asyncio
async def test_ws_yes_token_ile_abone_olur_ve_olayi_dogru_markete_yazar(monkeypatch):
    """Eski hata: abonelik market numarasiyla, olay `market` (kosul kimligi) alaniyla eslesiyordu (2026-12-22)."""
    import asyncio

    import bot_loop
    import scrapers.clob_stream as cs

    ids = ("ws-map-t1", "ws-map-t2")
    _cleanup(ids)
    _seed(ids)
    state = SimpleNamespace(is_running=True)
    abonelik = []
    arsiv = []

    class _FakeStream:
        def __init__(self, assets, on_event, **_k):
            abonelik.extend(assets)
            self.on_event = on_event

        async def run(self, stop=None, max_retries=None):
            await self.on_event(_price_change("tok-ws-map-t1", bid="0.33", ask="0.37"))
            await self.on_event(_price_change("tanimsiz-token", bid="0.40", ask="0.60"))
            await self.on_event(
                {
                    "event_type": "book",
                    "market": "0xkosul2",
                    "asset_id": "tok-ws-map-t2",
                    "bids": [{"price": "0.55", "size": "10"}],
                    "asks": [{"price": "0.61", "size": "4"}],
                }
            )
            for _ in range(300):
                if len(arsiv) >= 2:
                    break
                await asyncio.sleep(0.01)
            state.is_running = False

    monkeypatch.setattr(cs, "CLOBMarketStream", _FakeStream)
    monkeypatch.setattr(bot_loop, "_CLOB_WS_YAZ_SN", 0.01, raising=False)
    monkeypatch.setattr(bot_loop, "_clob_rest_poll_once", lambda: None)
    monkeypatch.setattr(bot_loop, "_archive_clob_prices", lambda items: arsiv.extend(items) or len(items))
    try:
        await asyncio.wait_for(bot_loop.clob_stream_loop(state), timeout=20)
        with get_session() as s:
            fiyat = dict(
                s.query(WeatherMarket.id, WeatherMarket.yes_price).filter(WeatherMarket.id.in_(list(ids))).all()
            )
    finally:
        _cleanup(ids)

    assert {"tok-ws-map-t1", "tok-ws-map-t2"} <= set(abonelik)
    assert not set(abonelik) & set(ids), "abonelik market numarasiyla degil CLOB token kimligiyle yapilmali"
    assert fiyat == {"ws-map-t1": 0.37, "ws-map-t2": 0.61}
    yazilan = {str(item[0].id): item for item in arsiv}
    assert set(yazilan) == set(ids), "tanimsiz token arsive gitmemeli"
    assert yazilan["ws-map-t1"][2]["best_bid"] == 0.33
    assert yazilan["ws-map-t2"][2]["num_bid_levels"] == 1


@pytest.mark.asyncio
async def test_rest_yedegi_ws_bagliyken_de_calisir(monkeypatch):
    """Eski hata: bagli ama ise yaramayan WS REST yedegini durduruyordu, fiyat tazelemesi sessizce kesilirdi."""
    import asyncio

    import bot_loop
    import scrapers.clob_stream as cs

    ids = ("ws-rest-t1",)
    _cleanup(ids)
    _seed(ids)
    state = SimpleNamespace(is_running=True)
    rest = []

    class _SessizStream:
        def __init__(self, assets, on_event, **_k):
            pass

        async def run(self, stop=None, max_retries=None):
            for _ in range(300):
                if len(rest) >= 2:
                    break
                await asyncio.sleep(0.01)
            state.is_running = False

    monkeypatch.setattr(cs, "CLOBMarketStream", _SessizStream)
    monkeypatch.setattr(bot_loop, "_CLOB_REST_ARALIK_SN", 0.01, raising=False)
    monkeypatch.setattr(bot_loop, "_clob_rest_poll_once", lambda: rest.append(1))
    try:
        await asyncio.wait_for(bot_loop.clob_stream_loop(state), timeout=20)
    finally:
        _cleanup(ids)
    assert len(rest) >= 2


@pytest.mark.asyncio
async def test_ws_ulasilamazsa_rest_surer_ve_ws_sonra_yeniden_denenir(monkeypatch):
    """WARP WS tasimiyor: 3 basarisizliktan sonra REST surer, WS bekleyip yeniden denenir (2026-12-22)."""
    import asyncio

    import bot_loop
    import scrapers.clob_stream as cs

    ids = ("ws-retry-t1",)
    _cleanup(ids)
    _seed(ids)
    state = SimpleNamespace(is_running=True)
    denemeler = []
    rest = []

    class _KopukStream:
        def __init__(self, assets, on_event, **_k):
            denemeler.append(1)
            if len(denemeler) >= 5:
                state.is_running = False

        async def run(self, stop=None, max_retries=None):
            raise ConnectionError("General SOCKS server failure")

    monkeypatch.setattr(cs, "CLOBMarketStream", _KopukStream)
    for ad in ("_CLOB_WS_HATA_SN", "_CLOB_WS_BEKLE_SN", "_CLOB_REST_ARALIK_SN"):
        monkeypatch.setattr(bot_loop, ad, 0.01, raising=False)
    monkeypatch.setattr(bot_loop, "_clob_rest_poll_once", lambda: rest.append(1))
    try:
        await asyncio.wait_for(bot_loop.clob_stream_loop(state), timeout=20)
    finally:
        _cleanup(ids)
    assert len(denemeler) >= 5, "3 basarisizliktan sonra WS bekleyip yeniden denenmeli"
    assert rest, "WS ulasilamazken REST yedegi calismali"


def test_ws_fiyat_yaz_ayni_defteri_tekrar_arsivlemez(monkeypatch):
    import bot_loop

    ids = ("ws-yaz-t1",)
    _cleanup(ids)
    _seed(ids)
    arsiv = []
    monkeypatch.setattr(bot_loop, "_archive_clob_prices", lambda items: arsiv.extend(items) or len(items))
    wm = SimpleNamespace(
        id="ws-yaz-t1", city="Testville", metric="temperature_max", target_date=datetime(2030, 1, 2), threshold=10.0
    )
    son: dict = {}
    oz = {"best_bid": 0.30, "best_ask": 0.35, "spread": 0.05}
    try:
        bot_loop._ws_fiyat_yaz([("tok-ws-yaz-t1", wm, oz)], son)
        bot_loop._ws_fiyat_yaz([("tok-ws-yaz-t1", wm, dict(oz))], son)  # ayni ust seviye
        bot_loop._ws_fiyat_yaz([("tok-ws-yaz-t1", wm, {"best_bid": 0.31, "best_ask": 0.35, "spread": 0.04})], son)
        with get_session() as s:
            satir = s.query(WeatherMarket.yes_price, WeatherMarket.no_price).filter(WeatherMarket.id == "ws-yaz-t1")
            yes, no = satir.one()
    finally:
        _cleanup(ids)
    assert [item[2]["best_bid"] for item in arsiv] == [0.30, 0.31]
    assert abs(yes - 0.35) < 1e-9 and abs(no - 0.65) < 1e-9
