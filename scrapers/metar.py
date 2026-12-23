"""METAR canli sicaklik scraper — NOAA aviationweather.gov (bedava, 30 dk guncelleme).

Polymarket weather marketleri Weather Underground istasyon verisinden cozulur.
WU ticari API'si ~$500/ay. Ama WU zaten NOAA/NWS istasyon verisini yayinlar;
aviationweather.gov (NOAA resmi METAR API) AYNI istasyon verisini BEDAVA verir.

Bu modul:
- fetch_metar_live(icao): o istasyonun son METAR gozlemini (anlik sicaklik) doner
- fetch_metar_day(icao, day): bir gunun (UTC) tum METAR gozlemlerini doner
- detect_peak(temps_ordered): gun icinde kumulatif max'i takip eder,
  sicaklik son 2 gozlemde max'tan dususe gectiyse zirve KILITLENDI dondurur.

METAR gozlemleri 30 dk'da bir yayinlanir (obsTime epoch, temp Celsius).
"""

from __future__ import annotations

import logging
import math
import re
import ssl
import threading
import time
from datetime import datetime, timezone
from functools import lru_cache
from typing import NamedTuple, Optional

import requests
from requests.adapters import HTTPAdapter

logger = logging.getLogger("SCRAPER_METAR")

METAR_URL = "https://aviationweather.gov/api/data/metar"
HISTORY_URL = "https://aviationweather.gov/api/data/metar"

# 30dk'da bir METAR yayinlanir; istasyon basina son 30 saatlik gecmis cekilir.
HISTORY_HOURS = 30
# 2026-08-19: 20 -> 12 sn + retry 4: aksamlari aviationweather yavasliyor;
# uzun timeout 3 denemede 60+ sn surep donguyu (60s _FETCH_TIMEOUT) tasiriyordu.
# Kisa timeout + hizli retry: en kotu ~48 sn.
REQUEST_TIMEOUT = 12

# Avast Web/Mail Shield TLS intercept: Windows sistem kok deposunu yukle
# (weather_ensemble.py ile ayni cozum, 2026-08-19 metar.py'ye de tasindi),
# dogrulama ACIK kalir. 17 Agu'da SSLCertVerificationError goruldu; requests
# certifi Avast kokunu bilmiyor, sistem store biliyor.
_SYSTEM_TLS = ssl.create_default_context()


class _SystemStoreAdapter(HTTPAdapter):
    def init_poolmanager(self, *args, **kwargs):  # type: ignore[override]
        kwargs["ssl_context"] = _SYSTEM_TLS
        return super().init_poolmanager(*args, **kwargs)


_SESSION = requests.Session()
_SESSION.mount("https://", _SystemStoreAdapter())

# In-process cache: (icao, day) -> [(epoch, temp_c)]
_CACHE: dict[tuple[str, str], list[tuple[int, float]]] = {}
_CACHE_LOCK = threading.Lock()
_CACHE_TTL = 25 * 60  # 25 dk (METAR 30dk guncellenir)


# 2026-11-22: Polymarket cozum kurali (23 Eki 2026'dan itibaren tum METAR
# sehirleri, Panama 10 Kas'tan itibaren; market description'indan):
#   - Kaynak: aviationweather.gov ROUTINE gozlemleri; satiri SPECI ile baslayan
#     ozel gozlem SAYILMAZ.
#   - Deger: RMK icindeki T grubu (T01390133 -> 13.9C, onda bir hassasiyet);
#     T grubu yoksa govdedeki tam sayi (18/12 -> 18C, M11/M17 -> -11C).
#   - Yuvarlama: en yakin tam dereceye, TAM YARIM YUKARI (16.5 -> 17,
#     -8.5 -> -8, -1.7 -> -2) yani floor(x + 0.5).
_T_GROUP_RE = re.compile(r"\sT([01])(\d{3})([01])(\d{3})\b")
_BODY_TEMP_RE = re.compile(r"\s(M?\d{2})/(M?\d{2})?(?=\s)")


def polymarket_round(value: float) -> int:
    """Polymarket bucket yuvarlamasi: tam yarim yukari (floor(x + 0.5)).

    int(x + 0.5) negatiflerde YANLIS (-1.0 -> 0); simetrik int(x - 0.5) ise
    -8.5'i -9 yapar (Polymarket: -8). Tek dogru formul floor(x + 0.5).
    """
    return int(math.floor(float(value) + 0.5))


