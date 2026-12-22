"""Background bot loops: scan-and-bet, settlement, stale cleanup.

ASYNCIO safety: Each loop has a SINGLE try/except wrapping the entire body
so that no exception can silently kill the loop without logging.

Watchdog: settlement_loop monitors scan_loop health via state.last_scan.
"""

import asyncio
import logging
import os
from datetime import date, datetime, timezone, timedelta

from database.db import get_session
from database.models import WeatherMarket

_verify_ui: object | None = None
_verify_poly: object | None = None
try:
    from scripts.verify_ui_markets import verify_all_open_dates as _verify_ui
    from scripts.verify_ui_markets import verify_db_vs_poly as _verify_poly
except ImportError:
    pass

logger = logging.getLogger("BOT_LOOP")

# Timeout values (seconds)
_FETCH_TIMEOUT = 60
# 2026-11-08: the market fetch runs ~97 public-search queries spaced 1 s
# apart by the async client's per-host throttle plus the weather_markets
# upsert, so a full scrape needs ~2.5-3 min.  The 60 s cap aborted the wait
# while the worker thread kept writing, and the next cycle started a second
# writer (duplicate-key race).  The market fetch gets its own budget and
# run_fetch_markets is single-flight, so overlapping cycles coalesce;
# other fetches stay at 60 s.
_MARKET_FETCH_TIMEOUT = 300
_CYCLE_TIMEOUT = 180

# Akilli tarama ayarlari
_FAST_MODE_MINUTES = 30
_FAST_SCAN_INTERVAL = 60
# Tarama (bet acma) dongusu, Polymarket fiyat cekme temposuyla ayni: 5 dk.
# Onceden 15 dk'ydi; o sure yalnizca Open-Meteo'nin saatlik rate-limit'ini
# beklemek icindi. Artik meteo cekimi tarama dongusunden ayrildi (asagidaki
# "decouple" adimi), boylece bahisler Polymarket verisinin tazelendigi 5 dk
# temposunda acilabilir.
_NORMAL_SCAN_INTERVAL = 300  # 5 dakika (Polymarket fetch temposuyla hizali)

# Fiyat poller: 2 gun sonrasi (yeni tarih) marketler acildiginda 30 dk boyunca
# her dakika fiyat cek, sonra tekrar 5 dk'ya don. Tarih uzerinden tetikleme:
# acik marketlerin en guncel tarihi ilerlediginde (orn. 20/7 -> 21/7) 1 kez tetiklenir.
_FAST_PRICE_INTERVAL = 60  # 1 dakika
_FAST_PRICE_WINDOW = 30 * 60  # 30 dakika

# Watchdog thresholds (seconds)
_WATCHDOG_WARNING = 900  # 15 dakika — warning
_WATCHDOG_DEAD = 1800  # 30 dakika — dead
_WATCHDOG_RESTART = 3600  # 1 saat — restart

# Polymarket fiyat poll dongusu — PnL ve UI fiyatlarini canli tutar
_PRICE_POLL_INTERVAL = 300  # 5 dakika

# Meteo tahmin dongusu — Open-Meteo saatlik guncellenir
_WEATHER_FETCH_INTERVAL = 3600  # 1 saat

# METAR canli sicaklik dongusu — aviationweather.gov 30dk'da bir guncellenir
# 2026-08-19 kullanici karari: 1800 -> 600 (10 dakika). Peak kilitlendiginde
# piyasa fiyati dakikalar icinde 1.00'a cekiyor; 30 dk poll tespiti cok
# geciktiriyordu. METAR yayinlari ~30 dk'da bir olsa da aktar penceresi
# (yeni max) daha erken yakalanir.
_METAR_POLL_INTERVAL = 600  # 10 dakika


def _get_price_poll_interval(state, now: datetime) -> int:
    """Price poller interval karari (saf fonksiyon, test edilebilir).

    2 gun sonrasi bahisler acildiysa 20 dk boyunca her dakika fiyat cek
    (state.fast_price_until), sonra tekrar 5 dk'ya don.
    """
    return _FAST_PRICE_INTERVAL if state.fast_price_until and now < state.fast_price_until else _PRICE_POLL_INTERVAL


def _get_market_count() -> int:
    with get_session() as db:
        return db.query(WeatherMarket).filter(WeatherMarket.status == "open").count()


def _get_open_target_dates() -> set:
    """Acik marketlerin hedef TARIH (takvim gunu) kumesi — sadece BUGUN ve sonrasi.

    2-gun-sonrasi taramasi TARIH uzerinden yapilir: scan loop, acik
    marketlerin en guncel tarihinin ilerleyip ilerlemedigini takip eder.
    Orn. acik tarihler 18-19-20/7 iken 21/7 belirirse (gece yarisindan
    saatler sonra bile) fiyat poller'i 1 dakikaya alinir. Mevcut acik
    tarih degismezse (hala 18-19-20/7) 5 dk'da kalinir.

    GECMIS tarihler (bugun oncesi) DAHIL EDILMEZ: settlement pending olan
    eski gun marketleri hala open gorunebilir ama "yeni tarih" sayilmamali
    (2026-08-12: +['2026-08-10'] yanlis pozitif FAST mode tetikliyordu).
    """
    today = datetime.now(timezone.utc).replace(tzinfo=None).date()
    dates: set = set()
    with get_session() as db:
        for row in db.query(WeatherMarket.target_date).filter(WeatherMarket.status == "open").all():
            td = row[0]
            if td is not None and td.date() >= today:
                dates.add(td.date())
    return dates


def _get_open_market_count_for_date(target_day: date) -> int:
    """Belirli bir takvim gununde acik olan market sayisi (log/tetikleme icin)."""
    with get_session() as db:
        lo = datetime(target_day.year, target_day.month, target_day.day, 0, 0, 0)
        hi = lo + timedelta(days=1)
        return (
            db.query(WeatherMarket.id)
            .filter(
                WeatherMarket.status == "open",
                WeatherMarket.target_date >= lo,
                WeatherMarket.target_date < hi,
            )
            .count()
        )


def _next_two_day_target(last_date: date | None, open_dates: set) -> tuple:
    """2-gun-sonrasi tetikleme karari (saf fonksiyon, test edilebilir).

    Acik marketlerin en guncel tarihi `last_date`'ten ileri tasinmissa
    (yeni bir tarih belirdiginde) (yeni_tarih, True) doner — tetikle.
    Ayni tarihte kaliniyorsa (yeni_tarih, False): zaten tetiklenmis,
    tekrar tetikleme (yalnizca 1 kez). Acik market yoksa (None, False).
    """
    if not open_dates:
        return None, False
    max_date = max(open_dates)
    if last_date is None or max_date > last_date:
        return max_date, True
    return max_date, False


