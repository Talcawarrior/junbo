"""METAR-peak modul testleri (2026-08-16, guncel 2026-08-18).

2026-08-18 kullanici kararlari:
  - "Metar betleri acilirken bias a gerek yok" -> bias-top sehir filtresi
    KALDIRILDI, TUM sehirlerin acik marketlerine bakilir.
  - "ya koy" -> kilitli peak ASILIRSA (cur_max > peak) yanlis bucket betleri
    2 dusus beklenmeden DERHAL kapatilir (Milan 18 Agu canli ornegi).
"""

import sys

sys.path.insert(0, r"C:\Users\fdemir\Documents\New project\junbo")

from datetime import datetime, timedelta, timezone

import jobs.metar_peak as mp


class TestMetarPeakConfig:
    def test_metar_stake_is_3_usd(self):
        """Kullanici karari 2026-08-16: METAR bet stake 3 USD (optimum)."""
        assert mp.METAR_STAKE == 3.0

    def test_min_hours_before_close(self):
        """2026-08-18 E config: kapanisa kadar bet acilir (0) — yanlis bucket
        kapatmalari bundan ETKILENMEZ (aktar mekanizmasi ayri calisir)."""
        assert mp.MIN_HOURS_BEFORE_CLOSE == 0


class TestMetarPeakMarketTypeFilter:
    """BUGFIX 2026-08-18: peak mantigi sadece temperature_max + RANGE (tam
    bucket) marketlerine bet acar. Canli 9 bet HIGH/LOW/min marketlerine
    acilmisti (hepsi 0.01 entry, 4 lost) — or-above/or-below marketleri tam
    bucket kazananli degildir, min marketlerine round(peak) ile bet acilamaz.
    """

    def test_sadece_range_temperature_max_markete_bet_acilir(self, market_factory):
        """Bias verisi OLMAYAN sehir de islenir (2026-08-18: bias filtresi
        kaldirildi) ve SADECE RANGE + temperature_max markete bet acilir."""
        import time as _time

        from unittest.mock import patch

        from database.db import get_session
        from database.models import WeatherMarket

        # Ayni sehir, ayni esik, 3 farkli market tipi — sadece 1'i hedef.
        # 2026-08-19: target_date BUGUN olmali (yarinin marketleri islenmez).
        tgt = datetime.now(timezone.utc).replace(tzinfo=None)
        m_range_max = market_factory(
            city="London",
            city_code="EGLL",
            metric="temperature_max",
            market_type="RANGE",
            threshold=24.0,
            target_date=tgt,
        )
        market_factory(
            city="London",
            city_code="EGLL",
            metric="temperature_max",
            market_type="HIGH",
            threshold=24.0,
            target_date=tgt,
        )
        market_factory(
            city="London",
            city_code="EGLL",
            metric="temperature_min",
            market_type="RANGE",
            threshold=24.0,
            target_date=tgt,
        )

        # id'yi session icinde yakala; commit sonrasi ORM instance'i detach
        # olup attribute'lar expire oldugundan (DetachedInstanceError) id
        # uzerinden yeni session'da yeniden yukle.
        called_ids: list[str] = []

        def _fake_bet(*args):  # (session, market, peak) — _open_metar_bet imzasi
            market = args[1]
            called_ids.append(str(market.id))
            return None

        with (
            patch(
                "scrapers.metar.fetch_metar_day",
                # 2026-08-20: gercek epoch (time.time) — naive .timestamp()
                # lokal tz ile yorumlanip bayat korumasini yaniltiyordu.
                return_value=[(int(_time.time()), 24.0)],
            ),
            patch("scrapers.metar.detect_peak", return_value=(24.0, True)),
            patch("scrapers.metar.archive_metar_observations", return_value=0),
            patch.object(mp, "_open_metar_bet", side_effect=_fake_bet),
            patch.object(mp, "_close_wrong_bucket_bets", return_value=0),
        ):
            mp.run_metar_peak_bets()

        # SADECE RANGE + temperature_max markete bet acilir
        assert called_ids == [m_range_max]
        with get_session() as s:
            bet_mkt = s.get(WeatherMarket, m_range_max)
            assert bet_mkt is not None
            assert bet_mkt.market_type == "RANGE"
            assert bet_mkt.metric == "temperature_max"


