"""Kova eslemesi (2026-12-09): zirve, marketin KENDI biriminde kovaya duser.

Canli olcum (23 Eki - 29 Kas, temiz gunler) uc hata gosterdi:
  - ABD F marketleri: bot esigin C orta noktasini yuvarliyordu -> 234 gunun
    28'inde yanlis kova, 19'unda "market yok".
  - Denver: Polymarket 23 Eki 2026'dan beri KDEN ile cozuyor, bot KBKF izliyordu
    (yeni `?ids=KDEN` adres bicimi taninmiyordu).
  - Eksi derece: "-1C" esigi 1.0 okunuyordu (2.254 marketin tamami); "1C" marketi
    kopya sanilip atlaniyor, "0C" marketi "okunamadi" sanilip hic kaydedilmiyordu.

Sorular gercek Polymarket metinleridir; kural ornekleri market aciklamasindandir.
"""

from __future__ import annotations

import time
from collections import defaultdict
from datetime import datetime, timezone
from unittest.mock import patch

import pytest

import jobs.metar_peak as mp
from engine.market_parser import MarketParser
from scrapers.metar import city_utc_offset, parse_temp_bucket, temp_in_bucket, unit_degree
from scrapers.polymarket import PolymarketScraper


def _q(city: str, bucket: str) -> str:
    return f"Will the highest temperature in {city} be {bucket} on December 9?"


#: (market kimligi, soru kovasi, DB'deki C orta nokta)
DALLAS = [
    ("f52", "between 52-53°F", 11.4),
    ("f54", "between 54-55°F", 12.5),
    ("f56", "between 56-57°F", 13.6),
]


class TestParseTempBucket:
    @pytest.mark.parametrize(
        "text,low,high,unit",
        [
            ("between 46-47°F", 46, 47, "F"),
            ("between 67–68°F", 67, 68, "F"),  # uzun tire
            ("64–65°F", 64, 65, "F"),  # "between" yok
            ("20-21°F", 20, 21, "F"),
            ("between 50–51 °F", 50, 51, "F"),  # bosluklu birim
            ("between 42°F and 43°F", 42, 43, "F"),
            ("45°F or below", None, 45, "F"),
            ("74°F or higher", 74, None, "F"),
            ("27°C", 27, 27, "C"),
            ("4 °C", 4, 4, "C"),
            ("0°C", 0, 0, "C"),
            ("-1°C", -1, -1, "C"),
            ("\u22121°C", -1, -1, "C"),  # unicode eksi
            ("-5°C or below", None, -5, "C"),
            ("-3°C or higher", -3, None, "C"),
            ("between -3--2°F", -3, -2, "F"),
            ("between -1-0°F", -1, 0, "F"),
            ("at least 54°F", 54, None, "F"),  # NYC 16 Kas 2026
            ("at most 40°F", None, 40, "F"),
        ],
    )
    def test_gercek_soru_bicimleri(self, text, low, high, unit):
        b = parse_temp_bucket(_q("Helsinki", text))
        assert b is not None, text
        assert (b.low, b.high, b.unit) == (low, high, unit)

    @pytest.mark.parametrize("q", [None, "", "Hong Kong temperature", "Will London exceed 30C on 2026-08-08? #1"])
    def test_kova_metni_yoksa_none(self, q):
        assert parse_temp_bucket(q) is None

    @pytest.mark.parametrize(
        "text,kind",
        [("at least 54°F", "HIGH"), ("at most 40°F", "LOW"), ("between 54-55°F", "RANGE"), ("-1°C", "RANGE")],
    )
    def test_acik_uclu_market_tam_kova_degil(self, text, kind):
        assert PolymarketScraper()._determine_market_type(_q("Dallas", text)) == kind