def _is_midnight_window(now: datetime) -> bool:
    """Yeni gun marketleri acilis penceresi: 00:00 - 13:00 UTC.

    Snapshot verisi (2026-08-11 analiz): ilk market acilislari 04:00-12:30
    UTC arasina yayiliyor (sabit bir gece yarisi acilisi yok). Kullanici
    karari: 0-13 arasi hizli tarama.
    """
    from config.settings import bot_config

    window_hours = bot_config.midnight_scan_window
    return 0 <= now.hour < window_hours


def _probe_new_target_date(last_date: date | None) -> tuple[date | None, bool]:
    """Polymarket Gamma'dan HAFIF tek sorgu ile DB'deki max acik tarihten ileri
    bir tarih var mi diye bakar (tam cekis DEGIL, ~5 kayitlik probe).

    Yeni tarih bulunursa (new_date, True) doner; bulunamazsa (None, False).
    Bu, 0-13 UTC acilis penceresinde her ~1 sn'de cagrilir — fiyat henuz
    dusukken (acilis aninda) yeni gunun marketlerini yakalamak icin.
    """
    from config.settings import bot_config

    try:
        from scrapers.async_client import AsyncHttpClient as _ProbeClient

        client = _ProbeClient()
        host = bot_config.polymarket.gamma_url.split("//")[-1].split("/")[0]
        data = client.fetch_one_blocking(
            f"{bot_config.polymarket.gamma_url}/public-search",
            params={"q": "highest temperature", "limit_per_type": 5, "order": "endDate desc"},
            host=host,
        )
    except Exception as e:  # noqa: BLE001 - probe asla loop'u oldurmesin
        logger.warning("Probe new-date failed: %s", e)
        return None, False
    if not data:
        return None, False

    # En yeni event tarihlerini topla (title/endDate), DB'deki max ile karsilastir
    try:
        from datetime import datetime as _dt

        events = data.get("events", []) or []
        for ev in events:
            raw_end = ev.get("end_date_iso") or ev.get("endDate")
            title = ev.get("title", "")
            if not raw_end:
                continue
            try:
                end_dt = _dt.fromisoformat(str(raw_end).replace("Z", "+00:00"))
            except ValueError:
                end_dt = None
            if end_dt is None:
                continue
            end_day = end_dt.date()
            if last_date is not None and end_day > last_date:
                logger.info("Probe: yeni tarih bulundu %s (title=%s)", end_day, title[:60])
                return end_day, True
    except Exception as e:  # noqa: BLE001
        logger.warning("Probe parse failed: %s", e)
    return None, False


def _get_scan_interval(now: datetime, fast_mode_until: datetime | None) -> int:
    if fast_mode_until and now < fast_mode_until:
        return _FAST_SCAN_INTERVAL
    # Forecast Latency Arbitrage: scan faster during model run data windows
    from utils.model_run_detector import get_model_run_fast_interval

    model_interval = get_model_run_fast_interval(now)
    if model_interval is not None:
        return model_interval
    from config.settings import bot_config

    if _is_midnight_window(now):
        return bot_config.midnight_scan_interval
    return _NORMAL_SCAN_INTERVAL


async def price_poller_loop(state):
    """Polymarket fiyat poll dongusu — her 5 dakikada bir.

    run_fetch_markets ile Polymarket fiyatlarini ceker (WeatherMarket
     cache'i tazelenir) ve run_update_prices ile acik betlerin
     current_price + unrealized_pnl degerlerini gunceller.
     Boylece UI ve PnL tarama dongusunden bagimsiz olarak canli kalir.
    """
    from jobs.scheduler import (
        run_fetch_markets,
        run_refresh_open_prices,
        run_update_prices,
    )

    logger.info("Price poller loop basladi (interval=%ds)", _PRICE_POLL_INTERVAL)
    while state.is_running:
        # 2026-10-11: adimlar bagimsiz butce alir. Onceki yapida yavaslayan
        # run_fetch_markets (proxy stall -> 60sn timeout) refresh+update'i de
        # olduruyor, DB fiyatlari ve bet current_price saatlerce donuyordu.
        # run_update_prices saf DB isidir, her kosulda calismalidir.
        try:
            await asyncio.wait_for(asyncio.to_thread(run_fetch_markets), timeout=_MARKET_FETCH_TIMEOUT)
        except asyncio.CancelledError:
            logger.info("Price poller cancelled")
            break
        except asyncio.TimeoutError:
            logger.error("Price poll fetch timed out - refresh/update devam ediyor")
        except Exception as e:
            logger.error("Price poll fetch error: %s - refresh/update devam ediyor", e)
        if not state.is_running:
            break
        try:
            # Refresh prices for markets we still hold (public-search stops
            # returning ended markets, so their stored price freezes). This
            # keeps the dashboard / PnL live through resolution.
            await asyncio.wait_for(asyncio.to_thread(run_refresh_open_prices), timeout=_FETCH_TIMEOUT)
        except asyncio.CancelledError:
            logger.info("Price poller cancelled")
            break
        except asyncio.TimeoutError:
            logger.error("Price poll refresh timed out - update devam ediyor")
        except Exception as e:
            logger.error("Price poll refresh error: %s - update devam ediyor", e)
        if not state.is_running:
            break
        try:
            await asyncio.wait_for(asyncio.to_thread(run_update_prices), timeout=_FETCH_TIMEOUT)
            state.last_price_update = datetime.now(timezone.utc).replace(tzinfo=None)
        except asyncio.CancelledError:
            logger.info("Price poller cancelled")
            break
        except asyncio.TimeoutError:
            logger.error("Price poll update timed out - retry in 60s")
            await asyncio.sleep(60)
            continue
        except Exception as e:
            logger.error("Price poll update error: %s - retry in 60s", e)
            await asyncio.sleep(60)
            continue
        # 2 gun sonrasi bahisler acildiysa 20 dk boyunca her dakika fiyat
        # cek (state.fast_price_until), sonra tekrar 5 dk'ya don.
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        interval = _get_price_poll_interval(state, now)
        await asyncio.sleep(interval)
    logger.info("Price poller loop exited (is_running=%s)", state.is_running)