class TestMetarPeakBrokenLock:
    """2026-08-18 kullanici: "23 e ciktiginda 1 adet dusmesini beklemeyecek
    hemen acacak, cunku 21 den 23 e cikti" — kilitli peak ASILIRSA (cur_max >
    kilitli peak) eski bucket betleri kapatilir VE yeni zirvenin bucket'ina
    dusus beklenmeden bet acilir. Milan 18 Agu: kilit 31C, sonra 32C geldi.
    """

    def test_kilit_asilinca_kapat_ve_yeni_peake_ac(self, market_factory):
        import time as _time

        from unittest.mock import patch

        now = datetime.now(timezone.utc).replace(tzinfo=None)
        # kilitli peak 24.0 ama son gozlem 25.0 (zirve asildi).
        # 2026-08-20: gozlemler GUNCEL GERCEK epoch olmali — naive .timestamp()
        # lokal tz ile yorumlanip 45dk bayat korumasini yaniltiyordu.
        rows = [
            (int(_time.time()) - 120, 24.0),
            (int(_time.time()) - 60, 25.0),
        ]
        # 2026-08-19: target_date BUGUN olmali (yarinin marketleri islenmez).
        tgt = now
        m_24 = market_factory(
            city="Milan",
            city_code="LIMC",
            metric="temperature_max",
            market_type="RANGE",
            threshold=24.0,
            target_date=tgt,
        )
        m_25 = market_factory(
            city="Milan",
            city_code="LIMC",
            metric="temperature_max",
            market_type="RANGE",
            threshold=25.0,
            target_date=tgt,
        )
        closed_calls: list[float] = []
        bet_calls: list[float] = []

        def _fake_bet(_session, market, peak):
            bet_calls.append(float(market.threshold))
            return None

        with (
            patch("scrapers.metar.fetch_metar_day", return_value=rows),
            patch("scrapers.metar.detect_peak", return_value=(24.0, True)),
            patch("scrapers.metar.archive_metar_observations", return_value=0),
            patch.object(mp, "_open_metar_bet", side_effect=_fake_bet),
            patch.object(
                mp,
                "_close_wrong_bucket_bets",
                side_effect=lambda _s, _c, _td, bucket: closed_calls.append(bucket),
            ),
        ):
            mp.run_metar_peak_bets()

        # yeni zirve (25.0) kazanan sayilir, kapatma onunla cagrilir
        # (diger testlerden kalan sehir marketleri de ayni mock'u gorur;
        # onlar icin de kapatma 25.0 ile cagrilir — hepsi ayni kural)
        assert closed_calls and all(c == 25.0 for c in closed_calls)
        # ESKI kilitli bucket'a (24) bet YOK; YENI zirveye (25) dusus
        # beklenmeden bet acilir
        assert 25.0 in bet_calls
        assert 24.0 not in bet_calls
        assert m_24 is not None
        assert m_25 is not None


class TestBlacklistRemoved:
    """2026-08-21 kullanici karari: METAR_PEAK_BLACKLIST tamamen kaldirildi.
    Denver (KBKF) sorgusu sonrasi kullanici riski kabul etti — tum sehirlerde
    (eski kara liste VHHH/ZGSZ/KBKF/KATL/KSEA/KSFO/NZWN dahil) METAR-peak bet
    acilir."""

    def test_blacklist_bos(self):
        assert mp.METAR_PEAK_BLACKLIST == set()

    def test_eski_kara_liste_sehri_bet_acilir(self, market_factory):
        """2026-08-20'de ZGSZ kara listedeydi ve bet acilmazdi; kara liste
        kaldirildigi icin ZGSZ artik normal akisla _open_metar_bet'e gider.

        2026-11-22: ornek sehir VHHH -> ZGSZ. VHHH (Hong Kong) cozumu METAR
        degil HKO oldugu icin NON_METAR_RESOLUTION ile ayrica atlanir
        (bkz. TestNonMetarResolution); kara liste kavrami degismedi."""
        import time as _time

        from unittest.mock import patch

        tgt = datetime.now(timezone.utc).replace(tzinfo=None)
        m_hk = market_factory(
            city="Shenzhen",
            city_code="ZGSZ",
            metric="temperature_max",
            market_type="RANGE",
            threshold=30.0,
            target_date=tgt,
            yes_price=0.30,
        )
        called_ids: list[str] = []

        def _fake_bet(*args):
            market = args[1]
            called_ids.append(str(market.id))
            return None

        with (
            patch(
                "scrapers.metar.fetch_metar_day",
                return_value=[(int(_time.time()) - 120, 30.0), (int(_time.time()) - 60, 30.0)],
            ),
            patch("scrapers.metar.archive_metar_observations", return_value=0),
            patch.object(mp, "_avg_peak_hour", return_value=0.0),
            patch.object(mp.bot_config.strategy, "metar_early_entry", True),  # saat gelmis
            patch.object(mp, "_open_metar_bet", side_effect=_fake_bet),
            patch.object(mp, "_close_wrong_bucket_bets", return_value=0),
        ):
            mp.run_metar_peak_bets()

        assert called_ids == [m_hk], f"kara liste kaldirildi -> bet acilmali: {called_ids}"
        assert "ZGSZ" not in mp.METAR_PEAK_BLACKLIST