class TestPolymarketRule:
    """Market aciklamasindaki resmi ornekler."""

    @pytest.mark.parametrize("c,f", [(18.3, 65), (17.8, 64), (19.0, 66), (-22.5, -8), (12.5, 55)])
    def test_fahrenheit(self, c, f):
        assert unit_degree(c, "F") == f

    @pytest.mark.parametrize("c,d", [(13.9, 14), (17.4, 17), (16.5, 17), (-1.7, -2), (-8.5, -8)])
    def test_celsius(self, c, d):
        assert unit_degree(c, "C") == d

    def test_dallas_25_kasim(self):
        """METAR 12.2C = 54F -> 54-55F kovasi. Eski esleme esigi 12.5 -> 13 sayip bulamiyordu."""
        assert temp_in_bucket(_q("Dallas", "between 54-55°F"), 12.5, 12.2)
        assert not temp_in_bucket(_q("Dallas", "between 52-53°F"), 11.4, 12.2)

    def test_her_f_degeri_tam_bir_kovaya_duser(self):
        """-10..45C arasi her onda bir deger, ardisik 2F kovalarin TAM BIRINE duser."""
        qs = [_q("Dallas", f"between {a}-{a + 1}°F") for a in range(0, 130, 2)]
        for t10 in range(-100, 451):
            hits = [q for q in qs if temp_in_bucket(q, None, t10 / 10.0)]
            assert len(hits) == 1, (t10 / 10.0, hits)

    def test_kenar_kovalar(self):
        assert temp_in_bucket(_q("Moscow", "-5°C or below"), 5.0, -7.2)
        assert not temp_in_bucket(_q("Moscow", "-5°C or below"), 5.0, -4.4)
        assert temp_in_bucket(_q("Miami", "90°F or higher"), 32.2, 33.0)

    def test_eski_kayitta_isaret_kayipsa_soru_gecerli(self):
        """DB'de threshold=1.0 ama soru -1C: kovayi soru belirler."""
        assert temp_in_bucket(_q("Moscow", "-1°C"), 1.0, -1.0)
        assert not temp_in_bucket(_q("Moscow", "-1°C"), 1.0, 1.0)

    def test_soru_okunamazsa_esik_yedegi(self):
        assert temp_in_bucket("Hong Kong temperature", 34.0, 33.6)
        assert not temp_in_bucket("Hong Kong temperature", 34.0, 33.4)
        assert not temp_in_bucket(None, None, 10.0)


class TestThresholdSign:
    parser = MarketParser()

    @pytest.mark.parametrize(
        "text,value",
        [
            ("-1°C", -1.0),
            ("\u22122°C", -2.0),
            ("-5°C or below", -5.0),
            ("0°C", 0.0),
            ("7°C", 7.0),
            ("14°F or below", -10.0),
            ("-4°F or below", -20.0),
        ],
    )
    def test_tek_deger(self, text, value):
        assert self.parser._extract_threshold(_q("Moscow", text)) == (value, "celsius", None, None)

    def test_eksi_aralik(self):
        _mid, _unit, low, high = self.parser._extract_threshold(_q("Chicago", "between -3--2°F"))
        assert (low, high) == (-19.4, -18.9)

    def test_araliktaki_tire_eksi_sayilmaz(self):
        """88-89F icindeki tire ayractir; 89F eksiye donmemeli."""
        assert self.parser._extract_threshold(_q("Miami", "88-89°F"))[0] == 31.7
        _mid, _unit, low, high = self.parser._extract_threshold(_q("Miami", "between 88-89°F"))
        assert (low, high) == (31.1, 31.7)


def _raw(mid: str, city: str, bucket: str, station: str = "UUWW") -> dict:
    return {
        "id": mid,
        "question": _q(city, bucket),
        "title": f"Highest temperature in {city} on December 9?",
        "description": "This market will resolve to the temperature range",
        "outcomePrices": '["0.30", "0.70"]',
        "endDate": "2026-12-09T12:00:00Z",
        "resolutionSource": (
            f"https://aviationweather.gov/api/data/metar?ids={station}&format=raw&date=2026-12-10T09:00:00Z&hours=30"
        ),
    }