async def metar_loop(state):
    """METAR canli sicaklik dongusu — her 30dk'da bir.

    Aviationweather.gov (NOAA, bedava) istasyon sicakligini 30dk'da bir
    gunceller. Bu dongu her 30dk'da bir acik marketlerin METAR'ini ceker;
    sicaklik max'a cikip 2 kez arka arkaya dustuyse zirve kilitlenir ve
    o sehrin kazanan bucket'ina TEK ESIK YES bet acilir.

    Kullanici karari (2026-08-14): "acik bet sehirleri listesini al, gun
    icinde metardan takip et, sicaklik dustugunu teyit ettiginde beti
    yapistir. %100 tutturmamiz onemli degil, tek esik olacagi icin kayip
    cok olmayacaktir."
    """
    from jobs.metar_peak import run_metar_peak_bets

    logger.info("METAR loop basladi (interval=%ds)", _METAR_POLL_INTERVAL)
    while state.is_running:
        try:
            # 2026-08-19: timeout 60s -> 900s. Run gercekte dakikalar suruyor
            # (24 saat arsiv toplayici + aksam aviationweather yavasligi); 60s
            # asilinca thread arka planda yasamaya devam edip loop her 5 dk'da
            # YENI run baslatiyordu -> cakisan paralel run'lar, fazla event.
            await asyncio.wait_for(asyncio.to_thread(run_metar_peak_bets), timeout=900)
        except asyncio.CancelledError:
            logger.info("METAR loop cancelled")
            break
        except asyncio.TimeoutError:
            logger.error("METAR poll timed out — retry in 5min")
            await asyncio.sleep(300)
        except Exception as e:
            logger.error("METAR loop error: %s — retry in 5min", e)
            await asyncio.sleep(300)
        else:
            await asyncio.sleep(_METAR_POLL_INTERVAL)
    logger.info("METAR loop exited (is_running=%s)", state.is_running)


