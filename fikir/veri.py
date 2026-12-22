"""Kart testleri icin zaman-guvenli, salt okunur veri yardimcilari (2026-12-12).

Kurallar (GELISTIRICI_NOTLARI 12.11):
  - Baglantilar salt okunur (``mode=ro``); canli bot.db'ye yazilamaz.
  - Dolum, karar anindan SONRA kaydedilmis ilk emir defteri goruntusunden (``ilk_fiyat``). Onceki
    fiyatla dolum look-ahead'dir (S23: piyasa yeni bilgiyi ~10 dk'da fiyatliyor).
  - METAR ve tahmin yalniz karar anina kadar SISTEME DUSMUS olanlar (``recorded_at`` / ``fetched_at``).
  - Sonuc yalniz Polymarket resmi cozumu (``utils.market_outcome.parse_resolved_outcome``); kova soru
    metninden (``scrapers.metar.temp_in_bucket``, marketin kendi biriminde); kirli gunler haric.
  - PnL canli settler ile ayni formul (``utils.formulas``: ucret giriste, canli ucret orani).

Veri kapsami: emir defteri (YES tokeni) 2026-08-05'ten, 2026-09-28 -> 2026-11-11 arasi BOS; METAR arsivi
2026-08-01'den (``day`` = gozlemin UTC gunu); tahminler 8 Open-Meteo modeli + heat_mos (``city`` = ICAO).
"""

from __future__ import annotations

import os
import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from scrapers.metar import city_utc_offset, temp_in_bucket
from utils.db_paths import get_data_dir, get_db_path
from utils.formulas import polymarket_fee_from_stake, settlement_pnl
from utils.market_outcome import parse_resolved_outcome

KIRLI_GUNLER = frozenset({"2026-11-17"})  # S23: restart sonrasi sahte ucuz fiyatlar
EMIR_DEFTERI_BOSLUGU = ("2026-09-28", "2026-11-11")


def _salt_okunur(yol: Path) -> sqlite3.Connection:
    return sqlite3.connect(yol.resolve().as_uri() + "?mode=ro", uri=True, timeout=30)


def bot_db() -> sqlite3.Connection:
    """Canli bot.db, SALT OKUNUR."""
    return _salt_okunur(Path(get_db_path()))


def orderbook_db() -> sqlite3.Connection:
    """orderbook.db (YES tokeni goruntuleri), SALT OKUNUR."""
    return _salt_okunur(Path(os.getenv("JUNBO_ORDERBOOK_DB") or Path(get_data_dir()) / "orderbook.db"))


def _utc(an: datetime) -> datetime:
    return an.replace(tzinfo=timezone.utc) if an.tzinfo is None else an.astimezone(timezone.utc)


def _bot_zamani(an: datetime) -> str:
    """bot.db zaman metni bicimi: '2026-12-01 13:20:00.000000' (UTC, saat dilimsiz)."""
    return _utc(an).strftime("%Y-%m-%d %H:%M:%S.%f")


def _ob_zamani(an: datetime) -> str:
    """orderbook.db zaman metni bicimi: '2026-12-01T12:05:00.000000+00:00'."""
    return _utc(an).strftime("%Y-%m-%dT%H:%M:%S.%f+00:00")


def _zaman_oku(metin: str) -> datetime:
    return _utc(datetime.fromisoformat(str(metin).replace("Z", "+00:00")))


def marketler(
    conn: sqlite3.Connection, bas: str, son: str, metrik: str = "temperature_max", tip: str | None = "RANGE"
) -> list[dict]:
    """[bas, son] hedef gunlerinde Polymarket'in resmi sonucu belli marketler (kirli gunler haric).

    Satir: id, soru, sehir, istasyon (ICAO), gun, tip, esik (DB C orta noktasi), yes_kazandi.
    """
    ertesi = (date.fromisoformat(son) + timedelta(days=1)).isoformat()
    sorgu = (
        "SELECT id, question, city, city_code, target_date, market_type, threshold, raw_data FROM weather_markets "
        "WHERE target_date >= ? AND target_date < ? AND metric = ?"
    )
    parametreler: list[object] = [bas, ertesi, metrik]
    if tip:
        sorgu += " AND market_type = ?"
        parametreler.append(tip)
    satirlar = []
    for mid, soru, sehir, istasyon, hedef, mtip, esik, ham in conn.execute(
        sorgu + " ORDER BY target_date, id", parametreler
    ):
        gun = str(hedef)[:10]
        if gun in KIRLI_GUNLER:
            continue
        sonuc = parse_resolved_outcome(ham)
        if sonuc is None:
            continue
        satirlar.append(
            {
                "id": str(mid),
                "soru": soru or "",
                "sehir": sehir,
                "istasyon": istasyon,
                "gun": gun,
                "tip": mtip,
                "esik": esik,
                "yes_kazandi": bool(sonuc),
            }
        )
    return satirlar


def kovada_mi(market: dict, sicaklik_c: float) -> bool:
    """Sicaklik bu marketin kovasina duser mi (canli bot ve replay ile AYNI kural)."""
    return temp_in_bucket(market["soru"], market.get("esik"), sicaklik_c)