class TestMetarRefetchPerCity:
    """2026-12-23 (kullanici "Evet, duzelt"): bayat veride yeniden cekim KOVA basina 2x3 sn bekliyor ve
    onbellekteki ayni veriyi okuyordu; yerel gunu bitmis sehirler de bekletiliyordu -> aksam turu ~30 dk,
    "METAR poll timed out" + ust uste iki tur."""

    @staticmethod
    def _calistir(market_factory, fetch, offset):
        """3 kovali (24/25/26) Tokyo turu; (kova id'leri, RJTT cagrilari, beklemeler, acilan betler, aktar)."""
        from unittest.mock import patch

        from database.db import get_session
        from database.models import WeatherMarket

        tgt = datetime.now(timezone.utc).replace(tzinfo=None)
        ids = [
            market_factory(
                city="Tokyo",
                city_code="RJTT",
                metric="temperature_max",
                market_type="RANGE",
                threshold=k,
                target_date=tgt,
                yes_price=0.30,
            )
            for k in (24.0, 25.0, 26.0)
        ]
        cagri: list[dict] = []
        uyku: list[float] = []
        acilan: list[str] = []
        aktar: list[float] = []

        def _fetch(*args, **kwargs):
            if args[0] != "RJTT":
                return []
            cagri.append(kwargs)
            return fetch(len(cagri))

        def _bet(*args):  # (session, market, peak)
            if str(args[1].id) in ids:
                acilan.append(str(args[1].id))
            return None

        with (
            patch("scrapers.metar.fetch_metar_day", side_effect=_fetch),
            patch("scrapers.metar.city_utc_offset", return_value=offset),
            patch("scrapers.metar.archive_metar_observations", return_value=0),
            patch("time.sleep", side_effect=uyku.append),
            patch.object(mp, "collect_metar_archive", return_value=0),
            patch.object(mp, "_avg_peak_hour", return_value=0.0),
            patch.object(mp.bot_config.strategy, "metar_early_entry", True),
            patch.object(mp, "_open_metar_bet", side_effect=_bet),
            patch.object(mp, "_close_wrong_bucket_bets", side_effect=lambda _s, _c, _td, bucket: aktar.append(bucket)),
        ):
            try:
                mp.run_metar_peak_bets()
            finally:
                # oturumun temp DB'si paylasilir: acik kova birakirsak sonraki testler onlara da bet acar
                with get_session() as s:
                    s.query(WeatherMarket).filter(WeatherMarket.id.in_(ids)).delete(synchronize_session=False)
        return ids, cagri, uyku, acilan, aktar

    def test_yerel_gun_asamasi(self):
        def _e(metin):
            return datetime.fromisoformat(metin).replace(tzinfo=timezone.utc).timestamp()

        # Tokyo +9: 22 Aralik yerel gunu = 21 Ara 15:00 -> 22 Ara 15:00 UTC
        assert mp._yerel_gun_asamasi("2026-12-22", 9.0, _e("2026-12-21T14:59:00")) == "baslamadi"
        assert mp._yerel_gun_asamasi("2026-12-22", 9.0, _e("2026-12-21T15:00:00")) == "suruyor"
        assert mp._yerel_gun_asamasi("2026-12-22", 9.0, _e("2026-12-22T14:59:00")) == "suruyor"
        assert mp._yerel_gun_asamasi("2026-12-22", 9.0, _e("2026-12-22T15:00:00")) == "bitti"
        # New York -5: 22 Aralik yerel gunu = 22 Ara 05:00 -> 23 Ara 05:00 UTC
        assert mp._yerel_gun_asamasi("2026-12-22", -5.0, _e("2026-12-22T04:59:00")) == "baslamadi"
        assert mp._yerel_gun_asamasi("2026-12-22", -5.0, _e("2026-12-23T04:59:00")) == "suruyor"

    def test_gunu_bitmis_sehir_beklenmez_aktar_calisir(self, market_factory):
        import time as _time

        eski = [(int(_time.time()) - 3 * 3600, 24.0)]
        _ids, cagri, uyku, acilan, aktar = self._calistir(market_factory, lambda _n: eski, offset=24.0)
        assert len(cagri) == 1, "yalniz ilk paralel cekim; yeniden cekim yok"
        assert uyku == [] and acilan == []
        assert aktar and all(b == 24.0 for b in aktar), "yanlis kova kapatma gun bitince de calismali"

    def test_bayat_sehir_turda_bir_kez_ve_onbelleksiz_cekilir(self, market_factory):
        import time as _time

        eski = [(int(_time.time()) - 2 * 3600, 24.0)]
        _ids, cagri, uyku, acilan, _aktar = self._calistir(market_factory, lambda _n: eski, offset=0.0)
        assert len(cagri) == 1 + 3, "3 kova icin toplam 3 deneme (eskiden kova basina 3)"
        assert uyku == [3, 3]
        assert all(k.get("force") is True for k in cagri[1:]), "yeniden cekim onbellegi atlamali"
        assert acilan == []

    def test_taze_veri_sehrin_tum_kovalarina_yansir(self, market_factory):
        import time as _time

        simdi = int(_time.time())
        eski, taze = [(simdi - 7200, 24.0)], [(simdi - 7200, 24.0), (simdi - 60, 26.0)]
        ids, cagri, uyku, acilan, _aktar = self._calistir(
            market_factory, lambda n: eski if n == 1 else taze, offset=0.0
        )
        assert len(cagri) == 2 and uyku == []
        assert acilan == [ids[2]], "bet taze zirvenin (26C) kovasina acilmali"

    def test_gunu_baslamamis_sehir_yeniden_cekilmez(self, market_factory):
        _ids, cagri, uyku, acilan, _aktar = self._calistir(market_factory, lambda _n: [], offset=-24.0)
        assert len(cagri) == 1 and uyku == [] and acilan == []

    def test_bos_ilk_cekim_bir_kez_onbelleksiz_yenilenir(self, market_factory):
        import time as _time

        taze = [(int(_time.time()) - 60, 25.0)]
        ids, cagri, _uyku, acilan, _aktar = self._calistir(market_factory, lambda n: [] if n == 1 else taze, offset=0.0)
        assert len(cagri) == 2 and cagri[1].get("force") is True
        assert acilan == [ids[1]]