async def scan_and_bet_loop(state):
    """Scan loop — akilli tarama ile.

    TEK try/except ile tum while body'si korunuyor.
    Hata durumunda loop cokmez, 60sn recovery ile devam eder.
    """
    from jobs.scheduler import (
        run_cycle,
        run_fetch_markets,
        run_fetch_weather,
        run_parse_markets,
    )
    from config.settings import bot_config

    last_day = None
    last_open_dates: set = set()
    fast_mode_until = None
    last_weather_fetch = None  # Son weather fetch zamani
    last_two_day_date = None  # En son tetiklenen 2-gun (yeni tarih) acik market tarihi
    model_run_fast_until: datetime | None = None  # Model run fast mode end time
    poly_verify_counter = 0  # 2 saatte bir DB vs Polymarket kontrolu
    _POLY_VERIFY_INTERVAL = 24  # 5 dk dongu × 24 = 120 dk (2 saat)
    spread_retry_counter = 0  # Yeni acilan marketleri yakalamak icin periyodik spread retry
    _SPREAD_RETRY_INTERVAL = 12  # her 12 dongu (~60 dk) bir

    try:
        last_open_dates = _get_open_target_dates()
        logger.info("Initial open target dates: %d", len(last_open_dates))
        last_two_day_date = max(last_open_dates, default=None)
    except Exception as e:
        logger.warning("Could not get initial market state: %s", e)

    while state.is_running:
        try:  # ← TEK TRY — her sey iceride
            state.last_scan = datetime.now(timezone.utc).replace(tzinfo=None)
            scan_start = datetime.now(timezone.utc)

            now = datetime.now(timezone.utc).replace(tzinfo=None)
            today = now.date()
            is_new_day = last_day is not None and today != last_day
            last_day = today

            if is_new_day:
                logger.info("Midnight detected — running immediate scan")
                # UI dogrulama: Polymarket'teki yeni gun marketlerini DB ile kiyasla
                if _verify_ui:
                    try:
                        _verify_ui()
                    except Exception as e:
                        logger.warning("UI dogrulama hatasi (yeni gun): %s", e)

            # STEP 1: Fetch markets (Polymarket).
            # 0-13 UTC acilis penceresinde HER dongude tam cekis (100+ sorgu)
            # rate limit'i patlatir. Bu yuzden pencere icinde ONCE hafif probe
            # (tek sorgu) ile yeni tarih var mi bakilir; yeni tarih VARSA tam
            # cekis + spread yapilir, YOKSA cekis atlanir (loop 1 sn'de doner).
            # Pencere disinda (13:00+) normal 5 dk tarama (her dongude cekis).
            # Ag hatasi cycle'i DURDURMASIN.
            now_fetch = datetime.now(timezone.utc).replace(tzinfo=None)
            _probe_target = None
            if _is_midnight_window(now_fetch):
                try:
                    _probe_target, _trigger = await asyncio.wait_for(
                        asyncio.to_thread(_probe_new_target_date, last_two_day_date), timeout=10
                    )
                except asyncio.TimeoutError:
                    _probe_target = None
                except Exception as e:
                    logger.warning("Probe new-date error: %s", e)
                    _probe_target = None
            if _probe_target is not None:
                try:
                    await asyncio.wait_for(asyncio.to_thread(run_fetch_markets), timeout=_MARKET_FETCH_TIMEOUT)
                except asyncio.TimeoutError:
                    logger.error("Fetch markets timed out (%ds)", _MARKET_FETCH_TIMEOUT)
                except Exception as e:
                    logger.error("Fetch markets failed (%s)", e)
            elif not _is_midnight_window(now_fetch):
                try:
                    await asyncio.wait_for(asyncio.to_thread(run_fetch_markets), timeout=_MARKET_FETCH_TIMEOUT)
                except asyncio.TimeoutError:
                    logger.error("Fetch markets timed out (%ds) — continuing with stale data", _MARKET_FETCH_TIMEOUT)
                except Exception as e:
                    logger.error("Fetch markets failed (%s) — continuing with stale data", e)

            # STEP 2: Parse — her dongu (cache'lenmis meteo verisiyle).
            # 0-13 penceresinde probe yeni tarih bulamadiysa parse'a gerek yok
            # (veri degismedi); 1 sn'lik hizli donguyu bloklamamak icin atlanir.
            if not (_is_midnight_window(now_fetch) and _probe_target is None):
                try:
                    await asyncio.wait_for(asyncio.to_thread(run_parse_markets), timeout=_FETCH_TIMEOUT)
                except Exception as e:
                    logger.error("Parse step error: %s", e)

            # STEP 3: Run cycle (analyze -> place bets). Meteo cekimini BEKLEMEDEN
            # hemen cache'den acilir. Boylece bahisler Polymarket verisinin
            # tazelendigi 5 dk temposunda acilir; meteo saatte 1 kez yenilenir
            # ve bahis acilimini bloklamaz.
            #
            # Ana mod (spread): edge tabanli run_cycle cagirilmaz — bet acma
            # isi spread_placer'da (2-gun-sonrasi tarih acildiginda) yapilir.
            # Edge modu (eski davranis) BETTING_STRATEGY=edge ile korunur.
            strategy = getattr(bot_config.strategy, "betting_strategy", "edge")
            if strategy != "spread":
                await asyncio.wait_for(asyncio.to_thread(run_cycle), timeout=_CYCLE_TIMEOUT)

            # STEP 4: Meteo tazeleme — SADECE saatte 1 kez ve bahis acilimindan
            # SONRA (bet opening'i bloklamaz). Onceki saatlik veri zaten cache'te,
            # dolayisiyla meteo kaydi cekmekle vakit kaybedilmez.
            now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
            should_fetch_weather = (
                last_weather_fetch is None or (now_utc - last_weather_fetch).total_seconds() >= _WEATHER_FETCH_INTERVAL
            )
            if should_fetch_weather:
                try:
                    weather_res = await asyncio.wait_for(asyncio.to_thread(run_fetch_weather), timeout=_FETCH_TIMEOUT)
                    last_weather_fetch = datetime.now(timezone.utc).replace(tzinfo=None)
                    logger.info("Weather fetch complete: %s", weather_res)
                except Exception as e:
                    # Don't advance last_weather_fetch — retry next cycle so a
                    # transient failure can't silently starve markets of weather.
                    logger.error("Weather fetch FAILED: %s — will retry next cycle", e, exc_info=e)

            # Forecast Latency Arbitrage: detect model run windows & fast scan
            try:
                from utils.model_run_detector import (
                    is_in_model_run_window,
                    log_model_run_status,
                    MODEL_RUN_FAST_WINDOW,
                )

                now_utc_arb = datetime.now(timezone.utc).replace(tzinfo=None)
                if is_in_model_run_window(now_utc_arb):
                    # Activate fast mode for model run window
                    if model_run_fast_until is None or now_utc_arb >= model_run_fast_until:
                        model_run_fast_until = now_utc_arb + timedelta(seconds=MODEL_RUN_FAST_WINDOW)
                        log_model_run_status(now_utc_arb)
                        logger.info(
                            "MODEL RUN WINDOW — FAST MODE for %d min",
                            MODEL_RUN_FAST_WINDOW // 60,
                        )
                else:
                    model_run_fast_until = None
            except Exception as e:
                logger.debug("Model run detection error: %s", e)

            # Yeni market algilama (scan hizli modu icin).
            # GUN BAZLI (kullanici tespiti 2026-08-11): market SAYISI degil,
            # acik TARIH kumesinde yeni bir gunun belirmesi tetikler. Gun
            # dongusunde bugunun marketleri kapanir, 2-gun-sonrasi acilir —
            # toplam sayi YAKLASIK AYNI kalir, sayi artisi YANLIS sinyaldir.
            # Dogru sinyal: acik tarih kumesine yeni bir takvim gunu eklenmesi.
            try:
                current_dates = _get_open_target_dates()
                new_dates = current_dates - last_open_dates
                if new_dates:
                    fast_mode_until = (datetime.now(timezone.utc) + timedelta(minutes=_FAST_MODE_MINUTES)).replace(
                        tzinfo=None
                    )
                    logger.info(
                        "NEW MARKET DATES DETECTED: +%s (total dates: %d) — FAST MODE for %d min",
                        sorted(d.isoformat() for d in new_dates),
                        len(current_dates),
                        _FAST_MODE_MINUTES,
                    )
                last_open_dates = current_dates
            except Exception as e:
                logger.warning("Open-date check failed: %s", e)

            # 2 gun sonrasi (yeni tarih) marketler 'acilir acilmaz' fiyat poller'ini
            # 30 dk boyunca her dakika calistir. TARIH uzerinden: acik marketlerin
            # en guncel tarihi ilerlediginde (orn. 20/7 -> 21/7) tetiklenir, yalnizca
            # 1 kez (gece yarisindan saatler sonra bile). Mevcut acik tarih degismezse
            # (hala 18-19-20/7) 5 dk'da kalir.
            try:
                open_dates = _get_open_target_dates()
                new_date, trigger = _next_two_day_target(last_two_day_date, open_dates)
                if trigger:
                    new_count = _get_open_market_count_for_date(new_date)
                    # ── Ana mod: spread stratejisi (BETTING_STRATEGY=spread) ──
                    # Yeni 2-gun-sonrasi tarih acildi -> en son meteo tahmini
                    # etrafinda +/- radius dereceye YES bet ac (ilk snapshot fiyati).
                    # Edge modunda (eski davranis) sadece FAST price poller aktif.
                    strategy = getattr(bot_config.strategy, "betting_strategy", "edge")
                    spread_enabled = bool(getattr(bot_config.strategy, "spread_enabled", True))
                    if strategy == "spread" and spread_enabled:
                        try:
                            from executor.spread_placer import place_spread_bets

                            res = await asyncio.wait_for(
                                asyncio.to_thread(place_spread_bets, new_date),
                                timeout=_CYCLE_TIMEOUT,
                            )
                            logger.info(
                                "SPREAD strategy: %s date opened -> %s",
                                new_date.isoformat(),
                                res,
                            )
                        except Exception as e:
                            logger.error("Spread placement failed for %s: %s", new_date.isoformat(), e)
                    else:
                        state.fast_price_until = (
                            datetime.now(timezone.utc) + timedelta(seconds=_FAST_PRICE_WINDOW)
                        ).replace(tzinfo=None)
                        logger.info(
                            "2-day-ahead date %s opened (%d markets) — price poller FAST (1min) for %d min",
                            new_date.isoformat(),
                            new_count,
                            _FAST_PRICE_WINDOW // 60,
                        )
                    last_two_day_date = new_date
                    # UI dogrulama: yeni tarih icin Polymarket marketlerini kontrol et
                    if _verify_ui:
                        try:
                            _verify_ui()
                        except Exception as e:
                            logger.warning("UI dogrulama hatasi (tarih=%s): %s", new_date.isoformat(), e)
                elif new_date is not None:
                    last_two_day_date = new_date
            except Exception as e:
                logger.warning("2-day-ahead detection failed: %s", e)

            # PERIYODIK SPREAD RETRY (2026-08-11 kullanici istegi):
            # Polymarket marketleri tek seferde degil, zamana yayilarak acilir.
            # Yeni tarih tetiklemesi SADECE ilk acilista calisir; sonradan acilan
            # esikler (orn. Ankara 32C "NEW") hic yakalanmazdi. Bu yuzden spread
            # modunda her ~12 dongu (60 dk) bir, en yeni acik tarih icin
            # place_spread_bets yeniden cagrilir. Dup kontrolu oldugu icin
            # mevcut betler tekrar acilmaz; sadece eksik esikler tamamlanir.
            spread_retry_counter += 1
            if spread_retry_counter >= _SPREAD_RETRY_INTERVAL:
                spread_retry_counter = 0
                strategy = getattr(bot_config.strategy, "betting_strategy", "edge")
                spread_enabled = bool(getattr(bot_config.strategy, "spread_enabled", True))
                if strategy == "spread" and spread_enabled:
                    try:
                        from executor.spread_placer import place_spread_bets

                        retry_dates = _get_open_target_dates()
                        if retry_dates:
                            retry_target = max(retry_dates)
                            res = await asyncio.wait_for(
                                asyncio.to_thread(place_spread_bets, retry_target),
                                timeout=_CYCLE_TIMEOUT,
                            )
                            logger.info("SPREAD periodic retry %s -> %s", retry_target.isoformat(), res)
                    except Exception as e:
                        logger.error("SPREAD periodic retry failed: %s", e)

            # DB vs Polymarket karsilastirma: 2 saatte bir
            poly_verify_counter += 1
            if poly_verify_counter >= _POLY_VERIFY_INTERVAL and _verify_poly:
                poly_verify_counter = 0
                try:
                    report = await asyncio.wait_for(asyncio.to_thread(_verify_poly), timeout=120)
                    if report:
                        logger.warning("DB vs Polymarket uyumsuzluk:\n%s", report)
                    else:
                        logger.info("DB vs Polymarket: tum bet'ler eslesiyor")
                except Exception as e:
                    logger.warning("DB vs Polymarket kontrol hatasi: %s", e)

            # Scan duration log
            scan_duration = (datetime.now(timezone.utc) - scan_start).total_seconds()
            now = datetime.now(timezone.utc).replace(tzinfo=None)
            interval = _get_scan_interval(now, fast_mode_until)
            # Also check model run fast mode
            if model_run_fast_until and now < model_run_fast_until:
                interval = min(interval, _FAST_SCAN_INTERVAL)
            mode = (
                "FAST"
                if (fast_mode_until and now < fast_mode_until) or (model_run_fast_until and now < model_run_fast_until)
                else "NORMAL"
            )
            logger.info("Scan completed in %.1fs [%s mode], next in %ds", scan_duration, mode, interval)

            await asyncio.sleep(interval)

        except asyncio.CancelledError:
            logger.info("Scan loop cancelled — shutting down")
            break
        except asyncio.TimeoutError:
            logger.error("Scan step timed out — retry in 60s")
            await asyncio.sleep(60)
        except Exception as e:
            logger.error("Scan error: %s — retry in 60s", e, exc_info=True)
            await asyncio.sleep(60)

    logger.info("Scan loop exited (is_running=%s)", state.is_running)


