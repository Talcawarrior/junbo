"""Fikir avi karar kapisi (2026-12-12): onceden yazilmis, deterministik esikler.

"Karli" demek icin TUM kontroller gecmeli. Cok sayida fikir denenecegi icin esikler bilerek
sikidir: sansla cikan kar bildirim olmasin. Esikler kart testinden ONCE sabittir ve tek bir kart
icin gevsetilmez (GELISTIRICI_NOTLARI 12.11).

Girdi (kart testinin ``islemler.json``'u): her islem icin
    {"gun": "YYYY-MM-DD", "sehir": "<ICAO>", "kaynak": "<tahmin kaynagi>" | null, "pnl": float, "stake": float}
``pnl`` ucret dahil ve gercek dolum fiyatiyla (``veri.islem_pnl``).
"""

from __future__ import annotations

import random
from collections import defaultdict

ESIKLER: dict[str, float] = {
    "min_islem": 100,  # en az islem
    "min_gun": 20,  # en az farkli gun
    "guven": 0.99,  # gunluk PnL ortalamasi icin iki yonlu bootstrap guven duzeyi
    "bootstrap": 4000,  # yeniden ornekleme sayisi
}


def _bootstrap_alt(degerler: list[float], tohum: int) -> float | None:
    """Ortalamanin bootstrap guven araliginin alt siniri (gun bazli ornekleme). Veri yoksa None."""
    if not degerler:
        return None
    rastgele = random.Random(tohum)
    n = len(degerler)
    tekrar = int(ESIKLER["bootstrap"])
    ortalamalar = sorted(sum(rastgele.choice(degerler) for _ in range(n)) / n for _ in range(tekrar))
    return ortalamalar[int((1.0 - ESIKLER["guven"]) / 2.0 * tekrar)]


def _tablo(gruplar: dict[str, list[tuple[float, float]]]) -> list[dict]:
    satirlar = []
    for ad, islemler in gruplar.items():
        pnl = sum(p for p, _ in islemler)
        stake = sum(s for _, s in islemler)
        satirlar.append(
            {
                "ad": ad,
                "islem": len(islemler),
                "pnl": round(pnl, 2),
                "roi": round(pnl / stake, 4) if stake else 0.0,
                "kazanma": round(sum(1 for p, _ in islemler if p > 0) / len(islemler), 4),
            }
        )
    return sorted(satirlar, key=lambda s: s["pnl"], reverse=True)