class TestMetarPeakStaleRefresh:
    """2026-08-20 kullanici: "duzeltmeye calismadi" — bayat METAR gorunce
    pasif atlamak yerine DERHAL yeniden cekim denenir; taze veri gelirse
    bet mantigi devam eder."""

    def test_bayat_metar_yeniden_cekim_taze_gelirse_bet_acilir(self, market_factory):
        import time as _time

        from unittest.mock import patch

        tgt = datetime.now(timezone.utc).replace(tzinfo=None)
        m_24 = market_factory(
            city="London",
            city_code="EGLC",
            metric="temperature_max",
            market_type="RANGE",
            threshold=24.0,
            target_date=tgt,
            yes_price=0.30,
        )
        called_ids: list[str] = []
        stale = int(_time.time()) - 3600  # 60 dk eski (bayat)

        def _fake_bet(*args):
            market = args[1]
            called_ids.append(str(market.id))
            return None

        def _fetch_side(*a, **k):
            # ilk cagri bayat seri, ikinci cagri (yeniden cekim) taze
            if _fetch_side.n == 0:
                _fetch_side.n += 1
                return [(stale, 23.0), (stale + 600, 24.0)]
            return [(stale + 3600, 24.0), (int(_time.time()), 24.0)]

        _fetch_side.n = 0

        with (
            patch("scrapers.metar.fetch_metar_day", side_effect=_fetch_side),
            patch("scrapers.metar.archive_metar_observations", return_value=0),
            patch.object(mp, "_avg_peak_hour", return_value=0.0),
            patch.object(mp.bot_config.strategy, "metar_early_entry", True),
            patch.object(mp, "_open_metar_bet", side_effect=_fake_bet),
            patch.object(mp, "_close_wrong_bucket_bets", return_value=0),
        ):
            mp.run_metar_peak_bets()

        # bayat -> yeniden cekim -> taze veri -> bet ACILIR
        assert called_ids == [m_24]

    def test_bayat_metar_yeniden_cekim_de_bayat_atlanir(self, market_factory):
        import time as _time

        from unittest.mock import patch

        tgt = datetime.now(timezone.utc).replace(tzinfo=None)
        m_24 = market_factory(
            city="Paris",
            city_code="LFPB",
            metric="temperature_max",
            market_type="RANGE",
            threshold=24.0,
            target_date=tgt,
            yes_price=0.30,
        )
        called_ids: list[str] = []
        stale = int(_time.time()) - 3600  # 60 dk eski (bayat)

        def _fake_bet(*args):
            market = args[1]
            called_ids.append(str(market.id))
            return None

        with (
            # iki cagri da bayat (yeniden cekim cozmedi)
            patch("scrapers.metar.fetch_metar_day", return_value=[(stale, 24.0)]),
            patch("scrapers.metar.archive_metar_observations", return_value=0),
            patch.object(mp, "_avg_peak_hour", return_value=0.0),
            patch.object(mp.bot_config.strategy, "metar_early_entry", True),
            patch.object(mp, "_open_metar_bet", side_effect=_fake_bet),
            patch.object(mp, "_close_wrong_bucket_bets", return_value=0),
        ):
            mp.run_metar_peak_bets()

        assert called_ids == []  # tazelenemedi -> atlandi
        assert m_24 is not None

    def test_bayat_veride_aktar_calisir_yeni_bet_yok(self, market_factory):
        """2026-08-20 kullanici onayi: bayat veri YENI bet acmayi engeller
        ama aktar (yanlis bucket kapatma) calismaya devam eder."""
        import time as _time

        from unittest.mock import patch

        tgt = datetime.now(timezone.utc).replace(tzinfo=None)
        m_24 = market_factory(
            city="Amsterdam",
            city_code="EHAM",
            metric="temperature_max",
            market_type="RANGE",
            threshold=24.0,
            target_date=tgt,
            yes_price=0.30,
        )
        called_ids: list[str] = []
        closed_calls: list[float] = []
        stale = int(_time.time()) - 3600  # 60 dk eski (bayat)

        def _fake_bet(*args):
            market = args[1]
            called_ids.append(str(market.id))
            return None

        with (
            # yeniden cekim de bayat doner
            patch("scrapers.metar.fetch_metar_day", return_value=[(stale, 24.0)]),
            patch("scrapers.metar.archive_metar_observations", return_value=0),
            patch("scrapers.metar.detect_peak", return_value=(24.0, True)),
            patch.object(mp, "_avg_peak_hour", return_value=0.0),
            patch.object(mp.bot_config.strategy, "metar_early_entry", True),
            patch.object(mp, "_open_metar_bet", side_effect=_fake_bet),
            patch.object(
                mp,
                "_close_wrong_bucket_bets",
                side_effect=lambda _s, _c, _td, bucket: closed_calls.append(bucket),
            ),
        ):
            mp.run_metar_peak_bets()

        # aktar CALISTI (kazanan bucket 24 ile kapatma denendi)...
        assert closed_calls and all(c == 24.0 for c in closed_calls)
        # ...ama bayat veri yuzunden YENI BET ACILMADI
        assert called_ids == []
        assert m_24 is not None