async def settlement_loop(state):
    """Settlement loop + scan loop watchdog.

    Scan loop 30dk+ suredir calismiyorsa log yaziyor.
    1 saati askin suredir calismiyorsa bot'u durduruyor.
    """
    from jobs.scheduler import run_settle

    last_cleanup_date = None
    scan_healthy = True

    while state.is_running:
        try:
            # ── Watchdog: scan loop saglik kontrolu ──
            now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
            if state.last_scan:
                elapsed = (now_utc - state.last_scan).total_seconds()
                if elapsed > _WATCHDOG_DEAD:
                    if scan_healthy:
                        logger.error(
                            "SCAN LOOP WATCHDOG: No scan for %.1f minutes! last_scan=%s", elapsed / 60, state.last_scan
                        )
                        scan_healthy = False
                    # 1 saatten fazlaysa bot'u durdur
                    if elapsed > _WATCHDOG_RESTART:
                        logger.critical("SCAN LOOP DEAD for >%.0f min — stopping bot for restart", elapsed / 60)
                        # Process'i GERCEKTEN sonlandir: sadece state.is_running=False yapmak
                        # loop'lari kapatir ama process ayakta kalir (port tutulur, servis
                        # "Running" gorunur) ve restart HIC gerceklesmez. Windows servisi
                        # FAILURE_ACTIONS RESTART (5s/10s/30s) ile cikan process'i otomatik
                        # yeniden baslatir — bu yuzden hard exit sart.
                        logging.shutdown()
                        os._exit(1)
                elif elapsed > _WATCHDOG_WARNING:
                    logger.warning("SCAN LOOP WATCHDOG: Last scan %.1f min ago (warning)", elapsed / 60)
                else:
                    if not scan_healthy:
                        logger.info("Scan loop recovered — healthy again")
                    scan_healthy = True
            else:
                if scan_healthy:
                    logger.warning("SCAN LOOP WATCHDOG: last_scan is None (never ran?)")
                    scan_healthy = False

            # ── Normal settlement islemi ──
            await asyncio.to_thread(run_settle)

            today = datetime.now(timezone.utc).date()
            if last_cleanup_date != today:
                from database.db_cleanup import auto_cleanup

                await asyncio.to_thread(auto_cleanup, hot_days=10, cold_days=120)
                last_cleanup_date = today

            await _run_daily_maintenance()

        except asyncio.CancelledError:
            logger.info("Settlement loop cancelled")
            break
        except Exception as e:
            logger.error("Settle error: %s", e, exc_info=True)

        await asyncio.sleep(state.config.SETTLEMENT_INTERVAL)

    logger.info("Settlement loop exited (is_running=%s)", state.is_running)


_SNAPSHOT_INTERVAL = 1800  # 30 dakika — first-peak analizi icin daha yuksek cokozunurluk


async def snapshot_loop(state):
    """30 dakikada bir bet snapshot dongusu — giris zamani analizi icin."""
    from jobs.snapshot_job import take_market_snapshots, cleanup_old_snapshots

    last_cleanup_date = None
    logger.info("Snapshot loop started")

    while state.is_running:
        try:
            saved = await asyncio.to_thread(take_market_snapshots)
            logger.info("Snapshot loop: %d snapshots saved", saved)

            today = datetime.now(timezone.utc).date()
            if last_cleanup_date != today:
                await asyncio.to_thread(cleanup_old_snapshots, days=365)
                last_cleanup_date = today

        except asyncio.CancelledError:
            logger.info("Snapshot loop cancelled")
            break
        except Exception as e:
            logger.error("Snapshot error: %s", e, exc_info=True)

        await asyncio.sleep(_SNAPSHOT_INTERVAL)

    logger.info("Snapshot loop exited (is_running=%s)", state.is_running)


