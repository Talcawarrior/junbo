"""fikir/kaynaklar.py: kaynak ayristiricilari (ag yok, sahte yanitlar)."""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from fikir import kaynaklar
from fikir.kaynaklar import Kayit

SINCE = datetime(2026, 12, 1, tzinfo=timezone.utc)
ESKI = int(datetime(2026, 11, 20, tzinfo=timezone.utc).timestamp())
YENI = int(datetime(2026, 12, 5, tzinfo=timezone.utc).timestamp())


def _sahte(yanitlar: dict[str, object]):
    """URL'de gecen anahtara gore yanit; anahtar yoksa hata."""

    def al(url: str) -> bytes:
        for anahtar, yanit in yanitlar.items():
            if anahtar in url:
                if isinstance(yanit, Exception):
                    raise yanit
                return yanit if isinstance(yanit, bytes) else json.dumps(yanit).encode()
        raise OSError(f"beklenmeyen url {url}")

    return al


class TestKimlik:
    def test_ayni_paylasimin_linkleri_tek_kimlik(self):
        a = Kayit("x", "https://twitter.com/ab/status/1?s=20&t=xyz", "")
        b = Kayit("x", "https://x.com/ab/status/1/", "")
        assert a.kimlik == b.kimlik

    def test_izleme_parametresi_atilir_ama_anlamli_parametre_kalir(self):
        temiz = Kayit("web", "https://ornek.com/yazi", "").kimlik
        assert Kayit("web", "https://ornek.com/yazi?utm_source=x", "").kimlik == temiz
        hn1 = Kayit("hn", "https://news.ycombinator.com/item?id=1", "")
        hn2 = Kayit("hn", "https://news.ycombinator.com/item?id=2", "")
        assert hn1.kimlik != hn2.kimlik


class TestIlgiPuani:
    @pytest.mark.parametrize(
        "baslik,puan",
        [
            ("Polymarket weather bot", 4),
            ("Polymarket temperature markets", 3),
            ("Polymarket election odds", 2),
            ("Weather strategy for farmers", 2),
            ("", 0),
        ],
    )
    def test_puan(self, baslik, puan):
        assert kaynaklar.ilgi_puani(Kayit("hn", "https://a.b/1", baslik)) == puan

    @pytest.mark.parametrize("kaynak", ["x", "elle", "web", "polymarket-alan", "polymarket-surum"])
    def test_kullanicinin_ve_bekcinin_kaydi_her_zaman_elemeye_girer(self, kaynak):
        assert kaynaklar.ilgi_puani(Kayit(kaynak, "https://a.b/1", "")) == 3


class TestHn:
    def test_tarih_suzgeci_ve_alanlar(self):
        hits = {
            "hits": [
                {"objectID": "11", "created_at_i": YENI, "title": "Polymarket weather", "url": "https://blog/x"},
                {"objectID": "12", "created_at_i": ESKI, "title": "eski"},
                {"objectID": None, "created_at_i": YENI, "title": "kimliksiz"},
            ]
        }
        kayitlar, hatalar = kaynaklar.hn(SINCE, _sahte({"hn.algolia.com": hits}))
        assert hatalar == []
        assert {k.url for k in kayitlar} == {"https://news.ycombinator.com/item?id=11"}
        assert kayitlar[0].metin.endswith("https://blog/x")
        assert kayitlar[0].yayin == "2026-12-05T00:00:00Z"

    def test_bir_sorgunun_hatasi_digerlerini_durdurmaz(self):
        sayac = {"n": 0}

        def al(url: str) -> bytes:
            sayac["n"] += 1
            if sayac["n"] == 1:
                raise OSError("zaman asimi")
            return json.dumps({"hits": []}).encode()

        kayitlar, hatalar = kaynaklar.hn(SINCE, al)
        assert kayitlar == [] and len(hatalar) == 1 and "zaman asimi" in hatalar[0]
        assert sayac["n"] == len(kaynaklar.HN_SORGULARI)