class TestMetarPeakStaleThreshold:
    """2026-08-20 kullanici onayi: bayat esigi istasyon kadansina gore.
    60dk (saatlik) istasyonlarda 90dk — 45dk esigi her saat tetikleniyordu
    (Wuhan/Chongqing/Qingdao/Busan); 30dk istasyonlarda 45dk kalir."""

    def test_saatlik_istasyonda_90dk_esik(self):
        from database.db import get_session
        from database.models import MetarObservation

        now = datetime.now(timezone.utc).replace(tzinfo=None)
        with get_session() as s:
            for i in range(10):
                obs = now - timedelta(hours=10 - i)
                s.add(
                    MetarObservation(
                        city_code="ZHHH",
                        city="Wuhan",
                        temp_c=30.0,
                        obs_time=obs,
                        day=obs.strftime("%Y-%m-%d"),
                    )
                )
            s.commit()
            # 60dk araliklar -> medyan >= 55 -> 90dk esik
            assert mp._stale_threshold_min(s, "ZHHH") == 90.0

    def test_30dk_istasyonda_45dk_esik(self):
        from database.db import get_session
        from database.models import MetarObservation

        now = datetime.now(timezone.utc).replace(tzinfo=None)
        with get_session() as s:
            for i in range(10):
                obs = now - timedelta(minutes=30 * (10 - i))
                s.add(
                    MetarObservation(
                        city_code="EGLC",
                        city="London",
                        temp_c=20.0,
                        obs_time=obs,
                        day=obs.strftime("%Y-%m-%d"),
                    )
                )
            s.commit()
            # 30dk araliklar -> 45dk esik (varsayilan)
            assert mp._stale_threshold_min(s, "EGLC") == 45.0

    def test_veri_yoksa_45dk_varsayilan(self):
        from database.db import get_session

        with get_session() as s:
            assert mp._stale_threshold_min(s, "BILINMEYEN") == 45.0