async def _run_daily_maintenance() -> None:
    """Daily self-evolution + verified DB backup, at most once per UTC day.

    Both jobs use a persisted marker so restarts don't double-run them.
    """
    from jobs.evolution_job import run_evolution_cycle, should_run
    from jobs.backup_job import run_backup_once

    if should_run():
        await asyncio.to_thread(run_evolution_cycle)

    # ── HEAT tahmin motoru (2026-10-27, S15) ─────────────────────────────
    # Tek sema / tek surec: HEAT tahminleri artik Junbo'nun kendi gunluk
    # bakiminda tuketilir. Once bu job HICBIR yerden cagrilmiyordu (olu kod)
    # ve depo semasi koptugu icin weather_forecasts'a tek satir bile
    # yazilmamisti. Hata izole edilir: HEAT cokse bile bakim devam eder.
    try:
        from jobs.heat_mos_job import maybe_run as run_heat_mos

        heat_result = await asyncio.to_thread(run_heat_mos)
        if heat_result:
            logger.info("HEAT tahmin guncellemesi: %s", heat_result)
    except Exception as e:
        logger.error("HEAT tahmin guncellemesi basarisiz: %s", e)

    # ── Pre-flight safety check (logs warnings if strategy params unsafe) ─

    try:
        await asyncio.to_thread(run_backup_once)
    except Exception as e:
        logger.error("Scheduled backup failed: %s", e)


def _clob_rest_poll_once() -> None:
    """CLOB REST yedegi: WebSocket ulasilamayinca acik marketlerin fiyatlarini
    REST GET /book ile ceker ve orderbook.db'ye arsivler.

    2026-08-17: ws-subscriptions-clob geo-block + WARP SOCKS WS desteklemiyor
    -> WS akisi kullanilamaz. Fiyat bilgisi REST /book (proxy ile calisir)
    uzerinden toplanir; bot fiyatlari zaten run_fetch_markets (Gamma) ile
    5dk'da bir guncelliyor. Bu yedek SADECE orderbook gecmisini besler.
    """
    from concurrent.futures import ThreadPoolExecutor

    import requests

    from config.settings import bot_config
    from utils.orderbook_metrics import parse_orderbook

    proxies = bot_config.polymarket.get_proxies()
    try:
        # 2026-11-18 fix: ORM nesneleri get_session() commit'inde expire olur
        # (expire_on_commit=True). Session kapandiktan sonra m.raw_data okumak
        # DetachedInstanceError atiyor, _fetch bunu yutup None donuyordu ->
        # REST yedegi HIC HTTP istegi atmadi, arsive tek satir yazmadi
        # (token_id='0' satiri 0). Kolon sorgusu + duz kopya session'dan bagimsizdir.
        from types import SimpleNamespace

        with get_session() as s:
            rows = (
                s.query(
                    WeatherMarket.id,
                    WeatherMarket.raw_data,
                    WeatherMarket.city,
                    WeatherMarket.metric,
                    WeatherMarket.target_date,
                    WeatherMarket.threshold,
                )
                .filter(WeatherMarket.status == "open")
                .all()
            )
        markets = [
            SimpleNamespace(id=r[0], raw_data=r[1], city=r[2], metric=r[3], target_date=r[4], threshold=r[5])
            for r in rows
        ]
        if not markets:
            return
        # 2026-08-17 HIZ FIXI: ~1900 market SEQUENTIAL 15s timeout -> en kotu
        # ~8 saat (poll 300s'de bir calisiyor, blok ediyordu). ThreadPoolExecutor
        # ile paralel fetch (requests thread-safe), arsiv ana thread'de yapilir
        # (orderbook.db delete-journal, paralel yazar kilit cikarir).
        _MAX_WORKERS = 16

        def _fetch(m):
            try:
                tok = _yes_token(m.raw_data)
                if not tok:
                    return None
                r = requests.get(
                    f"https://clob.polymarket.com/book?token_id={tok}",
                    timeout=15,
                    proxies=proxies,
                )
                if r.status_code != 200:
                    return None
                kitap = parse_orderbook(r.json())
                if kitap["best_ask"] is None:
                    return None
                return kitap
            except Exception:
                return None

        fetched = []
        with ThreadPoolExecutor(max_workers=_MAX_WORKERS) as ex:
            for m, kitap in zip(markets, ex.map(_fetch, markets)):
                if kitap is None:
                    continue
                # 2026-12-15: tam defter ozeti arsive gider (alis, derinlik, seviye sayilari). Onceden
                # yalniz ask yaziliyordu; 2026-11-18'den beri canli tablodaki arsiv satirlarinda alis bostu.
                fetched.append((m, float(kitap["best_ask"]), kitap))
        updates = [(str(m.id), ask) for m, ask, _kitap in fetched]
        # 2026-11-18: arsiv tek baglanti + tek transaction. Eskiden market basina
        # ayri baglanti/commit vardi; collector kilidinde her biri 5 sn bekliyordu.
        saved = _archive_clob_prices(fetched)
        logger.info("CLOB REST poll: %d/%d market fiyati alindi, %d arsivlendi", len(fetched), len(markets), saved)
        # 2026-08-18 audit fix (ag #9): REST yedegi SADECE orderbook arsivliyor,
        # weather_markets.yes_price'i guncellemiyordu -> WS kesintisinde bet giris
        # fiyati 5dk'lik Gamma poll'una kadar BAYAT kaliyordu (fantom fiyat riski).
        # CLOB canli kottan gelen fiyatlar birlikte yes_price/no_price'a yazilir.
        if updates:
            try:
                with get_session() as s:
                    for mid, ask in updates:
                        s.query(WeatherMarket).filter(WeatherMarket.id == mid).update(
                            {
                                WeatherMarket.yes_price: float(ask),
                                WeatherMarket.no_price: max(0.0, min(1.0, 1.0 - float(ask))),
                                WeatherMarket.last_updated: datetime.now(timezone.utc).replace(tzinfo=None),
                            },
                            synchronize_session=False,
                        )
                    s.commit()
            except Exception as exc:  # noqa: BLE001
                logger.warning("CLOB REST poll yes_price guncelleme hatasi: %s", exc)
    except Exception as exc:  # noqa: BLE001
        logger.warning("CLOB REST poll hatasi: %s", exc)


def _archive_clob_price(wm, price: float) -> None:
    """Tek fiyati orderbook.db'ye best_ask olarak arsivler (tek kayitlik sarmalayici, best-effort).

    2026-12-22'den beri WS yolu da toplu `_archive_clob_prices` kullanir (`_ws_fiyat_yaz`);
    bu sarmalayici geriye donuk uyum ve testler icin durur.
    """
    _archive_clob_prices([(wm, price)])