class TestGithub:
    def test_depolar_ve_tarih_parametresi(self):
        istenen: list[str] = []

        def al(url: str) -> bytes:
            istenen.append(url)
            depo = {"html_url": "https://github.com/a/b", "full_name": "a/b", "description": "<b>bot</b>"}
            return json.dumps({"items": [depo]}).encode()

        kayitlar, hatalar = kaynaklar.github(SINCE, al)
        assert hatalar == [] and kayitlar[0].baslik == "a/b" and kayitlar[0].metin == "bot"
        assert all("pushed%3A%3E%3D2026-12-01" in u for u in istenen)

    def test_kendi_depomuz_atlanir(self):
        depolar = {"items": [{"html_url": "https://github.com/Talcawarrior/junbo", "full_name": "Talcawarrior/junbo"}]}
        kayitlar, hatalar = kaynaklar.github(SINCE, _sahte({"api.github.com": depolar}))
        assert kayitlar == [] and hatalar == []

    def test_surum_notlari_tarihe_gore(self):
        surumler = [
            {"html_url": "https://g/1", "tag_name": "v2", "body": "yeni alan", "published_at": "2026-12-04T10:00:00Z"},
            {"html_url": "https://g/0", "tag_name": "v1", "body": "eski", "published_at": "2026-11-01T10:00:00Z"},
        ]
        kayitlar, hatalar = kaynaklar.polymarket_surumleri(SINCE, _sahte({"releases": surumler}))
        assert hatalar == []
        assert [k.baslik for k in kayitlar] == [f"{d} v2" for d in kaynaklar.POLYMARKET_DEPOLARI]


ATOM = b"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry><id>http://arxiv.org/abs/2612.00001v1</id><published>2026-12-03T00:00:00Z</published>
    <title>Calibration of  prediction markets</title><summary>Weather derivatives &amp; markets</summary></entry>
  <entry><id>http://arxiv.org/abs/2611.00002v1</id><published>2026-11-03T00:00:00Z</published>
    <title>Eski</title><summary>x</summary></entry>
</feed>"""


def test_arxiv_atom():
    kayitlar, hatalar = kaynaklar.arxiv(SINCE, _sahte({"export.arxiv.org": ATOM}))
    assert hatalar == [] and len(kayitlar) == 1
    assert kayitlar[0].baslik == "Calibration of prediction markets"
    assert kayitlar[0].metin == "Weather derivatives & markets"


def test_arxiv_bozuk_yanit_hata_olarak_doner():
    kayitlar, hatalar = kaynaklar.arxiv(SINCE, _sahte({"export.arxiv.org": b"<bozuk"}))
    assert kayitlar == [] and len(hatalar) == 1


class TestReddit:
    def test_anahtar_yoksa_atlanir(self):
        with pytest.raises(kaynaklar.KaynakAtlandi):
            kaynaklar.reddit(SINCE, ortam={})

    def test_ayristirma(self):
        veri = {
            "data": {
                "children": [
                    {"data": {"permalink": "/r/P/comments/a/", "created_utc": YENI, "title": "t", "selftext": "s"}},
                    {"data": {"permalink": "/r/P/comments/b/", "created_utc": ESKI, "title": "eski"}},
                ]
            }
        }
        kayitlar, hatalar = kaynaklar.reddit(SINCE, getter=_sahte({"oauth.reddit.com": veri}))
        assert hatalar == []
        assert {k.url for k in kayitlar} == {"https://www.reddit.com/r/P/comments/a/"}


def test_x_metni_yazar_satirini_atar():
    html = '<blockquote><p lang="en">Buy the <a href="#">bucket</a> early</p>&mdash; Ad (@ad) <a>Dec 1</a></blockquote>'
    assert kaynaklar.x_metni("https://x.com/a/status/1", _sahte({"publish.twitter.com": {"html": html}})) == (
        "Buy the bucket early"
    )


def test_x_satirlari():
    metin = "# yorum\n\nhttps://x.com/a/status/1 sicaklik kurali\nnot-link\nhttps://ornek.com/yazi\n"
    assert kaynaklar.x_satirlari(metin) == [
        ("https://x.com/a/status/1", "sicaklik kurali"),
        ("https://ornek.com/yazi", ""),
    ]