class TestMetarPeakDailyCap:
    """2026-08-21 kullanici karari: gunluk METAR-peak bet cap'i
    (METAR_PEAK_MAX_BETS_PER_DAY=12, backtest cap12 en karli +$834 %82.6).
    Cap dolunca YENI bet acilmaz; aktar kapatma cap'tan bagimsiz devam eder."""

    def test_cap_dolunca_bir_market_disari_kalir(self, market_factory):
        """cap=1 iken 2 uygun marketten SADECE 1'i bet acar (ikisi de ayni
        bucket 24C — ikisi qualify olur, cap ikincisini keser)."""
        import time as _time

        from unittest.mock import patch

        from config.settings import bot_config
        from database.db import get_session
        from database.models import Bet

        # 2026-08-21: conftest temp DB session-scoped (paylasimli) — onceki
        # testlerin biraktigi bet/archive satirlari cap sayacini veya bucket'i
        # kirletir. Temiz defter ile basla (TestCloseWrongBucketBets deseni).
        from database.models import MetarObservation, WeatherMarket

        with get_session() as s:
            s.query(Bet).delete()
            s.query(MetarObservation).delete()
            s.query(WeatherMarket).delete()
            s.commit()

        tgt = datetime.now(timezone.utc).replace(tzinfo=None)
        market_factory(
            city="London",
            city_code="EGLC",
            metric="temperature_max",
            market_type="RANGE",
            threshold=24.0,
            target_date=tgt,
            yes_price=0.30,
        )
        market_factory(
            city="Paris",
            city_code="LFPG",
            metric="temperature_max",
            market_type="RANGE",
            threshold=24.0,
            target_date=tgt,
            yes_price=0.30,
        )
        called_ids: list[str] = []

        def _fake_bet(*args):
            market = args[1]
            called_ids.append(str(market.id))
            # basarili acilis simule et (None donerse cap sayaci artmaz)
            from types import SimpleNamespace

            return SimpleNamespace(entry_price=0.5, stake_amount=3.0)

        bot_config.strategy.metar_peak_max_bets_per_day = 1  # test: cap=1
        try:
            with (
                patch(
                    "scrapers.metar.fetch_metar_day",
                    return_value=[(int(_time.time()) - 120, 23.0), (int(_time.time()) - 60, 24.0)],
                ),
                patch("scrapers.metar.archive_metar_observations", return_value=0),
                patch.object(mp, "_avg_peak_hour", return_value=0.0),
                patch.object(mp.bot_config.strategy, "metar_early_entry", True),  # saat gelmis
                patch.object(mp, "_open_metar_bet", side_effect=_fake_bet),
                patch.object(mp, "_close_wrong_bucket_bets", return_value=0),
            ):
                mp.run_metar_peak_bets()
        finally:
            bot_config.strategy.metar_peak_max_bets_per_day = 12
        assert len(called_ids) == 1, f"cap=1 iken yalnizca 1 bet acilmali: {called_ids}"

    def test_cap_mevcut_gunluk_betlerle_birlikte_sayilir(self, market_factory):
        """Gun icinde acilan metar beti cap'e sayilir — bugun zaten 1 metar bet
        varsa cap=1 iken YENI bet acilmaz."""
        import time as _time

        from unittest.mock import patch

        from config.settings import bot_config
        from database.db import get_session
        from database.models import Bet

        # 2026-08-21: paylasimli temp DB temiz defter (onceki test kirliligi).
        from database.models import MetarObservation, WeatherMarket

        with get_session() as s:
            s.query(Bet).delete()
            s.query(MetarObservation).delete()
            s.query(WeatherMarket).delete()
            s.commit()

        tgt = datetime.now(timezone.utc).replace(tzinfo=None)
        # qualify olan market (RANGE temp_max)
        market_factory(
            city="London",
            city_code="EGLC",
            metric="temperature_max",
            market_type="RANGE",
            threshold=24.0,
            target_date=tgt,
            yes_price=0.30,
        )
        # qualify OLMAYAN market (HIGH — run_metar_peak_bets'de aday degil);
        # bu markete bugun acilmis metar beti cap sayacina girer.
        m_high = market_factory(
            city="Paris",
            city_code="LFPG",
            metric="temperature_max",
            market_type="HIGH",
            threshold=24.0,
            target_date=tgt,
            yes_price=0.30,
        )
        called_ids: list[str] = []

        def _fake_bet(*args):
            market = args[1]
            called_ids.append(str(market.id))
            from types import SimpleNamespace

            return SimpleNamespace(entry_price=0.5, stake_amount=3.0)

        with get_session() as s:
            # bugun acilmis 1 metar beti zaten var (status bagimsiz sayilir)
            s.add(
                Bet(
                    market_id=m_high,
                    order_id="metar_prev_1",
                    status="placed",
                    placed_at=datetime.now(timezone.utc).replace(tzinfo=None),
                    city="Paris",
                    stake_amount=3.0,
                    entry_price=0.3,
                )
            )
            s.commit()

        bot_config.strategy.metar_peak_max_bets_per_day = 1
        try:
            with (
                patch(
                    "scrapers.metar.fetch_metar_day",
                    return_value=[(int(_time.time()) - 120, 24.0), (int(_time.time()) - 60, 24.0)],
                ),
                patch("scrapers.metar.archive_metar_observations", return_value=0),
                patch.object(mp, "_avg_peak_hour", return_value=0.0),
                patch.object(mp.bot_config.strategy, "metar_early_entry", True),  # saat gelmis
                patch.object(mp, "_open_metar_bet", side_effect=_fake_bet),
                patch.object(mp, "_close_wrong_bucket_bets", return_value=0),
            ):
                mp.run_metar_peak_bets()
        finally:
            bot_config.strategy.metar_peak_max_bets_per_day = 12
        assert called_ids == [], f"cap zaten dolu -> yeni bet acilmamali: {called_ids}"


class TestPeakWatchOrdering:
    """2026-08-21 kullanici: "kilit takibi sehir isimlerini utc ye gore
    sirala, en doguda sehir en basta en batidaki en sonda" — peak_watch_list
    lon (boylam) DESC doner; lon'suz eski kayitlar sona gider."""

    def test_peak_watch_dogu_bati_sirali(self, tmp_path):
        import utils.activity_log as al

        db = tmp_path / "peakwatch_test.db"
        original = al._DB_PATH
        al._DB_PATH = str(db)
        try:
            today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            al.update_peak_watch(
                [
                    {
                        "city": "Los Angeles",
                        "cur": 33.0,
                        "prev": 33.0,
                        "direction": "FLAT",
                        "status": "kilitli peak=33.0",
                        "peak": 33.0,
                        "day": today,
                        "lon": -118.2,
                    },
                    {
                        "city": "Wellington",
                        "cur": 20.0,
                        "prev": 19.0,
                        "direction": "UP",
                        "status": "takip",
                        "peak": None,
                        "day": today,
                        "lon": 174.8,
                    },
                    {
                        "city": "London",
                        "cur": 24.0,
                        "prev": 23.0,
                        "direction": "UP",
                        "status": "erken giris",
                        "peak": 24.0,
                        "day": today,
                        "lon": -0.1,
                    },
                    # lon'suz eski kayit (r.get("lon") -> None) sona gider
                    {
                        "city": "EskiSehir",
                        "cur": 20.0,
                        "prev": None,
                        "direction": "-",
                        "status": "takip",
                        "peak": None,
                        "day": today,
                    },
                ]
            )
            cities = [r["city"] for r in al.peak_watch_list()]
        finally:
            al._DB_PATH = original
        assert cities == ["Wellington", "London", "Los Angeles", "EskiSehir"], cities


