"""Polymarket Gamma market alan bekcisi (2026-12-12; yerel, WARP proxy'li).

2026-12-03'te Polymarket cozum durumunu yeni alana tasidi (``umaResolutionStatus`` -> ``resolutionStatus``)
ve bot 1-9 Aralik arasi hicbir beti sonuclandiramadi (S28). Bekci her gun birkac kapali ve acik sicaklik
marketinin ``GET /markets/<id>`` yanitindaki alan adlarini onceki gunle karsilastirir. Tutarli bir degisim
(bugun her ornekte olup dun hicbirinde olmayan ya da tersi) bir kayit olarak kutuya girer; kullaniciya
bildirim gitmez, haftalik ozette gorunur. Market kimlikleri canli bot.db'den SALT OKUNUR alinir.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, timedelta, timezone

from fikir import kutu
from fikir.kaynaklar import Getter, Kayit

GAMMA = "https://gamma-api.polymarket.com"
ORNEK_SAYISI = 3


def _ornek_marketler(bot: sqlite3.Connection, bugun: date) -> dict[str, list[str]]:
    """Kapali grup: 2 gun onceki (cozulmus olmasi muhtemel); acik grup: bugunun acik marketleri."""
    once = (bugun - timedelta(days=2)).isoformat()
    kapali = bot.execute(
        "SELECT id FROM weather_markets WHERE target_date LIKE ? AND status IN ('expired', 'settled_win', "
        "'settled_loss') ORDER BY id DESC LIMIT ?",
        (f"{once}%", ORNEK_SAYISI),
    ).fetchall()
    acik = bot.execute(
        "SELECT id FROM weather_markets WHERE target_date LIKE ? AND status = 'open' ORDER BY id DESC LIMIT ?",
        (f"{bugun.isoformat()}%", ORNEK_SAYISI),
    ).fetchall()
    return {"kapali": [str(r[0]) for r in kapali], "acik": [str(r[0]) for r in acik]}


def _alan_degisimi(
    onceki: tuple[set[str], set[str]] | None, hepsinde: set[str], herhangi: set[str]
) -> tuple[list[str], list[str]]:
    """(eklenen, cikan). Yalniz tutarli degisim sayilir: bazi marketlerde olan istege bagli alan sayilmaz."""
    if onceki is None:
        return [], []
    once_hepsinde, once_herhangi = onceki
    return sorted(hepsinde - once_herhangi), sorted(once_hepsinde - herhangi)


def _gamma_getter() -> Getter:
    """Botun Polymarket yolu: WARP SOCKS proxy (Turkiye'den dogrudan erisim engelli)."""
    import requests

    from config.settings import bot_config

    proxies = bot_config.polymarket.get_proxies()

    def al(url: str) -> bytes:
        yanit = requests.get(
            url, headers={"User-Agent": "Junbo/1.0 (+fikir)", "Accept": "application/json"}, timeout=15, proxies=proxies
        )
        yanit.raise_for_status()
        return yanit.content

    return al


def gozle(
    kutu_conn: sqlite3.Connection, bot: sqlite3.Connection, simdi: datetime, getter: Getter | None = None
) -> tuple[list[Kayit], list[str]]:
    """Alan kumelerini gunceller; tutarli degisim varsa kayit dondurur."""
    getter = getter or _gamma_getter()
    tarih = simdi.astimezone(timezone.utc).date()
    kayitlar: list[Kayit] = []
    hatalar: list[str] = []
    for grup, kimlikler in _ornek_marketler(bot, tarih).items():
        kumeler: list[set[str]] = []
        for mid in kimlikler:
            try:
                veri = json.loads(getter(f"{GAMMA}/markets/{mid}"))
            except Exception as e:  # noqa: BLE001 - tek marketin hatasi bekciyi durdurmaz
                hatalar.append(f"alan/{grup}/{mid}: {type(e).__name__}: {e}"[:300])
                continue
            if isinstance(veri, dict):
                kumeler.append(set(veri))
        if len(kumeler) < 2:
            continue  # tek ornekle karar verilmez
        hepsinde = set.intersection(*kumeler)
        herhangi = set.union(*kumeler)
        eklenen, cikan = _alan_degisimi(kutu.son_alanlar(kutu_conn, grup, tarih.isoformat()), hepsinde, herhangi)
        kutu.alan_yaz(kutu_conn, grup, tarih.isoformat(), hepsinde, herhangi)
        if eklenen or cikan:
            kayitlar.append(
                Kayit(
                    "polymarket-alan",
                    f"https://gamma-api.polymarket.com/markets?fikir-alan={grup}-{tarih.isoformat()}",
                    f"Polymarket Gamma {grup} market alanlari degisti",
                    f"eklenen: {', '.join(eklenen) or '-'}; cikan: {', '.join(cikan) or '-'}; "
                    f"ornek marketler: {', '.join(kimlikler)}",
                    simdi.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                )
            )
    return kayitlar, hatalar
