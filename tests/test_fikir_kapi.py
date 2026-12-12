"""fikir/kapi.py: karar kapisi (sentetik islemler, deterministik)."""

from __future__ import annotations

import random
from datetime import date, timedelta

import pytest

from fikir import kapi

SEHIRLER = ["EGLC", "LFPB", "RJTT", "KLGA", "SBGR"]


def _gunler(n: int = 30) -> list[str]:
    return [(date(2026, 11, 12) + timedelta(days=i)).isoformat() for i in range(n)]


def _islemler(pnl_fn, n_gun: int = 30, sehirler: list[str] = SEHIRLER) -> list[dict]:
    return [
        {
            "gun": gun,
            "sehir": sehir,
            "kaynak": "icon_global" if j % 2 else "gfs_seamless",
            "pnl": pnl_fn(i, j),
            "stake": 3.0,
        }
        for i, gun in enumerate(_gunler(n_gun))
        for j, sehir in enumerate(sehirler)
    ]


def _istikrarli(i: int, j: int) -> float:
    """Her gun pozitif (1.1 ya da 0.2), sehirlere yayilmis kucuk kar."""
    return 0.4 if (i + j) % 3 else -0.5


def test_istikrarli_kar_gecer():
    sonuc = kapi.degerlendir(_islemler(_istikrarli))
    assert sonuc["gecti"], sonuc["kontroller"]
    assert sonuc["metrikler"]["islem"] == 150 and sonuc["metrikler"]["gun"] == 30
    assert {s["ad"] for s in sonuc["sehir"]} == set(SEHIRLER)
    assert {s["ad"] for s in sonuc["kaynak"]} == {"icon_global", "gfs_seamless"}


def test_az_islem_kalir():
    sonuc = kapi.degerlendir(_islemler(_istikrarli, n_gun=25, sehirler=SEHIRLER[:3]))
    assert not sonuc["gecti"] and not sonuc["kontroller"]["min_islem"]["gecti"]


def test_tek_sehre_dayanan_kar_kalir():
    sonuc = kapi.degerlendir(_islemler(lambda i, j: 5.0 if j == 0 else -0.3))
    assert sonuc["kontroller"]["toplam_pnl"]["gecti"]
    assert not sonuc["kontroller"]["en_iyi_sehir_haric"]["gecti"] and not sonuc["gecti"]


def test_tek_gune_dayanan_kar_kalir():
    sonuc = kapi.degerlendir(_islemler(lambda i, j: 50.0 if i == 7 else -0.2))
    assert not sonuc["kontroller"]["en_iyi_gun_haric"]["gecti"] and not sonuc["gecti"]


def test_ikinci_yari_zararda_kalir():
    sonuc = kapi.degerlendir(_islemler(lambda i, j: 1.0 if i < 15 else -0.4))
    assert sonuc["kontroller"]["toplam_pnl"]["gecti"]
    assert not sonuc["kontroller"]["iki_donem"]["gecti"] and not sonuc["gecti"]


def test_gurultu_guven_sinirini_gecemez():
    rastgele = random.Random(3)
    sonuc = kapi.degerlendir(_islemler(lambda i, j: rastgele.choice([2.0, -2.0]) + 0.05))
    assert not sonuc["kontroller"]["guven_alt_siniri"]["gecti"] and not sonuc["gecti"]


class TestTaban:
    def test_yerine_tabansiz_gecemez(self):
        sonuc = kapi.degerlendir(_islemler(_istikrarli), taban_gunluk=None, tip="yerine")
        assert not sonuc["gecti"] and not sonuc["kontroller"]["tabandan_iyi"]["gecti"]

    def test_yerine_tabani_yenerse_gecer(self):
        sonuc = kapi.degerlendir(_islemler(_istikrarli), taban_gunluk={g: -0.5 for g in _gunler()}, tip="yerine")
        assert sonuc["gecti"], sonuc["kontroller"]
        assert sonuc["metrikler"]["taban"]["ortak_gun"] == 30

    def test_yerine_taban_daha_iyiyse_kalir(self):
        sonuc = kapi.degerlendir(_islemler(_istikrarli), taban_gunluk={g: 5.0 for g in _gunler()}, tip="yerine")
        assert not sonuc["kontroller"]["tabandan_iyi"]["gecti"] and not sonuc["gecti"]

    def test_ek_stratejide_taban_yalniz_bilgi(self):
        sonuc = kapi.degerlendir(_islemler(_istikrarli), taban_gunluk={g: 5.0 for g in _gunler()}, tip="ek")
        assert sonuc["gecti"] and "tabandan_iyi" not in sonuc["kontroller"]
        assert sonuc["metrikler"]["taban"]["taban_pnl"] == 150.0


def test_deterministik():
    islemler = _islemler(_istikrarli)
    assert kapi.degerlendir(islemler) == kapi.degerlendir(islemler)


def test_gecersiz_tip():
    with pytest.raises(ValueError):
        kapi.degerlendir([], tip="baska")


def test_bos_liste_gecemez():
    sonuc = kapi.degerlendir([])
    assert not sonuc["gecti"]
    assert sonuc["kontroller"]["guven_alt_siniri"]["deger"] is None


def test_rapor():
    kart = {"id": 7, "baslik": "Erken NO", "tip": "ek", "iddia": "I", "test_plani": "P"}
    metin = kapi.rapor_md(kart, kapi.degerlendir(_islemler(_istikrarli)))
    assert metin.startswith("# Kart #7: Erken NO") and "**Karar: GECTI**" in metin
    assert "## Sehir bazinda" in metin and "## Kaynak bazinda" in metin