class TestCityLonFallback:
    """2026-08-21: peak_watch lon bos marketlerde _ICAO_COORDS fallback'i.

    Kullanici: "kilit takibi sehir isimlerini utc ye gore sirala" — market
    kaydinda longitude 0/None olan sehirler (bazilari weather_markets'ta
    bos kaliyor) _ICAO_COORDS (ICAO->koordinat) tablosundan doldurulur.
    """

    def test_lon_bos_ise_icao_fallback(self):
        from types import SimpleNamespace

        from config.settings import _ICAO_COORDS
        from jobs.metar_peak import _city_lon

        # longitude bos (None) -> ICAO tablosundan (London EGLL)
        m = SimpleNamespace(city_code="EGLL", longitude=None)
        assert _city_lon(m) == _ICAO_COORDS["EGLL"][1]

        # longitude 0.0 (0 == False) -> ICAO tablosundan
        m0 = SimpleNamespace(city_code="KLAX", longitude=0.0)
        assert _city_lon(m0) == _ICAO_COORDS["KLAX"][1]

        # longitude dolu -> market onceliklidir (ICAO'ya bakilmaz)
        m_dolu = SimpleNamespace(city_code="EGLL", longitude=-0.055)
        assert _city_lon(m_dolu) == -0.055

        # ICAO'da da yok -> None (siralamada en sona duser)
        m_yer = SimpleNamespace(city_code="XXXX", longitude=None)
        assert _city_lon(m_yer) is None


class TestMetarPeakAccounting:
    """2026-10-27 (S14): METAR-peak bet acarken entry_fee de kasadan dusulur.

    Onceki halde yalnizca stake debit ediliyor, fee sadece realized_pnl
    icine gomuluyordu -> cash_balance fee toplami kadar (~$34.66) fazla
    gorunuyor, portfolio ile bet tablolari birbirini tutmuyordu.
    """

    def test_open_metar_bet_debits_stake_and_fee(self, market_factory):
        from database.db import get_session
        from database.models import Portfolio

        with get_session() as s:
            pf = s.query(Portfolio).filter_by(id=1).first()
            if pf is None:
                s.add(
                    Portfolio(
                        id=1,
                        initial_value=1000.0,
                        current_value=1000.0,
                        cash_balance=1000.0,
                        total_value=1000.0,
                        total_realized_pnl=0.0,
                    )
                )
                s.commit()
                pf = s.query(Portfolio).filter_by(id=1).first()
            cash_before = float(pf.cash_balance or 0.0)

            m_id = market_factory(
                city="Testville",
                city_code="TEST",
                metric="temperature_max",
                market_type="RANGE",
                threshold=25.0,
                target_date=datetime.now(timezone.utc).replace(tzinfo=None),
                status="open",
                yes_price=0.40,
            )
            from database.models import WeatherMarket

            market = s.query(WeatherMarket).filter_by(id=m_id).first()
            assert market is not None
            bet = mp._open_metar_bet(s, market, 25.0)
            s.commit()

            assert bet is not None, "bet acilmaliydi (giris 0.40 gecerli aralikta)"
            assert bet.bet_type == "metar_peak"

            fee = float(bet.entry_fee or 0.0)
            assert fee > 0, "entry_fee hesaplanmis olmali"

            cash_after = float(s.query(Portfolio).filter_by(id=1).first().cash_balance or 0.0)
            expected = cash_before - float(bet.amount) - fee
            # utils.accounting._to_float her hareketi 2 ondaliga yuvarlar.
            assert abs(cash_after - round(expected, 2)) < 1e-6, (
                f"stake + fee birlikte dusulmeli: beklenti {expected:.4f}, gercek {cash_after:.4f}"
            )
            # Fee gercekten kasadan cikti mi (yalnizca stake olsaydi 998.00 kalirdi)?
            assert cash_after < cash_before - float(bet.amount) + 1e-9, "entry_fee kasadan dusulmemis"


class TestNonMetarResolution:
    """2026-11-22: cozum kaynagi METAR olmayan sehirde (Hong Kong = Hong Kong
    Observatory) METAR-peak bet ACILMAZ. Kara listeden farkli: tutma orani
    degil, veri kaynagi uyumsuzlugu."""

    def test_hong_kong_metar_disi(self):
        assert "VHHH" in mp.NON_METAR_RESOLUTION

    def test_hong_kong_bet_acilmaz_diger_sehir_acilir(self, market_factory):
        import time as _time

        from unittest.mock import patch

        tgt = datetime.now(timezone.utc).replace(tzinfo=None)
        m_hk = market_factory(
            city="Hong Kong",
            city_code="VHHH",
            metric="temperature_max",
            market_type="RANGE",
            threshold=30.0,
            target_date=tgt,
            yes_price=0.30,
        )
        m_sz = market_factory(
            city="Shenzhen",
            city_code="ZGSZ",
            metric="temperature_max",
            market_type="RANGE",
            threshold=30.0,
            target_date=tgt,
            yes_price=0.30,
        )
        called_ids: list[str] = []

        def _fake_bet(*args):
            called_ids.append(str(args[1].id))
            return None

        with (
            patch(
                "scrapers.metar.fetch_metar_day",
                return_value=[(int(_time.time()) - 120, 30.0), (int(_time.time()) - 60, 30.0)],
            ),
            patch("scrapers.metar.archive_metar_observations", return_value=0),
            patch.object(mp, "_avg_peak_hour", return_value=0.0),
            patch.object(mp.bot_config.strategy, "metar_early_entry", True),
            patch.object(mp, "_open_metar_bet", side_effect=_fake_bet),
            patch.object(mp, "_close_wrong_bucket_bets", return_value=0),
        ):
            mp.run_metar_peak_bets()

        assert m_hk not in called_ids, "HK cozumu HKO -> METAR-peak bet acilmamali"
        assert m_sz in called_ids