class TestScraperStoresColdMarkets:
    @staticmethod
    def _save(raws) -> dict:
        from database.db import get_session
        from database.models import WeatherMarket

        s = PolymarketScraper()
        with patch.object(s, "_fetch_raw_markets", return_value=raws):
            s.fetch_and_save()
        with get_session() as db:
            rows = db.query(WeatherMarket).filter(WeatherMarket.id.in_([r["id"] for r in raws])).all()
            return {m.id: (m.threshold, m.market_type) for m in rows}

    def test_eksi_sifir_arti_ayri_kaydedilir(self):
        """-1C, 0C ve 1C ayri marketlerdir; hicbiri kopya/okunamadi sayilmaz."""
        saved = self._save(
            [
                _raw("cold-lo", "Moscow", "-2°C or below"),
                _raw("cold-m1", "Moscow", "-1°C"),
                _raw("cold-0", "Moscow", "0°C"),
                _raw("cold-1", "Moscow", "1°C"),
                _raw("cold-2", "Moscow", "2°C"),
            ]
        )
        assert saved == {
            "cold-lo": (-2.0, "LOW"),
            "cold-m1": (-1.0, "RANGE"),
            "cold-0": (0.0, "RANGE"),
            "cold-1": (1.0, "RANGE"),
            "cold-2": (2.0, "RANGE"),
        }

    @pytest.mark.parametrize("order", [("fix-1", "fix-m1"), ("fix-m1", "fix-1")])
    def test_yanlis_isaretli_eski_kayit_tek_taramada_duzelir(self, market_factory, order):
        """DB'de threshold=1.0 yazili -1C satiri, 1C marketinin verisiyle EZILMEZ (gelis sirasi farketmez).

        Canli 2026-12-09: kopya aramasi esige baktigi icin -1C satirinin fiyati/raw_data'si
        her taramada 1C marketinden yaziliyordu (75 satirin 63'u).
        """
        import json

        from database.db import get_session
        from database.models import WeatherMarket

        with get_session() as db:
            db.query(WeatherMarket).filter(WeatherMarket.city == "Helsinki").delete()
        market_factory(
            id="fix-m1",
            question=_q("Helsinki", "-1°C"),
            city="Helsinki",
            city_code="EFHK",
            threshold=1.0,
            market_type="RANGE",
            target_date=datetime(2026, 12, 9, 12, 0, 0),
        )
        raws = {
            "fix-1": _raw("fix-1", "Helsinki", "1°C", station="EFHK"),
            "fix-m1": _raw("fix-m1", "Helsinki", "-1°C", station="EFHK"),
        }
        saved = self._save([raws[k] for k in order])
        assert {k: v[0] for k, v in saved.items()} == {"fix-1": 1.0, "fix-m1": -1.0}
        with get_session() as db:
            for mid in order:
                assert json.loads(db.get(WeatherMarket, mid).raw_data)["id"] == mid

    def test_ayni_kovanin_baska_etkinlikteki_kopyasi_yine_eklenmez(self):
        """Ayni sehir/gun/kova iki etkinlikte varsa tek satir tutulur (eski kural korunur)."""
        first = _raw("dup-a", "Warsaw", "3°C", station="EPWA")
        assert set(self._save([first])) == {"dup-a"}
        assert set(self._save([_raw("dup-b", "Warsaw", "3°C", station="EPWA")])) == set()

    def test_esigi_okunamayan_market_yine_atlanir(self):
        assert self._save([_raw("no-thr", "Moscow", "a new record")]) == {}


class TestDenverStation:
    @pytest.mark.parametrize(
        "source,icao",
        [
            (
                "https://aviationweather.gov/api/data/metar?ids=KDEN&format=raw&date=2026-12-10T09:00:00Z&hours=30",
                "KDEN",
            ),
            ("https://www.weather.gov/wrh/timeseries?site=KBKF", "KBKF"),
            ("https://www.wunderground.com/history/daily/us/co/aurora/KBKF", "KBKF"),
            ("https://www.weather.gov.hk/en/cis/climat.htm", ""),
        ],
    )
    def test_cozum_istasyonu_adresten_okunur(self, source, icao):
        assert PolymarketScraper()._extract_resolution_icao({"resolutionSource": source}) == icao

    def test_denver_marketi_kden_ile_kaydedilir(self):
        parsed = PolymarketScraper()._parse_market(_raw("den-1", "Denver", "between 50-51°F", station="KDEN"))
        assert parsed["city_code"] == "KDEN"
        assert abs(parsed["latitude"] - 39.8617) < 0.01
        assert abs(parsed["longitude"] + 104.6732) < 0.01

    def test_kden_yerel_saati_yaz_saatini_izler(self):
        """Boylam yedegi (lon/15 = -7) yazin 1 saat yanlis olurdu."""
        assert city_utc_offset("KDEN", "2026-12-09", -104.6732) == -7.0
        assert city_utc_offset("KDEN", "2026-07-09", -104.6732) == -6.0


def _run_peak(peak_c: float) -> list[str]:
    """Canli donguyu kilitli `peak_c` zirvesiyle kosar; bet acilan market kimlikleri."""
    opened: list[str] = []

    def _fake_bet(_session, market, _peak):
        opened.append(str(market.id))
        return None

    with (
        patch("scrapers.metar.fetch_metar_day", return_value=[(int(time.time()), peak_c)]),
        patch("scrapers.metar.detect_peak", return_value=(peak_c, True)),
        patch("scrapers.metar.archive_metar_observations", return_value=0),
        patch.object(mp, "_open_metar_bet", side_effect=_fake_bet),
        patch.object(mp, "_close_wrong_bucket_bets", return_value=0),
    ):
        mp.run_metar_peak_bets()
    return opened