def unit_degree(temp_c: float, unit: str) -> int:
    """Polymarket'in saydigi tam derece: F marketinde once C*9/5+32, sonra yuvarlama."""
    return polymarket_round(temp_c * 9.0 / 5.0 + 32.0 if unit == "F" else temp_c)


class TempBucket(NamedTuple):
    """Marketin sicaklik kovasi, sorudaki tam derecelerle (None = o yon sinirsiz)."""

    low: Optional[int]
    high: Optional[int]
    unit: str  # "C" | "F"

    def holds(self, temp_c: float) -> bool:
        degree = unit_degree(temp_c, self.unit)
        return (self.low is None or degree >= self.low) and (self.high is None or degree <= self.high)


_DEGREE = r"[-\u2212]?\d+"  # \u2212 = unicode eksi
_BUCKET_RE = re.compile(
    rf"\bbe\s+(?:between\s+|at\s+(?P<at>least|most)\s+)?(?P<low>{_DEGREE})\s*(?:°?\s*[CF]\s*(?=and\b|to\b))?"
    rf"(?:(?:[-–]|and|to)\s*(?P<high>{_DEGREE})\s*)?°?\s*(?P<unit>[CF])\b"
    r"(?:\s+or\s+(?P<edge>below|lower|higher|above))?",
    re.IGNORECASE,
)


@lru_cache(maxsize=8192)
def parse_temp_bucket(question: Optional[str]) -> Optional[TempBucket]:
    """Sorudan kova: "be between 54-55°F", "be -1°C", "be 45°F or below". Yoksa None."""
    m = _BUCKET_RE.search(question or "")
    if m is None:
        return None
    low = int(m["low"].replace("\u2212", "-"))
    high = int(m["high"].replace("\u2212", "-")) if m["high"] else low
    edge = (m["edge"] or m["at"] or "").lower()
    return TempBucket(
        None if edge in ("below", "lower", "most") else low,
        None if edge in ("higher", "above", "least") else high,
        m["unit"].upper(),
    )


def temp_in_bucket(question: Optional[str], threshold: Optional[float], temp_c: float) -> bool:
    """`temp_c` bu marketin kovasina duser mu? Canli bot ve replay AYNI fonksiyonu kullanir.

    2026-12-09: kova sorudan, marketin KENDI biriminde okunur. Onceden DB'deki C
    esigi (F araliginin orta noktasi) yuvarlanip zirveyle kiyaslaniyordu: ABD'de
    temiz gunlerin %20'sinde yanlis kova ya da "market yok". Soru okunamazsa esik yedegi.
    """
    bucket = parse_temp_bucket(question)
    if bucket is not None:
        return bucket.holds(temp_c)
    return threshold is not None and polymarket_round(threshold) == polymarket_round(temp_c)


def _parse_metar_temp(raw_ob: str) -> Optional[float]:
    """Ham METAR satirindan Polymarket kuralina gore sicaklik (C).

    Once RMK T grubu (onda bir derece), yoksa govdedeki tam sayi.
    Hicbiri yoksa None.
    """
    if not raw_ob:
        return None
    text = f" {raw_ob} "
    m = _T_GROUP_RE.search(text)
    if m:
        sign = -1.0 if m.group(1) == "1" else 1.0
        return sign * int(m.group(2)) / 10.0
    b = _BODY_TEMP_RE.search(text)
    if b:
        tok = b.group(1)
        return -float(tok[1:]) if tok.startswith("M") else float(tok)
    return None


def _is_speci(obs: dict) -> bool:
    """SPECI (ozel) gozlem mi? Polymarket bunlari saymaz."""
    if str(obs.get("metarType") or "").upper() == "SPECI":
        return True
    return str(obs.get("rawOb") or "").lstrip().upper().startswith("SPECI")


def _cache_get(key):
    with _CACHE_LOCK:
        entry = _CACHE.get(key)
        if entry is None:
            return None
        value, expires = entry
        if time.monotonic() > expires:
            _CACHE.pop(key, None)
            return None
        return value


def _cache_set(key, value):
    with _CACHE_LOCK:
        _CACHE[key] = (value, time.monotonic() + _CACHE_TTL)


