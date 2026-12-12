"""Fikir avi komut satiri (2026-12-12). Zamanlanmis Claude gorevi bunu cagirir; ciktilar JSON (ASCII).

  python fikir/calistir.py topla                      # kaynaklar + x_gelen.txt + alan bekcisi
  python fikir/calistir.py yeni                       # elemeyi bekleyen kayitlar
  python fikir/calistir.py red <kayit> --not "..."
  python fikir/calistir.py kart <kayit> --baslik .. --iddia .. --test-plani .. --tip ek|yerine
  python fikir/calistir.py ekle <url> --kaynak web|x|elle [--baslik ..] [--metin ..]
  python fikir/calistir.py kartlar                    # test bekleyen kartlar
  python fikir/calistir.py sonuc <kart> --islemler <json> [--taban canli|yok]
  python fikir/calistir.py test-edilemez <kart> --not "..."
  python fikir/calistir.py haftalik                   # ozet dosyasi (bildirim yok)
  python fikir/calistir.py durum
Veri: <JUNBO_DATA_DIR>/arastirma/ (FIKIR_DIZINI ile degistirilebilir). Canli bota ve bot.db'ye yazmaz.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import string
import sys
import urllib.parse
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from fikir import kapi, kaynaklar, kutu  # noqa: E402
from fikir.kaynaklar import Getter, Kayit  # noqa: E402

ILK_PENCERE_GUN = 14  # ilk calismada geriye bakilan gun
ORTUSME = timedelta(hours=6)  # pencereler ust uste biner; tekrarlar kimlikle elenir
EMIR_DEFTERI_KESINTISIZ = date(2026, 11, 12)  # bosluk (2026-09-28 -> 11-11) sonrasi ilk tam gun
Toplayici = Callable[[datetime], tuple[list[Kayit], list[str]]]
TOPLAYICILAR: dict[str, Toplayici] = {
    "hn": kaynaklar.hn,
    "github": kaynaklar.github,
    "polymarket-surum": kaynaklar.polymarket_surumleri,
    "arxiv": kaynaklar.arxiv,
    "reddit": kaynaklar.reddit,
}

_SABLON = string.Template(
    '''"""Kart #$kart_id: $baslik