class TestEarlyEntryDisabled:
    """2026-11-23 kullanici karari ("Evet, kapat"): METAR-peak ERKEN giris
    varsayilan KAPALI. Kapaliyken ortalama peak saati hesaplanmaz; yalnizca
    1-dusus kilidi (detect_peak, 30 dk onay) + aktar calisir. Replay: erken
    ACIK -$132.24 / KAPALI +$14.67 (17 Kas haric)."""

    def test_varsayilan_kapali(self):
        from config.settings import StrategyConfig

        assert StrategyConfig().metar_early_entry is False

    def test_env_ile_geri_acilir(self, monkeypatch):
        from config.settings import BotConfig, bot_config

        monkeypatch.setenv("METAR_EARLY_ENTRY", "true")
        cfg = BotConfig(polymarket=bot_config.polymarket, meteo=bot_config.meteo)
        assert cfg.strategy.metar_early_entry is True
        monkeypatch.setenv("METAR_EARLY_ENTRY", "false")
        cfg = BotConfig(polymarket=bot_config.polymarket, meteo=bot_config.meteo)
        assert cfg.strategy.metar_early_entry is False

    @staticmethod
    def _run(market_factory, rows, avg_mock):
        from unittest.mock import patch

        tgt = datetime.now(timezone.utc).replace(tzinfo=None)
        m15 = market_factory(
            city="London",
            city_code="EGLC",
            metric="temperature_max",
            market_type="RANGE",
            threshold=15.0,
            target_date=tgt,
            yes_price=0.30,  # ucuz: eski hibritte erken giris adayi olurdu
        )
        called_ids: list[str] = []

        def _fake_bet(*args):
            called_ids.append(str(args[1].id))
            return None

        with (
            patch("scrapers.metar.fetch_metar_day", return_value=rows),
            patch("scrapers.metar.archive_metar_observations", return_value=0),
            patch("scrapers.metar.city_utc_offset", return_value=0.0),
            patch.object(mp, "_avg_peak_hour", avg_mock),
            patch.object(mp, "_stale_threshold_min", return_value=1e9),
            patch.object(mp, "_open_metar_bet", side_effect=_fake_bet),
            patch.object(mp, "_close_wrong_bucket_bets", return_value=0),
            patch.object(mp.bot_config.strategy, "metar_early_entry", False),
        ):
            mp.run_metar_peak_bets()
        return m15, called_ids

    def test_kapaliyken_kilit_yoksa_bet_acilmaz(self, market_factory):
        from unittest.mock import MagicMock

        base = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        # yukselen seri, dusus yok -> kilit yok (eski hibritte "saat gelmis" erken giris olurdu)
        rows = [(int((base + timedelta(hours=h)).timestamp()), 10.0 + h * 0.5) for h in (10, 11, 12, 13, 14)]
        avg_mock = MagicMock(return_value=0.0)
        m15, called_ids = self._run(market_factory, rows, avg_mock)
        assert m15 not in called_ids, f"erken giris kapali -> kilitsiz bet acilmamali: {called_ids}"
        avg_mock.assert_not_called()  # kapaliyken ortalama peak saati hic hesaplanmaz

    def test_kapaliyken_kilitle_bet_acilir(self, market_factory):
        from unittest.mock import MagicMock

        base = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        # 12:30'da 15C zirve; 13:05 ilk dusus, 13:40 onay (>= 30 dk) -> kilit 15C
        rows = [
            (int((base + timedelta(hours=12)).timestamp()), 14.0),
            (int((base + timedelta(hours=12, minutes=30)).timestamp()), 15.0),
            (int((base + timedelta(hours=13, minutes=5)).timestamp()), 14.0),
            (int((base + timedelta(hours=13, minutes=40)).timestamp()), 14.0),
        ]
        avg_mock = MagicMock(return_value=0.0)
        m15, called_ids = self._run(market_factory, rows, avg_mock)
        # oturumun temp DB'sinde onceki testlerin marketleri de acik kalabilir; bu
        # testin marketi (15C, kilitli bucket) mutlaka bet almali.
        assert m15 in called_ids, f"kilit 15C -> 15C marketine bet acilmali: {called_ids}"
        avg_mock.assert_not_called()