def _fetch_metar(icao: str, hours: int = HISTORY_HOURS) -> list[tuple[int, float]] | None:
    """aviationweather.gov'dan istasyonun son N saatlik METAR gozlemlerini ceker.

    Returns: [(epoch, temp_c), ...] sicakliga gore artan (zaman sirali), temp yoksa [].

    2026-08-18: 76 "Read timed out" gunluk hata — tek deneme yetersizdi; 3
    deneme + backoff eklendi (timeout'lar gecici, retry ile kurtariliyor).
    2026-08-19: deneme 3 -> 4, timeout 12 sn (aksam yavasligi dongu 60s
    limitini asmasin diye).
    """
    last_exc: Exception | None = None
    for attempt in range(4):
        try:
            # 2026-08-16: config/settings.py global olarak HTTP_PROXY/HTTPS_PROXY env
            # set ediyor (Polymarket SOCKS). aviationweather.gov geo-block'lu DEGIL ve
            # proxy uzerinden 20s timeout (172 hata) -> bu istek DIRECT gider.
            resp = _SESSION.get(
                METAR_URL,
                params={"ids": icao, "format": "json", "hours": str(hours)},
                timeout=REQUEST_TIMEOUT,
                proxies={"http": None, "https": None, "all": None},  # type: ignore[dict-item]
            )
            resp.raise_for_status()
            data = resp.json()
            break
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if attempt < 2:
                time.sleep(1.5 * (attempt + 1))
    else:
        logger.warning("METAR fetch fail %s (3 deneme): %s", icao, last_exc)
        try:
            from utils.activity_log import log_event

            log_event("error", icao, f"METAR fetch fail (3 deneme): {type(last_exc).__name__} {str(last_exc)[:120]}")
        except Exception:  # noqa: BLE001
            pass
        return None
    rows = []
    for m in data:
        # 2026-11-22: Polymarket SPECI'yi saymaz (gun ici max/min yalnizca
        # rutin gozlemlerden). SPECI dahil edilirse kilit/aktar yanlis
        # bucket'a kayabilir (15 gunluk olcum: KHOU/KLGA max, FACT/KLAX/
        # RPLL/SBGR min SPECI yuzunden cozumden farkli cikti).
        if _is_speci(m):
            continue
        obs = m.get("obsTime")
        if obs is None:
            continue
        temp = _parse_metar_temp(str(m.get("rawOb") or ""))
        if temp is None:
            temp = m.get("temp")
        if temp is None:
            continue
        try:
            rows.append((int(obs), float(temp)))
        except (TypeError, ValueError):
            continue
    rows.sort(key=lambda x: x[0])
    return rows


def fetch_metar_live(icao: str) -> Optional[float]:
    """Istasyonun SON anlik sicakligini doner (Celsius). Yoksa None."""
    rows = _fetch_metar(icao, hours=6)
    if not rows:
        return None
    return rows[-1][1]


def fetch_metar_day(icao: str, day: str, utc_offset_hours: float = 0.0, force: bool = False) -> list[tuple[int, float]]:
    """Bir YEREL gunun tum METAR gozlemlerini doner. Cache'li.

    day: 'YYYY-MM-DD'. 2026-08-19 kullanici: "NY cok batida nasil kitledi,
    bu dunun mu" — UTC gun filtresi yanlisti (NY icin UTC 00:00-04:00 =
    dunun yerel aksami; dunun peak'i bugunun kilidi saniliyordu). Artik
    pencere yerel gune gore kaydirilir: yerel 00:00 = UTC 00:00 - offset.

    force=True: cache'i ATLA, agdan cek (bayat/bos veride yeniden cekim). 2026-12-23: yeniden cekim ayni
    cache'i okudugu icin hic aga cikmiyordu. Basarisiz cekim cache'lenmez: tek ag hatasi sehri 25 dk kor
    birakmasin, eldeki eski iyi veri de silinmesin.
    """
    cache_key = (icao, day, utc_offset_hours)
    if not force:
        cached = _cache_get(cache_key)
        if cached is not None:
            return cached
    rows = _fetch_metar(icao, hours=HISTORY_HOURS)
    if rows is None:
        return []
    # YEREL gun bazinda filtrele
    day_rows = []
    for epoch, temp in rows:
        dt = datetime.fromtimestamp(epoch + utc_offset_hours * 3600, tz=timezone.utc)
        if dt.strftime("%Y-%m-%d") == day:
            day_rows.append((epoch, temp))
    day_rows.sort(key=lambda x: x[0])
    _cache_set(cache_key, day_rows)
    return day_rows