Iddia: $iddia
Test plani: $test_plani
Tip: $tip (ek = mevcut METAR-peak'e ek strateji; yerine = onun yerine; yerine ise canli tabani yenmeli)

KURALLAR (GELISTIRICI_NOTLARI 12.11) - bu dosya repo DISINDA calisir:
  - Veri yalniz fikir.veri ile ve SALT OKUNUR; canli bota ve bot.db'ye yazma, emir yok.
  - Dolum: karar anindan SONRA kaydedilen ilk emir defteri fiyati (veri.ilk_fiyat). Tahmin ve METAR yalniz
    o ana kadar sisteme dusmus olanlar (veri.tahminler / veri.metar, `an` parametresi).
  - Parametreler asagida SABIT; sonuca bakip parametre arama YAPMA. Gerekirse ilk yarida sec, ikinci
    yarida test et ve yalniz ikinci yarinin islemlerini yaz.
  - Kirli gunler (veri.KIRLI_GUNLER) veri katmaninda haric; emir defteri boslugu: veri.EMIR_DEFTERI_BOSLUGU.
Yardimcilar: veri.marketler, veri.kovada_mi, veri.ilk_fiyat, veri.yerel_gun_araligi, veri.metar,
  veri.tahminler, veri.gecmis_hatalar, veri.islem_pnl, veri.canli_metar_gunluk.
Cikti: islemler.json = [{"gun", "sehir", "kaynak", "pnl", "stake"}]
  -> python fikir/calistir.py sonuc $kart_id --islemler "<bu klasor>/islemler.json"
"""

import json
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, r"$repo")
from fikir import veri  # noqa: E402

BAS, SON = "$bas", "$son"
STAKE = 3.0
KLASOR = Path(__file__).resolve().parent


def strateji(bot, ob):
    islemler = []
    for m in veri.marketler(bot, BAS, SON):
        # ORNEK karar ani: hedef gunun 12:00 UTC'si. Kartin kuralina gore degistir.
        an = datetime.fromisoformat(m["gun"] + "T12:00:00")
        giris = False  # <- kartin kurali (or. veri.tahminler(bot, m["istasyon"], m["gun"], an))
        if not giris:
            continue
        dolum = veri.ilk_fiyat(ob, m["id"], an, taraf="YES")
        if dolum is None:
            continue
        fiyat, _ = dolum
        islemler.append(
            {
                "gun": m["gun"],
                "sehir": m["istasyon"],
                "kaynak": None,
                "stake": STAKE,
                "pnl": veri.islem_pnl(STAKE, fiyat, kazandi=m["yes_kazandi"]),
            }
        )
    return islemler


if __name__ == "__main__":
    bot, ob = veri.bot_db(), veri.orderbook_db()
    sonuc = strateji(bot, ob)
    (KLASOR / "islemler.json").write_text(json.dumps(sonuc), encoding="utf-8")
    print(len(sonuc), "islem ->", KLASOR / "islemler.json")
'''
)


def _dizin() -> Path:
    ozel = os.getenv("FIKIR_DIZINI")
    if ozel:
        return Path(ozel)
    from utils.db_paths import get_data_dir

    return Path(get_data_dir()) / "arastirma"


def _env_yukle() -> None:
    """Kullanicinin .env'i (istege bagli REDDIT_CLIENT_ID / REDDIT_CLIENT_SECRET)."""
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    load_dotenv(_REPO_ROOT / ".env", override=False)


def _yaz(veri: object) -> None:
    print(json.dumps(veri, ensure_ascii=True, indent=1, default=str))


def _ekle(conn: sqlite3.Connection, kayit: Kayit, simdi: datetime) -> bool:
    return kutu.kayit_ekle(conn, kayit, kaynaklar.ilgi_puani(kayit), simdi)


def _x_linki_mi(url: str) -> bool:
    host = urllib.parse.urlsplit(url).netloc.lower().removeprefix("www.")
    return host in ("x.com", "twitter.com", "mobile.twitter.com", "mobile.x.com")


def _x_metni_dene(url: str, not_: str, getter: Getter | None, hatalar: list[str]) -> str:
    try:
        metin = kaynaklar.x_metni(url) if getter is None else kaynaklar.x_metni(url, getter)
    except Exception as e:  # noqa: BLE001 - metin alinamazsa kullanici notu yine elemeye girer
        hatalar.append(f"x/{url}: {type(e).__name__}: {e}"[:300])
        metin = "(paylasim metni alinamadi)"
    return f"{metin} | kullanici notu: {not_}" if not_ else metin


def _x_dosyasi(conn: sqlite3.Connection, simdi: datetime, getter: Getter | None = None) -> dict:
    """``x_gelen.txt``: kullanicinin ekledigi linkler (her satir 'URL [not]'); her link bir kez islenir."""
    yol = _dizin() / "x_gelen.txt"
    if not yol.exists():
        yol.parent.mkdir(parents=True, exist_ok=True)
        yol.write_text(
            "# Fikir avi gelen kutusu: her satira bir link, istege bagli bir bosluktan sonra not.\n"
            "# Ornek: https://x.com/kullanici/status/123 sicaklik marketinde yeni giris kurali\n",
            encoding="utf-8",
        )
        return {"yeni": 0, "hata": []}
    yeni = 0
    hatalar: list[str] = []
    for url, not_ in kaynaklar.x_satirlari(yol.read_text(encoding="utf-8")):
        kaynak = "x" if _x_linki_mi(url) else "elle"
        kayit = Kayit(kaynak, url, not_[:200] or ("X paylasimi" if kaynak == "x" else url))
        if kutu.kayit_var_mi(conn, kayit):
            continue
        kayit.metin = _x_metni_dene(url, not_, getter, hatalar) if kaynak == "x" else not_
        yeni += int(_ekle(conn, kayit, simdi))
    return {"yeni": yeni, "hata": hatalar}


def _alan_bekcisi(conn: sqlite3.Connection, simdi: datetime) -> dict:
    from fikir import alanlar, veri

    try:
        bot = veri.bot_db()
    except Exception as e:  # noqa: BLE001
        return {"hata": [f"bot.db: {type(e).__name__}: {e}"[:300]]}
    try:
        bulunan, hatalar = alanlar.gozle(conn, bot, simdi)
    except Exception as e:  # noqa: BLE001 - bekci cokerse toplama yine tamamlanir
        bulunan, hatalar = [], [f"alan: {type(e).__name__}: {e}"[:300]]
    finally:
        bot.close()
    yeni = sum(int(_ekle(conn, k, simdi)) for k in bulunan)
    return {"degisim": len(bulunan), "yeni": yeni, "hata": hatalar}


def _topla(
    conn: sqlite3.Connection,
    simdi: datetime,
    toplayicilar: dict[str, Toplayici] | None = None,
    x_getter: Getter | None = None,
    bekci: Callable[[sqlite3.Connection, datetime], dict] | None = None,
) -> dict:
    """Her kaynak son basarili turundan beri toplanir; hata varsa pencere ilerlemez (sonraki tur telafi eder)."""
    ozet: dict[str, object] = {}
    for ad, toplayici in (TOPLAYICILAR if toplayicilar is None else toplayicilar).items():
        since = (kutu.son_basari(conn, ad) or simdi - timedelta(days=ILK_PENCERE_GUN)) - ORTUSME
        try:
            bulunan, hatalar = toplayici(since)
        except kaynaklar.KaynakAtlandi as e:
            ozet[ad] = {"atlandi": str(e)}
            continue
        except Exception as e:  # noqa: BLE001 - bir kaynagin cokmesi digerlerini durdurmaz
            bulunan, hatalar = [], [f"{ad}: {type(e).__name__}: {e}"[:300]]
        yeni = sum(int(_ekle(conn, k, simdi)) for k in bulunan)
        if hatalar:
            kutu.hata_yaz(conn, ad, " | ".join(hatalar), simdi)
        else:
            kutu.basari_yaz(conn, ad, simdi)
        ozet[ad] = {"bulunan": len(bulunan), "yeni": yeni, "hata": hatalar}
    ozet["x_gelen"] = _x_dosyasi(conn, simdi, x_getter)
    if bekci is not None:
        ozet["polymarket-alan"] = bekci(conn, simdi)
    ozet["elemede"] = len(kutu.yeni_kayitlar(conn, limit=1000))
    return ozet


def _guvenli(metin: str) -> str:
    """Kart metnini sablonun docstring'ine guvenle yerlestir."""
    return metin.replace("\\", "/").replace('"""', "'''").replace("$", "USD ").strip()


def _kart(
    conn: sqlite3.Connection, kayit_id: str, baslik: str, iddia: str, plan: str, tip: str, simdi: datetime
) -> dict:
    kart_id = kutu.kart_ac(conn, kayit_id, baslik, iddia, plan, tip, simdi)
    kart = kutu.kart_getir(conn, kart_id) or {}
    klasor = _dizin() / "kartlar" / f"{kart_id:04d}"
    klasor.mkdir(parents=True, exist_ok=True)
    (klasor / "kart.json").write_text(json.dumps(kart, ensure_ascii=True, indent=1), encoding="utf-8")
    son = simdi.astimezone(timezone.utc).date() - timedelta(days=2)
    deneme = klasor / "deneme.py"
    if not deneme.exists():
        deneme.write_text(
            _SABLON.substitute(
                kart_id=kart_id,
                baslik=_guvenli(baslik),
                iddia=_guvenli(iddia),
                test_plani=_guvenli(plan),
                tip=tip,
                repo=str(_REPO_ROOT),
                bas=EMIR_DEFTERI_KESINTISIZ.isoformat(),
                son=son.isoformat(),
            ),
            encoding="utf-8",
        )
    return {"kart": kart_id, "klasor": str(klasor), "deneme": str(deneme)}


def _islemleri_oku(yol: str) -> list[dict]:
    islemler = json.loads(Path(yol).read_text(encoding="utf-8"))
    if not isinstance(islemler, list):
        raise ValueError("islemler.json bir liste olmali")
    for i, islem in enumerate(islemler):
        if not isinstance(islem, dict):
            raise ValueError(f"islem {i} sozluk degil")
        try:
            date.fromisoformat(str(islem["gun"])[:10])
            float(islem["pnl"])
            if float(islem.get("stake") or 0.0) < 0:
                raise ValueError("negatif stake")
        except (KeyError, TypeError, ValueError) as e:
            raise ValueError(f"islem {i} gecersiz ({e}): {islem}") from e
    return islemler


def _sonuc(conn: sqlite3.Connection, kart_id: int, islemler_yolu: str, taban: str, simdi: datetime) -> dict:
    kart = kutu.kart_getir(conn, kart_id)
    if kart is None or kart["durum"] != "bekliyor":
        raise ValueError(f"kart {kart_id} yok ya da zaten sonuclandi (her kart bir kez test edilir)")
    islemler = _islemleri_oku(islemler_yolu)
    taban_gunluk = None
    if taban == "canli" and islemler:
        from fikir import veri

        gunler = sorted(str(i["gun"])[:10] for i in islemler)
        bot = veri.bot_db()
        try:
            taban_gunluk = veri.canli_metar_gunluk(bot, gunler[0], gunler[-1])
        finally:
            bot.close()
    sonuc = kapi.degerlendir(islemler, taban_gunluk, tip=kart["tip"])
    klasor = _dizin() / "kartlar" / f"{kart_id:04d}"
    klasor.mkdir(parents=True, exist_ok=True)
    rapor = klasor / "rapor.md"
    rapor.write_text(kapi.rapor_md(kart, sonuc), encoding="utf-8")
    kutu.kart_kapat(conn, kart_id, "gecti" if sonuc["gecti"] else "gecmedi", sonuc, "", simdi)
    m = sonuc["metrikler"]
    return {
        "kart": kart_id,
        "baslik": kart["baslik"],
        "gecti": sonuc["gecti"],
        "islem": m["islem"],
        "pnl": m["pnl"],
        "roi": m["roi"],
        "kalan_kontroller": [ad for ad, k in sonuc["kontroller"].items() if not k["gecti"]],
        "rapor": str(rapor),
    }


def _komut(args: argparse.Namespace, conn: sqlite3.Connection, simdi: datetime) -> object:
    if args.komut == "topla":
        return _topla(conn, simdi, bekci=None if args.alan_bekcisi_yok else _alan_bekcisi)
    if args.komut == "yeni":
        return [{**k, "metin": k["metin"][:1500]} for k in kutu.yeni_kayitlar(conn)]
    if args.komut == "red":
        if not kutu.kayit_reddet(conn, args.kayit, args.not_, simdi):
            raise ValueError(f"kayit {args.kayit} yok ya da zaten karara baglanmis")
        return {"kayit": args.kayit, "durum": "red"}
    if args.komut == "kart":
        return _kart(conn, args.kayit, args.baslik, args.iddia, args.test_plani, args.tip, simdi)
    if args.komut == "ekle":
        kayit = Kayit(args.kaynak, args.url, args.baslik or args.url, args.metin)
        if args.kaynak == "x" and not args.metin and not kutu.kayit_var_mi(conn, kayit):
            hatalar: list[str] = []
            kayit.metin = _x_metni_dene(args.url, "", None, hatalar)
        return {"kayit": kayit.kimlik, "yeni": _ekle(conn, kayit, simdi)}
    if args.komut == "kartlar":
        return [{**k, "klasor": str(_dizin() / "kartlar" / f"{k['id']:04d}")} for k in kutu.bekleyen_kartlar(conn)]
    if args.komut == "sonuc":
        return _sonuc(conn, args.kart, args.islemler, args.taban, simdi)
    if args.komut == "test-edilemez":
        kutu.kart_kapat(conn, args.kart, "test_edilemez", None, args.not_, simdi)
        return {"kart": args.kart, "durum": "test_edilemez"}
    if args.komut == "haftalik":
        yol = _dizin() / "haftalik" / f"{simdi.date().isoformat()}.md"
        yol.parent.mkdir(parents=True, exist_ok=True)
        yol.write_text(kutu.haftalik_metin(conn, simdi), encoding="utf-8")
        return {"dosya": str(yol)}
    return {**kutu.ozet(conn), "dizin": str(_dizin())}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Fikir avi: kaynak taramasi, hipotez karti, karar kapisi")
    alt = ap.add_subparsers(dest="komut", required=True)
    alt.add_parser("topla").add_argument("--alan-bekcisi-yok", action="store_true")
    alt.add_parser("yeni")
    p = alt.add_parser("red")
    p.add_argument("kayit")
    p.add_argument("--not", dest="not_", required=True)
    p = alt.add_parser("kart")
    p.add_argument("kayit")
    p.add_argument("--baslik", required=True)
    p.add_argument("--iddia", required=True)
    p.add_argument("--test-plani", required=True)
    p.add_argument("--tip", choices=kutu.KART_TIPLERI, required=True)
    p = alt.add_parser("ekle")
    p.add_argument("url")
    p.add_argument("--kaynak", choices=("web", "x", "elle"), default="elle")
    p.add_argument("--baslik", default="")
    p.add_argument("--metin", default="")
    alt.add_parser("kartlar")
    p = alt.add_parser("sonuc")
    p.add_argument("kart", type=int)
    p.add_argument("--islemler", required=True)
    p.add_argument("--taban", choices=("canli", "yok"), default="canli")
    p = alt.add_parser("test-edilemez")
    p.add_argument("kart", type=int)
    p.add_argument("--not", dest="not_", required=True)
    alt.add_parser("haftalik")
    alt.add_parser("durum")
    args = ap.parse_args(argv)

    _env_yukle()
    simdi = datetime.now(timezone.utc)
    conn = kutu.ac(_dizin() / "fikir.db")
    try:
        cikti = _komut(args, conn, simdi)
    except ValueError as e:
        _yaz({"hata": str(e)})
        return 2
    finally:
        conn.close()
    _yaz(cikti)
    return 0


if __name__ == "__main__":
    sys.exit(main())