def _archive_clob_prices(items) -> int:
    """(wm, price[, kitap]) kayitlarini orderbook.db'ye TEK baglanti + TEK transaction ile yazar.

    wm: id/city/metric/target_date/threshold tasiyan herhangi bir nesne (ORM
    nesnesi degil, duz kopya onerilir). kitap: `utils.orderbook_metrics.parse_orderbook`
    ozeti (REST yedeginin tam defteri; alis, derinlik, seviye sayilari da yazilir). Kitap
    yoksa yalniz best_ask yazilir; WS olaylarinin ozeti yalniz en iyi alis/satis/aralik tasir
    (derinlik ve seviye NULL = bilinmiyor). token_id '0' = bot arsivi satiri
    (collector satirlarindan ayirt etmek icin). Best-effort: hata WARNING olarak loglanir,
    fiyat guncellemesini bloklamaz. Yazilan satir sayisini doner.
    """
    import sqlite3

    now_iso = datetime.now(timezone.utc).isoformat()
    rows = []
    for item in items:
        try:
            wm, price = item[0], item[1]
            kitap = item[2] if len(item) > 2 and item[2] else {}
            td = getattr(wm, "target_date", None)
            rows.append(
                (
                    str(wm.id),
                    "0",
                    getattr(wm, "city", None),
                    getattr(wm, "metric", None),
                    str(td) if td is not None else None,
                    getattr(wm, "threshold", None),
                    float(price),
                    kitap.get("best_bid"),
                    kitap.get("bid_depth_usd"),
                    kitap.get("ask_depth_usd"),
                    kitap.get("spread"),
                    kitap.get("num_bid_levels"),
                    kitap.get("num_ask_levels"),
                    now_iso,
                )
            )
        except (TypeError, ValueError, AttributeError, IndexError):
            continue
    if not rows:
        return 0
    try:
        # 2026-11-18 fix: repo data/orderbook.db hardcoded idi (0 byte) ->
        # CLOB arsivi canli DB'ye hic yazmiyordu. Tek kaynak: get_data_dir().
        from utils.db_paths import get_data_dir

        ob_path = os.path.join(get_data_dir(), "orderbook.db")
        conn = sqlite3.connect(ob_path, timeout=10)
        try:
            # threshold kolonu varsa ekle (eski tablolar icin)
            cols = [r[1] for r in conn.execute("PRAGMA table_info(orderbook_snapshots)")]
            if "threshold" not in cols:
                conn.execute("ALTER TABLE orderbook_snapshots ADD COLUMN threshold REAL")
            conn.executemany(
                "INSERT INTO orderbook_snapshots "
                "(market_id, token_id, city, metric, target_date, threshold, best_ask, best_bid, bid_depth_usd, "
                "ask_depth_usd, spread, num_bid_levels, num_ask_levels, snapshot_time, created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?, datetime('now'))",
                rows,
            )
            conn.commit()
        finally:
            conn.close()
        return len(rows)
    except Exception as exc:  # noqa: BLE001
        logger.warning("CLOB arsiv hatasi (%d satir): %s", len(rows), exc)
        return 0


# 2026-12-22 (kullanici "Evet, duzelt"): WS yolu Polymarket belgesine gore duzeltildi
# (docs.polymarket.com/market-data/realtime-data). Abonelik CLOB token (`asset_id`) ile, olaylar
# `asset_id` ile eslenir; REST yedegi WS bagliyken de calisir (bagli ama sessiz WS fiyati dondurmasin).
_CLOB_REST_ARALIK_SN = 300.0  # REST yedegi (tam defter) araligi
_CLOB_WS_YAZ_SN = 5.0  # WS fiyat + arsiv toplu yazim araligi
_CLOB_WS_YENILE_SN = 1800.0  # abonelik listesini tazelemek icin yeniden baglanma
_CLOB_WS_HATA_SN = 30.0  # basarisiz WS denemesinden sonra bekleme
_CLOB_WS_BEKLE_SN = 1800.0  # ust uste 3 basarisizliktan sonra WS'yi yeniden deneme


def _yes_token(raw_data) -> str | None:
    """Gamma `raw_data`'sindaki `clobTokenIds`'in ilki: YES token (CLOB `asset_id`)."""
    if not raw_data:
        return None
    try:
        import json as _json

        d = _json.loads(raw_data) if isinstance(raw_data, str) else raw_data
        toks = d.get("clobTokenIds")
        if isinstance(toks, str):
            toks = _json.loads(toks)
        if isinstance(toks, list) and toks and toks[0]:
            return str(toks[0])
    except (TypeError, ValueError, AttributeError):
        return None
    return None


def _ws_fiyat(deger) -> float | None:
    """WS fiyat metni -> 0 < p < 1 ise float; "0" (alis yok), "1" (satis yok) ve bozuk deger None."""
    try:
        p = float(deger)
    except (TypeError, ValueError):
        return None
    return p if 0 < p < 1 else None


def _ws_defter_ozetleri(payload: dict) -> list[tuple[str, dict]]:
    """Market kanali olayindan (asset_id, defter ozeti) listesi; yalniz en iyi satisi olanlar.

    `book` tam defter (`parse_orderbook`), `price_change` (`price_changes[]` ogeleri) ve
    `best_bid_ask` en iyi alis/satis tasir. Digerleri (`last_trade_price`, `tick_size_change`,
    `new_market`, `market_resolved`) fiyat tazelemez.
    """
    from utils.orderbook_metrics import parse_orderbook

    tur = payload.get("event_type")
    if tur == "book":
        tok = payload.get("asset_id")
        oz = parse_orderbook(payload)
        return [(str(tok), oz)] if tok and oz["best_ask"] is not None else []
    if tur == "price_change":
        ogeler = payload.get("price_changes") or []
    elif tur == "best_bid_ask":
        ogeler = [payload]
    else:
        return []
    cikti: list[tuple[str, dict]] = []
    for oge in ogeler:
        if not isinstance(oge, dict) or not oge.get("asset_id"):
            continue
        ask = _ws_fiyat(oge.get("best_ask"))
        if ask is None:
            continue
        bid = _ws_fiyat(oge.get("best_bid"))
        spread = None if bid is None else round(ask - bid, 4)
        cikti.append((str(oge["asset_id"]), {"best_bid": bid, "best_ask": ask, "spread": spread}))
    return cikti