class TestLiveBucketChoice:
    @pytest.fixture(autouse=True)
    def _temiz_tablolar(self):
        from database.db import get_session
        from database.models import Bet, MetarObservation, WeatherMarket

        with get_session() as s:
            s.query(Bet).delete()
            s.query(WeatherMarket).delete()
            s.query(MetarObservation).delete()

    @staticmethod
    def _markets(market_factory, city, code, buckets, market_type="RANGE"):
        for mid, text, thr in buckets:
            market_factory(
                id=mid,
                question=_q(city, text),
                city=city,
                city_code=code,
                market_type=market_type,
                threshold=thr,
                target_date=datetime.now(timezone.utc).replace(tzinfo=None),
            )

    @pytest.mark.parametrize("peak,mid", [(11.1, "f52"), (12.2, "f54"), (12.8, "f54"), (13.3, "f56"), (13.9, "f56")])
    def test_abd_dogru_f_kovasi(self, market_factory, peak, mid):
        self._markets(market_factory, "Dallas", "KDAL", DALLAS)
        assert _run_peak(peak) == [mid]

    @pytest.mark.parametrize("peak,mid", [(-1.7, "m2"), (-1.0, "m1"), (0.0, "z0"), (1.0, "p1")])
    def test_eksi_ve_sifir_derece(self, market_factory, peak, mid):
        self._markets(
            market_factory,
            "Moscow",
            "UUWW",
            [("m2", "-2°C", -2.0), ("m1", "-1°C", -1.0), ("z0", "0°C", 0.0), ("p1", "1°C", 1.0)],
        )
        assert _run_peak(peak) == [mid]

    @pytest.mark.parametrize("peak,warned", [(12.2, False), (15.6, False), (5.0, True)])
    def test_market_yok_uyarisi_yalniz_gercekten_yoksa(self, market_factory, peak, warned):
        """58F+ kenar kovasi (HIGH) tasarim geregi atlanir, "market yok" degildir."""
        self._markets(market_factory, "Dallas", "KDAL", DALLAS)
        self._markets(market_factory, "Dallas", "KDAL", [("f58", "58°F or higher", 14.4)], market_type="HIGH")
        with patch("utils.activity_log.log_event") as log:
            _run_peak(peak)
        missing = [c.args for c in log.call_args_list if "market DB'de yok" in str(c.args)]
        assert bool(missing) is warned, missing

    @pytest.mark.parametrize("peak,closed", [(12.2, 0), (12.8, 0), (13.3, 1)])
    def test_aktar_ayni_f_kovasinda_beti_kapatmaz(self, market_factory, peak, closed):
        """54F -> 55F ayni kovadir (C yuvarlamasi 12 -> 13 degisse de bet tutulur)."""
        from database.db import get_session
        from database.models import Bet, Portfolio

        self._markets(market_factory, "Dallas", "KDAL", DALLAS)
        with get_session() as s:
            s.merge(Portfolio(id=1, cash_balance=100.0, total_value=100.0))
            s.add(
                Bet(
                    market_id="f54",
                    city="Dallas",
                    city_code="KDAL",
                    side="YES",
                    amount=2.0,
                    stake_amount=2.0,
                    price=0.5,
                    entry_price=0.5,
                    shares=4.0,
                    current_price=0.5,
                    status="placed",
                    strike_temp=12.5,
                    order_id="metar_f54_1",
                )
            )
        today = datetime.now(timezone.utc).replace(tzinfo=None)
        with get_session() as s, patch("utils.clob_live.live_exit_price", return_value=0.4):
            assert mp._close_wrong_bucket_bets(s, "KDAL", today, peak) == closed


class TestZeroThresholdVisible:
    def test_sifir_derece_marketi_analizde_eksik_sayilmaz(self, market_factory, caplog):
        from engine.calculator import Calculator

        mid = market_factory(
            question=_q("Moscow", "0°C"),
            city="Moscow",
            city_code="UUWW",
            market_type="RANGE",
            threshold=0.0,
            target_date=datetime(2099, 1, 1, 12, 0, 0),
        )
        with caplog.at_level("WARNING"):
            Calculator().analyze_market(mid)
        assert "Market eksik bilgi" not in caplog.text


class TestReplayUsesLiveRule:
    """Hibrit replay canli ile AYNI kovayi secer (ayni fonksiyon)."""

    DAY = "2026-11-25"

    def _archive(self, markets):
        from replay.archive import Archive, half_up

        a = Archive.__new__(Archive)
        a.range_markets = defaultdict(list)
        for mid, text, thr in markets:
            a.range_markets[("KDAL", self.DAY, half_up(thr))].append(
                {"id": mid, "question": _q("Dallas", text), "threshold": thr}
            )
        return a

    @pytest.mark.parametrize("peak,ids", [(12.2, ["f54"]), (13.3, ["f56"]), (20.0, [])])
    def test_f_kovasi(self, peak, ids):
        assert [m["id"] for m in self._archive(DALLAS).range_markets_at("KDAL", self.DAY, peak)] == ids

    def test_isareti_kayip_eski_kayit(self):
        a = self._archive([("m1", "-1°C", 1.0), ("p2", "2°C", 2.0)])
        assert [m["id"] for m in a.range_markets_at("KDAL", self.DAY, -1.0)] == ["m1"]
        assert a.range_markets_at("KDAL", self.DAY, 1.0) == []