def degerlendir(
    islemler: list[dict], taban_gunluk: dict[str, float] | None = None, tip: str = "ek", tohum: int = 12
) -> dict:
    """Karar kapisi. ``tip='yerine'`` (mevcut METAR-peak'in yerine) ise tabani da yenmeli."""
    if tip not in ("ek", "yerine"):
        raise ValueError(f"tip ek|yerine olmali: {tip}")
    gunluk: dict[str, float] = defaultdict(float)
    sehirler: dict[str, list[tuple[float, float]]] = defaultdict(list)
    kaynaklar: dict[str, list[tuple[float, float]]] = defaultdict(list)
    toplam_stake = 0.0
    for islem in islemler:
        gun = str(islem["gun"])[:10]
        pnl = float(islem["pnl"])
        stake = float(islem.get("stake") or 0.0)
        gunluk[gun] += pnl
        toplam_stake += stake
        sehirler[str(islem.get("sehir") or "?")].append((pnl, stake))
        if islem.get("kaynak"):
            kaynaklar[str(islem["kaynak"])].append((pnl, stake))

    n = len(islemler)
    gunler = sorted(gunluk)
    toplam = sum(gunluk.values())
    yari = len(gunler) // 2
    donem1 = sum(gunluk[g] for g in gunler[:yari])
    donem2 = sum(gunluk[g] for g in gunler[yari:])
    alt = _bootstrap_alt([gunluk[g] for g in gunler], tohum)
    sehir_pnl = {s: sum(p for p, _ in v) for s, v in sehirler.items()}
    en_iyi_sehir = max(sehir_pnl, key=lambda s: sehir_pnl[s]) if sehir_pnl else None
    en_iyi_gun = max(gunler, key=lambda g: gunluk[g]) if gunler else None

    kontroller: dict[str, dict] = {}

    def ekle(ad: str, gecti: bool, deger: object, esik: str) -> None:
        kontroller[ad] = {"gecti": bool(gecti), "deger": deger, "esik": esik}

    ekle("min_islem", n >= ESIKLER["min_islem"], n, f">= {int(ESIKLER['min_islem'])}")
    ekle("min_gun", len(gunler) >= ESIKLER["min_gun"], len(gunler), f">= {int(ESIKLER['min_gun'])}")
    ekle("toplam_pnl", toplam > 0, round(toplam, 2), "> 0 (ucret dahil)")
    ekle("iki_donem", donem1 > 0 and donem2 > 0, [round(donem1, 2), round(donem2, 2)], "ilk ve ikinci yari > 0")
    ekle(
        "guven_alt_siniri",
        alt is not None and alt > 0,
        None if alt is None else round(alt, 4),
        f"gunluk ortalama, %{ESIKLER['guven'] * 100:.0f} bootstrap alt siniri > 0",
    )
    ekle(
        "en_iyi_sehir_haric",
        en_iyi_sehir is not None and toplam - sehir_pnl[en_iyi_sehir] > 0,
        {"sehir": en_iyi_sehir, "kalan_pnl": round(toplam - sehir_pnl.get(en_iyi_sehir or "", 0.0), 2)},
        "en karli sehir cikinca > 0",
    )
    ekle(
        "en_iyi_gun_haric",
        en_iyi_gun is not None and toplam - gunluk[en_iyi_gun] > 0,
        {"gun": en_iyi_gun, "kalan_pnl": round(toplam - (gunluk[en_iyi_gun] if en_iyi_gun else 0.0), 2)},
        "en karli gun cikinca > 0",
    )

    taban_ozet: dict | None = None
    ortak_gun = 0
    fark_alt: float | None = None
    if taban_gunluk is not None:
        ortak = [g for g in gunler if g in taban_gunluk]
        farklar = [gunluk[g] - taban_gunluk[g] for g in ortak]
        ortak_gun = len(ortak)
        fark_alt = _bootstrap_alt(farklar, tohum + 1)
        taban_ozet = {
            "ortak_gun": ortak_gun,
            "aday_pnl": round(sum(gunluk[g] for g in ortak), 2),
            "taban_pnl": round(sum(taban_gunluk[g] for g in ortak), 2),
            "fark_alt_siniri": None if fark_alt is None else round(fark_alt, 4),
        }
    if tip == "yerine":
        ekle(
            "tabandan_iyi",
            ortak_gun >= ESIKLER["min_gun"] and fark_alt is not None and fark_alt > 0,
            taban_ozet,
            f"ayni gunlerde canli METAR-peak'ten iyi (fark alt siniri > 0, >= {int(ESIKLER['min_gun'])} ortak gun)",
        )

    return {
        "gecti": all(k["gecti"] for k in kontroller.values()),
        "kontroller": kontroller,
        "metrikler": {
            "islem": n,
            "gun": len(gunler),
            "ilk_gun": gunler[0] if gunler else None,
            "son_gun": gunler[-1] if gunler else None,
            "pnl": round(toplam, 2),
            "stake": round(toplam_stake, 2),
            "roi": round(toplam / toplam_stake, 4) if toplam_stake else 0.0,
            "taban": taban_ozet,
        },
        "sehir": _tablo(sehirler),
        "kaynak": _tablo(kaynaklar),
    }


def rapor_md(kart: dict, sonuc: dict) -> str:
    """Kart sonucunun okunur raporu (kart klasorune yazilir)."""
    m = sonuc["metrikler"]
    satirlar = [
        f"# Kart #{kart['id']}: {kart['baslik']}",
        "",
        f"**Karar: {'GECTI' if sonuc['gecti'] else 'GECMEDI'}** (tip: {kart['tip']})",
        "",
        f"- Iddia: {kart['iddia']}",
        f"- Test plani: {kart['test_plani']}",
        f"- Donem: {m['ilk_gun']} - {m['son_gun']} ({m['gun']} gun, {m['islem']} islem)",
        f"- PnL: {m['pnl']} USD, stake {m['stake']} USD, ROI {m['roi']}",
        "",
        "## Kontroller",
        "",
        "| Kontrol | Sonuc | Deger | Esik |",
        "|---|---|---|---|",
    ]
    for ad, k in sonuc["kontroller"].items():
        satirlar.append(f"| {ad} | {'gecti' if k['gecti'] else 'KALDI'} | {k['deger']} | {k['esik']} |")
    for baslik, anahtar in (("Sehir bazinda", "sehir"), ("Kaynak bazinda", "kaynak")):
        tablo = sonuc.get(anahtar) or []
        if not tablo:
            continue
        satirlar += ["", f"## {baslik}", "", "| Ad | Islem | PnL | ROI | Kazanma |", "|---|---|---|---|---|"]
        satirlar += [f"| {s['ad']} | {s['islem']} | {s['pnl']} | {s['roi']} | {s['kazanma']} |" for s in tablo]
    return "\n".join(satirlar) + "\n"
