"""fikir/calistir.py: komut satiri akisi (ag yok; gecici dizin ve DB'ler)."""

from __future__ import annotations

import json
import py_compile
import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from fikir import calistir, kaynaklar, kutu
from fikir.kaynaklar import Kayit

SIMDI = datetime(2026, 12, 12, 6, tzinfo=timezone.utc)
SEHIRLER = ["EGLC", "LFPB", "RJTT", "KLGA", "SBGR"]


@pytest.fixture
def dizin(tmp_path, monkeypatch):
    monkeypatch.setenv("FIKIR_DIZINI", str(tmp_path / "arastirma"))
    monkeypatch.setattr(calistir, "_env_yukle", lambda: None)
    return tmp_path / "arastirma"


def _cikti(capsys):
    return json.loads(capsys.readouterr().out)


def _toplayici(kayitlar=(), hatalar=()):
    istenen: list = []

    def topla(since):
        istenen.append(since)
        return list(kayitlar), list(hatalar)

    topla.istenen = istenen  # type: ignore[attr-defined]
    return topla


def _islemler_yaz(yol: Path) -> None:
    islemler = [
        {
            "gun": (date(2026, 11, 12) + timedelta(days=i)).isoformat(),
            "sehir": sehir,
            "kaynak": None,
            "pnl": 0.4 if (i + j) % 3 else -0.5,
            "stake": 3.0,
        }
        for i in range(30)
        for j, sehir in enumerate(SEHIRLER)
    ]
    yol.parent.mkdir(parents=True, exist_ok=True)
    yol.write_text(json.dumps(islemler), encoding="utf-8")


def test_topla_pencereleri_ve_atlanan_kaynak(dizin):
    conn = kutu.ac(dizin / "fikir.db")
    ilgili = Kayit("hn", "https://news.ycombinator.com/item?id=1", "Polymarket weather bot")
    ilgisiz = Kayit("hn", "https://news.ycombinator.com/item?id=2", "Rust compiler")
    iyi = _toplayici([ilgili, ilgisiz])
    kotu = _toplayici([], ["github/q: OSError"])

    def atlanan(since):
        raise kaynaklar.KaynakAtlandi("anahtar yok")

    ozet = calistir._topla(conn, SIMDI, {"hn": iyi, "github": kotu, "reddit": atlanan})
    assert ozet["hn"] == {"bulunan": 2, "yeni": 2, "hata": []}
    assert ozet["reddit"] == {"atlandi": "anahtar yok"}
    assert ozet["elemede"] == 1
    ilk = SIMDI - timedelta(days=calistir.ILK_PENCERE_GUN) - calistir.ORTUSME
    assert iyi.istenen == [ilk]
    assert (dizin / "x_gelen.txt").exists()

    sonra = SIMDI + timedelta(days=1)
    calistir._topla(conn, sonra, {"hn": iyi, "github": kotu})
    assert iyi.istenen[-1] == SIMDI - calistir.ORTUSME  # son basaridan devam
    assert kotu.istenen[-1] == sonra - timedelta(days=calistir.ILK_PENCERE_GUN) - calistir.ORTUSME  # hata: ilerlemez
    conn.close()


def test_x_gelen_dosyasi_bir_kez_islenir(dizin, monkeypatch):
    conn = kutu.ac(dizin / "fikir.db")
    (dizin / "x_gelen.txt").write_text(
        "https://twitter.com/a/status/1?s=20 sicaklik kurali\nhttps://ornek.com/yazi\n", encoding="utf-8"
    )
    cagri: list[str] = []

    def sahte_x_metni(url, getter=None):
        cagri.append(url)
        return "Buy NO early"

    monkeypatch.setattr(kaynaklar, "x_metni", sahte_x_metni)
    ozet = calistir._topla(conn, SIMDI, {})
    assert ozet["x_gelen"] == {"yeni": 2, "hata": []}
    yeni = {k["kaynak"]: k for k in kutu.yeni_kayitlar(conn)}
    assert yeni["x"]["metin"] == "Buy NO early | kullanici notu: sicaklik kurali"
    assert yeni["elle"]["url"] == "https://ornek.com/yazi"
    calistir._topla(conn, SIMDI, {})
    assert cagri == ["https://twitter.com/a/status/1?s=20"]
    conn.close()