# 2026-08-18 audit fix (M3): sehrin gercek saat dilimi. Eski round(lon/15)
# nominal offset'i verir ama politik sinirlar + DST ile yanlis olabilir:
#   - China/Singapore/Malaysia lon/15=+7  -> gercek UTC+8
#   - Seoul lon/15=+8                     -> gercek UTC+9
#   - London lon/15=+0 (BST)              -> gercek UTC+1 (DST)
#   - Toronto lon/15=-5 (EDT)             -> gercek UTC-4 (DST)
#   - Lucknow (VILK) lon/15=+5            -> gercek UTC+5:30
# zoneinfo (IANA tz DB, Windows 10+ dahili) gercek offset + DST verir.
_CITY_TZ: dict[str, str] = {
    "CYYZ": "America/Toronto",
    "EDDM": "Europe/Berlin",
    "EFHK": "Europe/Helsinki",
    "EGLC": "Europe/London",
    "EHAM": "Europe/Amsterdam",
    "EPWA": "Europe/Warsaw",
    "FACT": "Africa/Johannesburg",
    "KATL": "America/New_York",
    "KAUS": "America/Chicago",
    "KBKF": "America/Denver",
    "KDAL": "America/Chicago",
    "KDEN": "America/Denver",
    "KHOU": "America/Chicago",
    "KLAX": "America/Los_Angeles",
    "KLGA": "America/New_York",
    "KMIA": "America/New_York",
    "KORD": "America/Chicago",
    "KSEA": "America/Los_Angeles",
    "KSFO": "America/Los_Angeles",
    "LEMD": "Europe/Madrid",
    "LFPB": "Europe/Paris",
    "LIMC": "Europe/Rome",
    "LLBG": "Asia/Jerusalem",
    "LTAC": "Europe/Istanbul",
    "LTFM": "Europe/Istanbul",
    "MMMX": "America/Mexico_City",
    "MPMG": "America/Panama",
    "NZWN": "Pacific/Auckland",
    "OEJN": "Asia/Riyadh",
    "OPKC": "Asia/Karachi",
    "RCSS": "Asia/Taipei",
    "RJTT": "Asia/Tokyo",
    "RKPK": "Asia/Seoul",
    "RKSI": "Asia/Seoul",
    "RPLL": "Asia/Manila",
    "SAEZ": "America/Argentina/Buenos_Aires",
    "SBGR": "America/Sao_Paulo",
    "UUWW": "Europe/Moscow",
    "VHHH": "Asia/Hong_Kong",
    "VILK": "Asia/Kolkata",
    "WMKK": "Asia/Kuala_Lumpur",
    "WSSS": "Asia/Singapore",
    "ZBAA": "Asia/Shanghai",
    "ZGGG": "Asia/Shanghai",
    "ZGSZ": "Asia/Shanghai",
    "ZHHH": "Asia/Shanghai",
    "ZSPD": "Asia/Shanghai",
    "ZSQD": "Asia/Shanghai",
    "ZUCK": "Asia/Shanghai",
    "ZUUU": "Asia/Shanghai",
}


def city_utc_offset(city_code: str, day: str, fallback_lon: Optional[float] = None) -> float:
    """Sehrin UTC offset'ini saat cinsinden verir (target gun, DST dahil).

    Bilinen sehirlerde zoneinfo tz DB'sinden gercek offset okunur; bilinmeyen
    sehirde lon/15 nominal degerine duser. day: 'YYYY-MM-DD'.
    """
    import zoneinfo

    tz_name = _CITY_TZ.get(city_code)
    if tz_name:
        try:
            tz = zoneinfo.ZoneInfo(tz_name)
            y, m, d = int(day[:4]), int(day[5:7]), int(day[8:10])
            base = datetime(y, m, d, 0, 0, 0, tzinfo=timezone.utc)
            off = base.astimezone(tz).utcoffset()
            if off is not None:
                return off.total_seconds() / 3600.0
        except Exception as exc:  # noqa: BLE001 — tz DB eksikse fallback
            logger.warning("metar tz %s (%s) cozulemedi: %s", city_code, tz_name, exc)
    try:
        return round(float(fallback_lon) / 15.0) if fallback_lon is not None else 0.0
    except (TypeError, ValueError):
        return 0.0