def _ws_fiyat_yaz(items, son_yazilan: dict) -> int:
    """WS'den biriken (token, market kopyasi, defter ozeti) kayitlarini TOPLU yazar (event loop disinda).

    yes_price = en iyi satis (REST yedegiyle ayni anlam), yalniz `open` marketlerde. Arsive yalniz
    en iyi alis/satisi son yazilandan farkli olanlar gider. Yazilan arsiv satiri sayisini doner.
    """
    if not items:
        return 0
    simdi = datetime.now(timezone.utc).replace(tzinfo=None)
    try:
        with get_session() as s:
            for _tok, wm, oz in items:
                ask = float(oz["best_ask"])
                s.query(WeatherMarket).filter(WeatherMarket.id == wm.id, WeatherMarket.status == "open").update(
                    {
                        WeatherMarket.yes_price: ask,
                        WeatherMarket.no_price: max(0.0, min(1.0, 1.0 - ask)),
                        WeatherMarket.last_updated: simdi,
                    },
                    synchronize_session=False,
                )
            s.commit()
    except Exception as exc:  # noqa: BLE001
        logger.warning("CLOB WS yes_price guncelleme hatasi: %s", exc)
    yeni = []
    for tok, wm, oz in items:
        if son_yazilan.get(tok) != (oz.get("best_bid"), oz.get("best_ask")):
            yeni.append((tok, wm, oz))
    if not yeni:
        return 0
    yazilan = _archive_clob_prices([(wm, oz["best_ask"], oz) for _tok, wm, oz in yeni])
    if yazilan:
        for tok, _wm, oz in yeni:
            son_yazilan[tok] = (oz.get("best_bid"), oz.get("best_ask"))
    return yazilan


async def clob_stream_loop(state):
    """Polymarket CLOB fiyatlari: WebSocket (anlik) + REST yedegi (5 dk, tam defter).

    Kullanici karari 2026-08-11: "millet milisaniyelerle islem yapiyor" -- fiyat degisimleri WS ile
    ANINDA alinir. 2026-08-16: TUM acik weather marketler dinlenir + arsivlenir (backtest icin).
    2026-12-22 duzeltmesi: abonelik YES token (`asset_id`) ile, olaylar `asset_id` ile eslenir
    (eskiden market numarasi / `market` alani: WS baglansa bile hic esleme olmazdi); yazim 5 sn'de
    bir toplu ve event loop disinda; REST yedegi WS bagliyken de calisir; 3 basarisiz denemeden
    sonra WS 30 dk bekleyip yeniden denenir (WARP SOCKS uzerinden WS kurulamiyor, 2026-08-17).
    """
    from types import SimpleNamespace

    from scrapers.clob_stream import CLOBMarketStream

    harita: dict[str, SimpleNamespace] = {}  # YES token -> market kopyasi (bu baglanti icin)
    bekleyen: dict[str, tuple] = {}  # token -> (token, market, defter ozeti); son gelen kazanir
    son_yazilan: dict[str, tuple] = {}  # token -> (best_bid, best_ask) son arsivlenen

    def _token_haritasi() -> dict[str, SimpleNamespace]:
        with get_session() as s:
            rows = (
                s.query(
                    WeatherMarket.id,
                    WeatherMarket.raw_data,
                    WeatherMarket.city,
                    WeatherMarket.metric,
                    WeatherMarket.target_date,
                    WeatherMarket.threshold,
                )
                .filter(WeatherMarket.status == "open")
                .all()
            )
        yeni: dict[str, SimpleNamespace] = {}
        for r in rows:
            tok = _yes_token(r[1])
            if tok:
                yeni[tok] = SimpleNamespace(id=r[0], city=r[2], metric=r[3], target_date=r[4], threshold=r[5])
        return yeni

    async def _on_event(payload: dict) -> None:
        # Yalniz bellege yazar; DB yazimi _yazici'da toplu ve event loop disinda (2026-11-18 kilit dersi).
        try:
            for tok, oz in _ws_defter_ozetleri(payload):
                wm = harita.get(tok)
                if wm is not None:
                    bekleyen[tok] = (tok, wm, oz)
        except Exception as e:  # noqa: BLE001
            logger.warning("CLOB event isleme hatasi: %s", e)

    async def _yazici() -> None:
        while state.is_running:
            await asyncio.sleep(_CLOB_WS_YAZ_SN)
            if not bekleyen:
                continue
            items = list(bekleyen.values())
            bekleyen.clear()
            try:
                await asyncio.to_thread(_ws_fiyat_yaz, items, son_yazilan)
            except Exception as e:  # noqa: BLE001
                logger.warning("CLOB WS toplu yazim hatasi: %s", e)

    async def _rest_dongusu() -> None:
        while state.is_running:
            try:
                await asyncio.to_thread(_clob_rest_poll_once)
            except Exception as e:  # noqa: BLE001
                logger.warning("CLOB REST yedegi hatasi: %s", e)
            await asyncio.sleep(_CLOB_REST_ARALIK_SN)

    logger.info("CLOB stream loop basladi (WS + REST yedegi)")
    gorevler = [asyncio.create_task(_rest_dongusu()), asyncio.create_task(_yazici())]
    ws_fail_streak = 0
    try:
        while state.is_running:
            try:
                yeni = _token_haritasi()
                harita.clear()
                harita.update(yeni)
                if not harita:
                    logger.info("CLOB stream: acik market yok, 60 sn bekliyorum")
                    await asyncio.sleep(60)
                    continue
                if ws_fail_streak >= 3:
                    logger.info(
                        "CLOB stream: WS ulasilamadi (streak=%d); REST yedegi suruyor, WS %d sn sonra tekrar",
                        ws_fail_streak,
                        int(_CLOB_WS_BEKLE_SN),
                    )
                    await asyncio.sleep(_CLOB_WS_BEKLE_SN)
                    ws_fail_streak = 0
                    continue
                dur = asyncio.Event()
                zamanlayici = asyncio.get_running_loop().call_later(_CLOB_WS_YENILE_SN, dur.set)
                try:
                    await CLOBMarketStream(list(harita), _on_event).run(stop=dur, max_retries=None)
                finally:
                    zamanlayici.cancel()
                ws_fail_streak = 0
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                ws_fail_streak += 1
                logger.error("CLOB stream loop error (%d): %s -- %d sn sonra", ws_fail_streak, e, int(_CLOB_WS_HATA_SN))
                await asyncio.sleep(_CLOB_WS_HATA_SN)
    except asyncio.CancelledError:
        logger.info("CLOB stream loop cancelled")
    finally:
        for g in gorevler:
            g.cancel()