def test_cli_akisi(dizin, capsys):
    assert calistir.main(["ekle", "https://ornek.com/fikir", "--kaynak", "web", "--baslik", "Polymarket edge"]) == 0
    kayit = _cikti(capsys)["kayit"]
    assert calistir.main(["ekle", "https://ornek.com/fikir?utm_source=x", "--kaynak", "web"]) == 0
    assert _cikti(capsys)["yeni"] is False
    assert calistir.main(["yeni"]) == 0
    assert [k["id"] for k in _cikti(capsys)] == [kayit]

    iddia = 'Uc kovada "NO" kazanir \\ $ ve """ tirnak'
    assert (
        calistir.main(
            ["kart", kayit, "--baslik", "Erken NO", "--iddia", iddia, "--test-plani", "12 UTC", "--tip", "ek"]
        )
        == 0
    )
    kart = _cikti(capsys)
    deneme = Path(kart["deneme"])
    py_compile.compile(str(deneme), doraise=True)  # sablon her kart metninde gecerli Python
    assert "veri.ilk_fiyat" in deneme.read_text(encoding="utf-8")
    assert calistir.main(["kartlar"]) == 0
    assert [k["id"] for k in _cikti(capsys)] == [kart["kart"]]

    _islemler_yaz(dizin / "islemler.json")
    komut = ["sonuc", str(kart["kart"]), "--islemler", str(dizin / "islemler.json"), "--taban", "yok"]
    assert calistir.main(komut) == 0
    sonuc = _cikti(capsys)
    assert sonuc["gecti"] is True and sonuc["islem"] == 150 and sonuc["kalan_kontroller"] == []
    assert Path(sonuc["rapor"]).read_text(encoding="utf-8").startswith(f"# Kart #{kart['kart']}: Erken NO")
    assert calistir.main(komut) == 2  # her kart bir kez test edilir
    assert "zaten" in _cikti(capsys)["hata"]

    assert calistir.main(["haftalik"]) == 0
    assert "Erken NO: gecti" in Path(_cikti(capsys)["dosya"]).read_text(encoding="utf-8")
    assert calistir.main(["durum"]) == 0
    assert _cikti(capsys)["kart"] == {"gecti": 1}


def test_red_ve_test_edilemez(dizin, capsys):
    kimlikler = []
    for url in ("https://ornek.com/a", "https://ornek.com/b"):
        assert calistir.main(["ekle", url, "--kaynak", "web", "--baslik", "polymarket weather"]) == 0
        kimlikler.append(_cikti(capsys)["kayit"])
    assert calistir.main(["red", kimlikler[0], "--not", "veri yok"]) == 0
    assert _cikti(capsys) == {"kayit": kimlikler[0], "durum": "red"}
    assert calistir.main(["red", kimlikler[0], "--not", "tekrar"]) == 2
    _cikti(capsys)
    assert (
        calistir.main(["kart", kimlikler[1], "--baslik", "B", "--iddia", "I", "--test-plani", "P", "--tip", "ek"]) == 0
    )
    kart_id = _cikti(capsys)["kart"]
    assert calistir.main(["test-edilemez", str(kart_id), "--not", "Ekim boslugu"]) == 0
    assert _cikti(capsys)["durum"] == "test_edilemez"


def test_gecersiz_islem_dosyasi_karti_kapatmaz(dizin, capsys):
    assert calistir.main(["ekle", "https://ornek.com/c", "--kaynak", "web", "--baslik", "x"]) == 0
    kayit = _cikti(capsys)["kayit"]
    assert calistir.main(["kart", kayit, "--baslik", "B", "--iddia", "I", "--test-plani", "P", "--tip", "ek"]) == 0
    kart_id = _cikti(capsys)["kart"]
    yol = dizin / "bozuk.json"
    yol.write_text(json.dumps([{"gun": "2026-12-01", "stake": 3}]), encoding="utf-8")
    assert calistir.main(["sonuc", str(kart_id), "--islemler", str(yol), "--taban", "yok"]) == 2
    assert "gecersiz" in _cikti(capsys)["hata"]
    assert calistir.main(["kartlar"]) == 0
    assert [k["id"] for k in _cikti(capsys)] == [kart_id]


def test_yerine_karti_canli_tabanla_kiyaslanir(dizin, capsys, tmp_path, monkeypatch):
    bot = tmp_path / "bot.db"
    c = sqlite3.connect(bot)
    c.executescript(
        "CREATE TABLE weather_markets (id TEXT, target_date TEXT);"
        "CREATE TABLE bets (id INTEGER PRIMARY KEY, market_id TEXT, order_id TEXT, status TEXT, realized_pnl REAL,"
        " pnl REAL);"
    )
    for i in range(30):
        gun = (date(2026, 11, 12) + timedelta(days=i)).isoformat()
        c.execute("INSERT INTO weather_markets VALUES (?, ?)", (f"m{i}", f"{gun} 12:00:00.000000"))
        c.execute(
            "INSERT INTO bets (market_id, order_id, status, realized_pnl) VALUES (?, ?, 'lost', -1.0)",
            (f"m{i}", f"metar_m{i}"),
        )
    c.commit()
    c.close()
    monkeypatch.setenv("JUNBO_BOT_DB", str(bot))

    assert calistir.main(["ekle", "https://ornek.com/d", "--kaynak", "web", "--baslik", "x"]) == 0
    kayit = _cikti(capsys)["kayit"]
    assert calistir.main(["kart", kayit, "--baslik", "B", "--iddia", "I", "--test-plani", "P", "--tip", "yerine"]) == 0
    kart_id = _cikti(capsys)["kart"]
    _islemler_yaz(dizin / "islemler.json")
    assert calistir.main(["sonuc", str(kart_id), "--islemler", str(dizin / "islemler.json")]) == 0
    sonuc = _cikti(capsys)
    assert sonuc["gecti"] is True, sonuc
    conn = kutu.ac(dizin / "fikir.db")
    kart = json.loads(kutu.kart_getir(conn, kart_id)["sonuc"])
    conn.close()
    # 2026-11-17 kirli gun: tabanda yok, ortak gun 29
    taban = kart["metrikler"]["taban"]
    assert taban["ortak_gun"] == 29 and taban["taban_pnl"] == -29.0
    assert kart["kontroller"]["tabandan_iyi"]["gecti"] is True