def detect_peak(
    day_rows: list[tuple[int, float]],
    min_local_hour: int = 13,
    utc_offset_hours: float = 0.0,
    confirmation_minutes: int = 30,
) -> tuple[Optional[float], bool]:
    """Gun icinde kumulatif max'i takip eder, zirve KILITLI mi doner.

    Kural (kullanici 2026-08-14): sicaklik max'a cikar, sonra DUSER. Zirve
    kilitlenmesi = max olusan degerden sonra EN AZ 2 ardısık gozlem max'in
    altinda (dusus teyidi). O an kazanan bucket = round(cummax).

    BUGFIX (2026-08-15): sabahin gece sicakligi (00:00'da 25C) zirve
    saniliyordu -> gercel max oglen sonrasi 31C iken 25C'ye bet acildi.
    Cozum: zirve ancak YEREL saat >= min_local_hour (varsayilan 13:00, gunduz
    max'in olustugu dilim) olduktan sonra kilitlenir.

    BUGFIX (2026-08-16): kullanici "benim saatimle degil, sehirin YEREL
    saatine gore gir" dedi. Sabit UTC saat kistiri sehirlerin gercek max
    saatine uymuyordu (Wellington 03:00 UTC, Hong Kong 07:00 UTC max yapiyor
    ama UTC>=15 kisti peak'i kaciriyordu). Artik kilitlenme kurali YEREL
    saat uzerinden: utc_offset_hours ile epoch'u sehir yerel saatine cevir,
    yerel saat >= min_local_hour ise peak say.

    PEAK ONAYI (2026-09-07): 1-dusus tespitinden sonra `confirmation_minutes`
    dakika bekleriz. Bu sure icinde sicaklik tekrar cummax'in USTUNE cikarsa
    -> peak YANLIS ALARM, kilitlenmez. Sure doldugunda ve temp < cummax ise
    zirve KESIN kilitlenir.

    Returns: (kilitli_max, is_confirmed). is_confirmed=False ise henuz zirve
    teyit edilmemis (hala yukselebilir).
    """
    if len(day_rows) < 3:
        return (day_rows[-1][1] if day_rows else None, False)
    cummax = day_rows[0][1]
    peak_candidate = None  # aday zirve (1. dusus oldugunda set edilir)
    candidate_time = None  # aday zirvenin zaman epoch
    confirmation_seconds = confirmation_minutes * 60
    for i in range(1, len(day_rows)):
        epoch, cur = day_rows[i]
        # Yerel saat: UTC epoch + sehir offset
        local_dt = datetime.fromtimestamp(epoch + utc_offset_hours * 3600, tz=timezone.utc)
        # Saat esigi: sabah/gece dususu zirve sayilmaz (yerel gunduz max olusur)
        if local_dt.hour < min_local_hour:
            cummax = max(cummax, cur)
            continue
        if cur > cummax:
            cummax = cur
            # yeni max -> aday sifirla (yeni zirve adina)
            peak_candidate = None
            candidate_time = None
        elif cur < cummax:
            if peak_candidate is None:
                # ILK DUSUS: aday zirve = cummax, onay saati baslat
                peak_candidate = cummax
                candidate_time = epoch
            else:
                # ADAY VAR: onay suresi kontrolu
                if epoch - candidate_time >= confirmation_seconds:
                    # Onay suresi doldu, temp hâlâ cummax altinda -> KILIT
                    return peak_candidate, True
                # Hala onay sure icinde -> bekle (False don)
        else:  # cur == cummax
            # Esit degere donmus -> aday iptal (zirve tekrar test edildi)
            peak_candidate = None
            candidate_time = None
    return cummax, False


def metar_live_check() -> bool:
    """METAR API erisilebilir mi (health check)."""
    try:
        rows = _fetch_metar("RJTT", hours=1)
        return bool(rows)
    except Exception:  # noqa: BLE001
        return False


def archive_metar_observations(icao: str, city: str, day_rows: list[tuple[int, float]]) -> int:
    """METAR gozlemlerini kalici arsive kaydeder (gecmis backtest icin).

    aviationweather.gov sadece son 30 saat tutar; bu arsiv her gozlemi saklar.
    Ayni (city_code, obs_time) kaydi tekrarlanmaz.
    """
    from database.db import get_session
    from database.models import MetarObservation
    from datetime import datetime, timezone

    if not day_rows:
        return 0
    added = 0
    try:
        with get_session() as session:
            for epoch, temp in day_rows:
                obs_dt = datetime.fromtimestamp(epoch, tz=timezone.utc)
                exists = (
                    session.query(MetarObservation)
                    .filter(
                        MetarObservation.city_code == icao,
                        MetarObservation.obs_time == obs_dt.replace(tzinfo=None),
                    )
                    .first()
                )
                if exists:
                    continue
                session.add(
                    MetarObservation(
                        city_code=icao,
                        city=city,
                        temp_c=temp,
                        obs_time=obs_dt.replace(tzinfo=None),
                        day=obs_dt.strftime("%Y-%m-%d"),
                    )
                )
                added += 1
            if added:
                session.commit()
    except Exception:  # noqa: BLE001
        logger.exception("metar archive fail %s", icao)
        return 0
    return added