def ilk_fiyat(
    ob: sqlite3.Connection, market_id: str, an: datetime, taraf: str = "YES", maks_dk: int = 30
) -> tuple[float, datetime] | None:
    """Karar anindan SONRA kaydedilen ilk emir defteri goruntusunden dolum fiyati.

    YES: en iyi satis (best_ask); NO: 1 - en iyi alis. ``maks_dk`` icinde goruntu yoksa ya da fiyat
    gecersizse None (o islem yapilmaz; Ekim boslugu da boyle atlanir).
    """
    if taraf not in ("YES", "NO"):
        raise ValueError(f"taraf YES|NO olmali: {taraf}")
    # 2026-11-18 -> 2026-12-15 arasi bot arsivi satirlarinda alis yoktu (yalniz ask): NO icin alisi olan,
    # YES icin satisi olan ilk goruntu secilir.
    dolu = "best_bid IS NOT NULL" if taraf == "NO" else "best_ask IS NOT NULL"
    satir = ob.execute(
        "SELECT best_bid, best_ask, snapshot_time FROM orderbook_snapshots "
        f"WHERE market_id = ? AND snapshot_time >= ? AND snapshot_time <= ? AND {dolu} "
        "ORDER BY snapshot_time LIMIT 1",
        (str(market_id), _ob_zamani(an), _ob_zamani(an + timedelta(minutes=maks_dk))),
    ).fetchone()
    if satir is None:
        return None
    alis, satis, zaman = satir
    fiyat = satis if taraf == "YES" else (None if alis is None else 1.0 - float(alis))
    if fiyat is None or not 0.0 < float(fiyat) < 1.0:
        return None
    return float(fiyat), _zaman_oku(zaman)


def yerel_gun_araligi(istasyon: str, gun: str) -> tuple[datetime, datetime]:
    """Istasyonun yerel takvim gununun UTC baslangic ve bitisi (DST dahil)."""
    ofset = city_utc_offset(istasyon, gun)
    bas = datetime.fromisoformat(gun).replace(tzinfo=timezone.utc) - timedelta(hours=ofset)
    return bas, bas + timedelta(days=1)


def metar(
    conn: sqlite3.Connection, istasyon: str, bas: datetime, son: datetime, an: datetime
) -> list[tuple[datetime, float]]:
    """[bas, son) araligindaki gozlemler; yalniz ``an`` anina kadar sisteme dusmus olanlar."""
    satirlar = conn.execute(
        "SELECT obs_time, temp_c FROM metar_observations WHERE city_code = ? AND obs_time >= ? AND obs_time < ? "
        "AND recorded_at <= ? ORDER BY obs_time",
        (istasyon, _bot_zamani(bas), _bot_zamani(son), _bot_zamani(an)),
    ).fetchall()
    return [(_zaman_oku(z), float(t)) for z, t in satirlar if t is not None]


def tahminler(
    conn: sqlite3.Connection, istasyon: str, gun: str, an: datetime, metrik: str = "temperature_max"
) -> dict[str, float]:
    """Kaynak -> ``an`` anina kadar cekilmis EN SON tahmin (C)."""
    satirlar = conn.execute(
        "SELECT source, predicted_value FROM weather_forecasts WHERE city = ? AND target_date LIKE ? AND metric = ? "
        "AND fetched_at <= ? ORDER BY fetched_at, id",
        (istasyon, f"{gun}%", metrik, _bot_zamani(an)),
    ).fetchall()
    son: dict[str, float] = {}
    for kaynak, deger in satirlar:
        if deger is not None:
            son[str(kaynak)] = float(deger)
    return son


def gecmis_hatalar(conn: sqlite3.Connection, bas: str, son: str, metrik: str = "temperature_max") -> list[dict]:
    """Kaynak bazinda gecmis tahmin hatalari (historical_calibrations): istasyon, gun, model, tahmin, gercek."""
    satirlar = conn.execute(
        "SELECT city_code, substr(date, 1, 10), model, predicted_value, actual_value FROM historical_calibrations "
        "WHERE substr(date, 1, 10) BETWEEN ? AND ? AND metric = ? AND predicted_value IS NOT NULL "
        "AND actual_value IS NOT NULL ORDER BY date",
        (bas, son, metrik),
    ).fetchall()
    return [
        {"istasyon": k, "gun": g, "model": m, "tahmin": float(t), "gercek": float(a)}
        for k, g, m, t, a in satirlar
        if g not in KIRLI_GUNLER
    ]


def islem_pnl(stake: float, fiyat: float, kazandi: bool, ucret_orani: float | None = None) -> float:
    """Canli settler ile ayni PnL: ucret giriste (canli oran), kazanirsa pay basina 1 USD."""
    ucret = polymarket_fee_from_stake(stake, fiyat, ucret_orani)
    return settlement_pnl(stake, fiyat, ucret, kazandi)


def canli_metar_gunluk(conn: sqlite3.Connection, bas: str, son: str) -> dict[str, float]:
    """Taban: canli METAR-peak betlerinin hedef gune gore gerceklesmis PnL'i (rotasyon kapanisi dahil).

    METAR-peak'in calistigi ilk gunden itibaren beti olmayan gun 0'dir; kirli gunler haric.
    """
    satirlar = conn.execute(
        "SELECT substr(wm.target_date, 1, 10) AS gun, SUM(COALESCE(b.realized_pnl, b.pnl, 0)) "
        "FROM bets b JOIN weather_markets wm ON wm.id = b.market_id "
        "WHERE b.order_id LIKE 'metar_%' AND b.status IN ('won', 'lost', 'closed') "
        "AND substr(wm.target_date, 1, 10) BETWEEN ? AND ? GROUP BY gun",
        (bas, son),
    ).fetchall()
    gunluk = {str(g): float(p or 0.0) for g, p in satirlar if g not in KIRLI_GUNLER}
    if not gunluk:
        return gunluk
    gun = date.fromisoformat(min(gunluk))
    bitis = date.fromisoformat(son)
    while gun <= bitis:
        if gun.isoformat() not in KIRLI_GUNLER:
            gunluk.setdefault(gun.isoformat(), 0.0)
        gun += timedelta(days=1)
    return gunluk
