"""fikir/kutu.py: fikir kutusu (gecici SQLite)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from fikir import kutu
from fikir.kaynaklar import Kayit

SIMDI = datetime(2026, 12, 12, 6, 0, tzinfo=timezone.utc)


@pytest.fixture
def conn(tmp_path):
    c = kutu.ac(tmp_path / "alt" / "fikir.db")
    yield c
    c.close()


def _kayit(i: int = 1) -> Kayit:
    return Kayit("hn", f"https://news.ycombinator.com/item?id={i}", f"baslik {i}", "metin")


def test_ekleme_ve_tekrar(conn):
    k = _kayit()
    assert kutu.kayit_ekle(conn, k, 4, SIMDI) is True
    assert kutu.kayit_ekle(conn, k, 4, SIMDI) is False
    assert kutu.kayit_var_mi(conn, k)


def test_esik_alti_ilgisiz_sayilir_ve_elemeye_girmez(conn):
    kutu.kayit_ekle(conn, _kayit(1), 2, SIMDI)
    kutu.kayit_ekle(conn, _kayit(2), 3, SIMDI)
    assert [k["baslik"] for k in kutu.yeni_kayitlar(conn)] == ["baslik 2"]


def test_hata_basari_zamanini_ilerletmez(conn):
    assert kutu.son_basari(conn, "hn") is None
    kutu.basari_yaz(conn, "hn", SIMDI)
    kutu.hata_yaz(conn, "hn", "zaman asimi", SIMDI + timedelta(days=1))
    assert kutu.son_basari(conn, "hn") == SIMDI
    assert kutu.ozet(conn)["calisma"]["hn"]["son_hata"] == "zaman asimi"


def test_red_yalniz_yeni_kayitta(conn):
    k = _kayit()
    kutu.kayit_ekle(conn, k, 4, SIMDI)
    assert kutu.kayit_reddet(conn, k.kimlik, "test edilemez", SIMDI) is True
    assert kutu.kayit_reddet(conn, k.kimlik, "tekrar", SIMDI) is False
    assert kutu.yeni_kayitlar(conn) == []


class TestKart:
    def test_ac_ve_bir_kez_kapat(self, conn):
        k = _kayit()
        kutu.kayit_ekle(conn, k, 4, SIMDI)
        kid = kutu.kart_ac(conn, k.kimlik, "B", "I", "P", "ek", SIMDI)
        assert [c["id"] for c in kutu.bekleyen_kartlar(conn)] == [kid]
        kutu.kart_kapat(conn, kid, "gecmedi", {"metrikler": {"islem": 3}}, "", SIMDI)
        assert kutu.bekleyen_kartlar(conn) == []
        assert json.loads(kutu.kart_getir(conn, kid)["sonuc"])["metrikler"]["islem"] == 3
        with pytest.raises(ValueError):
            kutu.kart_kapat(conn, kid, "gecti", None, "", SIMDI)

    @pytest.mark.parametrize("tip,baslik", [("baska", "B"), ("ek", " ")])
    def test_gecersiz_kart(self, conn, tip, baslik):
        k = _kayit()
        kutu.kayit_ekle(conn, k, 4, SIMDI)
        with pytest.raises(ValueError):
            kutu.kart_ac(conn, k.kimlik, baslik, "I", "P", tip, SIMDI)

    def test_karara_baglanmis_kayit_karta_donmez(self, conn):
        k = _kayit()
        kutu.kayit_ekle(conn, k, 4, SIMDI)
        kutu.kayit_reddet(conn, k.kimlik, "x", SIMDI)
        with pytest.raises(ValueError):
            kutu.kart_ac(conn, k.kimlik, "B", "I", "P", "ek", SIMDI)

    def test_gecersiz_sonuc_durumu(self, conn):
        k = _kayit()
        kutu.kayit_ekle(conn, k, 4, SIMDI)
        kid = kutu.kart_ac(conn, k.kimlik, "B", "I", "P", "yerine", SIMDI)
        with pytest.raises(ValueError):
            kutu.kart_kapat(conn, kid, "bekliyor", None, "", SIMDI)


def test_alan_goruntusu_onceki_gunle_kiyaslanir(conn):
    kutu.alan_yaz(conn, "kapali", "2026-12-10", {"a"}, {"a", "b"})
    kutu.alan_yaz(conn, "kapali", "2026-12-11", {"a", "c"}, {"a", "c"})
    assert kutu.son_alanlar(conn, "kapali", "2026-12-11") == ({"a"}, {"a", "b"})
    assert kutu.son_alanlar(conn, "kapali", "2026-12-12") == ({"a", "c"}, {"a", "c"})
    assert kutu.son_alanlar(conn, "acik", "2026-12-12") is None


def test_haftalik_ozet(conn):
    k1, k2 = _kayit(1), _kayit(2)
    dun = SIMDI - timedelta(days=1)
    for k in (k1, k2):
        kutu.kayit_ekle(conn, k, 4, dun)
    kutu.kayit_reddet(conn, k1.kimlik, "veriyle test edilemez", dun)
    kid = kutu.kart_ac(conn, k2.kimlik, "Erken NO", "I", "P", "ek", dun)
    sonuc = {"metrikler": {"islem": 120, "pnl": -4.5, "roi": -0.02}}
    kutu.kart_kapat(conn, kid, "gecmedi", sonuc, "", SIMDI - timedelta(hours=1))
    metin = kutu.haftalik_metin(conn, SIMDI)
    assert "veriyle test edilemez" in metin
    assert f"#{kid} Erken NO: gecmedi (islem 120, PnL -4.5, ROI -0.02)" in metin
    assert "Bekleyen kart: 0" in metin
