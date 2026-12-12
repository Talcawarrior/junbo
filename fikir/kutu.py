"""Fikir avi kutusu (2026-12-12): ``<JUNBO_DATA_DIR>/arastirma/fikir.db`` (SQLite).

Tablolar:
  kayit           : kaynaktan gelen her link (kimlik = normallestirilmis URL'in sha1'i), durum yeni|ilgisiz|red|kart
  kart            : test edilebilir hipotez; durum bekliyor|gecti|gecmedi|test_edilemez, sonuc = kapi ciktisi (JSON)
  calisma         : kaynak basina son basarili toplama (bir sonraki tur buradan devam eder; kapali kalinan
                    gunler kaybolmaz) ve son hata
  alan_goruntusu  : Polymarket alan bekcisinin gunluk alan kumeleri
Canli bot.db'ye hic yazilmaz.
"""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fikir.kaynaklar import Kayit

ILGI_ESIGI = 3
KART_TIPLERI = ("ek", "yerine")
KART_SONUCLARI = ("gecti", "gecmedi", "test_edilemez")

SEMA = """
CREATE TABLE IF NOT EXISTS kayit (
    id TEXT PRIMARY KEY,
    kaynak TEXT NOT NULL,
    url TEXT NOT NULL,
    baslik TEXT NOT NULL DEFAULT '',
    metin TEXT NOT NULL DEFAULT '',
    yayin TEXT NOT NULL DEFAULT '',
    bulundu TEXT NOT NULL,
    puan INTEGER NOT NULL,
    durum TEXT NOT NULL CHECK (durum IN ('yeni', 'ilgisiz', 'red', 'kart')),
    karar_notu TEXT NOT NULL DEFAULT '',
    karar_zamani TEXT
);
CREATE INDEX IF NOT EXISTS ix_kayit_durum ON kayit(durum);
CREATE TABLE IF NOT EXISTS kart (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kayit_id TEXT REFERENCES kayit(id),
    olusturma TEXT NOT NULL,
    baslik TEXT NOT NULL,
    iddia TEXT NOT NULL,
    test_plani TEXT NOT NULL,
    tip TEXT NOT NULL CHECK (tip IN ('ek', 'yerine')),
    durum TEXT NOT NULL DEFAULT 'bekliyor'
        CHECK (durum IN ('bekliyor', 'gecti', 'gecmedi', 'test_edilemez')),
    sonuc TEXT,
    karar_notu TEXT NOT NULL DEFAULT '',
    karar_zamani TEXT
);
CREATE TABLE IF NOT EXISTS calisma (
    kaynak TEXT PRIMARY KEY,
    son_basari TEXT,
    son_hata TEXT,
    son_hata_zamani TEXT
);
CREATE TABLE IF NOT EXISTS alan_goruntusu (
    grup TEXT NOT NULL,
    tarih TEXT NOT NULL,
    hepsinde TEXT NOT NULL,
    herhangi TEXT NOT NULL,
    PRIMARY KEY (grup, tarih)
);
"""


def _metin(zaman: datetime) -> str:
    return zaman.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def ac(yol: Path) -> sqlite3.Connection:
    """Kutuyu acar (yoksa olusturur)."""
    yol.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(yol), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.executescript(SEMA)
    return conn


def kayit_ekle(conn: sqlite3.Connection, kayit: Kayit, puan: int, simdi: datetime) -> bool:
    """Yeni ise ekler ve True doner; ayni link daha once geldiyse dokunmaz."""
    durum = "yeni" if puan >= ILGI_ESIGI else "ilgisiz"
    imlec = conn.execute(
        "INSERT OR IGNORE INTO kayit (id, kaynak, url, baslik, metin, yayin, bulundu, puan, durum) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (kayit.kimlik, kayit.kaynak, kayit.url, kayit.baslik, kayit.metin, kayit.yayin, _metin(simdi), puan, durum),
    )
    conn.commit()
    return imlec.rowcount == 1


def kayit_var_mi(conn: sqlite3.Connection, kayit: Kayit) -> bool:
    return conn.execute("SELECT 1 FROM kayit WHERE id = ?", (kayit.kimlik,)).fetchone() is not None


def son_basari(conn: sqlite3.Connection, kaynak: str) -> datetime | None:
    satir = conn.execute("SELECT son_basari FROM calisma WHERE kaynak = ?", (kaynak,)).fetchone()
    if satir is None or not satir["son_basari"]:
        return None
    return datetime.fromisoformat(satir["son_basari"].replace("Z", "+00:00"))


def basari_yaz(conn: sqlite3.Connection, kaynak: str, simdi: datetime) -> None:
    conn.execute(
        "INSERT INTO calisma (kaynak, son_basari) VALUES (?, ?) "
        "ON CONFLICT(kaynak) DO UPDATE SET son_basari = excluded.son_basari",
        (kaynak, _metin(simdi)),
    )
    conn.commit()


def hata_yaz(conn: sqlite3.Connection, kaynak: str, mesaj: str, simdi: datetime) -> None:
    conn.execute(
        "INSERT INTO calisma (kaynak, son_hata, son_hata_zamani) VALUES (?, ?, ?) "
        "ON CONFLICT(kaynak) DO UPDATE SET son_hata = excluded.son_hata, son_hata_zamani = excluded.son_hata_zamani",
        (kaynak, mesaj[:500], _metin(simdi)),
    )
    conn.commit()


def yeni_kayitlar(conn: sqlite3.Connection, limit: int = 40) -> list[dict]:
    satirlar = conn.execute(
        "SELECT id, kaynak, url, baslik, metin, yayin, puan FROM kayit WHERE durum = 'yeni' "
        "ORDER BY bulundu, id LIMIT ?",
        (limit,),
    ).fetchall()
    return [dict(s) for s in satirlar]


def kayit_reddet(conn: sqlite3.Connection, kayit_id: str, not_: str, simdi: datetime) -> bool:
    imlec = conn.execute(
        "UPDATE kayit SET durum = 'red', karar_notu = ?, karar_zamani = ? WHERE id = ? AND durum = 'yeni'",
        (not_.strip(), _metin(simdi), kayit_id),
    )
    conn.commit()
    return imlec.rowcount == 1


def kart_ac(
    conn: sqlite3.Connection,
    kayit_id: str,
    baslik: str,
    iddia: str,
    test_plani: str,
    tip: str,
    simdi: datetime,
) -> int:
    """Kaydi karta cevirir; kart kimligini dondurur. Kayit 'yeni' degilse ValueError."""
    if tip not in KART_TIPLERI:
        raise ValueError(f"tip {KART_TIPLERI} disinda: {tip}")
    if not (baslik.strip() and iddia.strip() and test_plani.strip()):
        raise ValueError("baslik, iddia ve test plani bos olamaz")
    satir = conn.execute("SELECT durum FROM kayit WHERE id = ?", (kayit_id,)).fetchone()
    if satir is None or satir["durum"] != "yeni":
        raise ValueError(f"kayit {kayit_id} yok ya da zaten karara baglanmis")
    imlec = conn.execute(
        "INSERT INTO kart (kayit_id, olusturma, baslik, iddia, test_plani, tip) VALUES (?, ?, ?, ?, ?, ?)",
        (kayit_id, _metin(simdi), baslik.strip(), iddia.strip(), test_plani.strip(), tip),
    )
    conn.execute(
        "UPDATE kayit SET durum = 'kart', karar_zamani = ? WHERE id = ?",
        (_metin(simdi), kayit_id),
    )
    conn.commit()
    return int(imlec.lastrowid or 0)


def kart_getir(conn: sqlite3.Connection, kart_id: int) -> dict | None:
    satir = conn.execute("SELECT * FROM kart WHERE id = ?", (kart_id,)).fetchone()
    return dict(satir) if satir else None


def bekleyen_kartlar(conn: sqlite3.Connection) -> list[dict]:
    satirlar = conn.execute(
        "SELECT id, kayit_id, olusturma, baslik, iddia, test_plani, tip FROM kart WHERE durum = 'bekliyor' ORDER BY id"
    ).fetchall()
    return [dict(s) for s in satirlar]


def kart_kapat(
    conn: sqlite3.Connection, kart_id: int, durum: str, sonuc: dict | None, not_: str, simdi: datetime
) -> None:
    """Karti bir kez kapatir: her kart onceden yazilmis planla TEK kez test edilir."""
    if durum not in KART_SONUCLARI:
        raise ValueError(f"durum {KART_SONUCLARI} disinda: {durum}")
    imlec = conn.execute(
        "UPDATE kart SET durum = ?, sonuc = ?, karar_notu = ?, karar_zamani = ? WHERE id = ? AND durum = 'bekliyor'",
        (
            durum,
            json.dumps(sonuc, ensure_ascii=True) if sonuc is not None else None,
            not_.strip(),
            _metin(simdi),
            kart_id,
        ),
    )
    conn.commit()
    if imlec.rowcount != 1:
        raise ValueError(f"kart {kart_id} yok ya da zaten kapanmis")


def son_alanlar(conn: sqlite3.Connection, grup: str, tarih: str) -> tuple[set[str], set[str]] | None:
    """``tarih``ten ONCEKI son alan goruntusu (ayni gun iki kez calisinca dunle kiyaslansin)."""
    satir = conn.execute(
        "SELECT hepsinde, herhangi FROM alan_goruntusu WHERE grup = ? AND tarih < ? ORDER BY tarih DESC LIMIT 1",
        (grup, tarih),
    ).fetchone()
    if satir is None:
        return None
    return set(json.loads(satir["hepsinde"])), set(json.loads(satir["herhangi"]))


def alan_yaz(conn: sqlite3.Connection, grup: str, tarih: str, hepsinde: set[str], herhangi: set[str]) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO alan_goruntusu (grup, tarih, hepsinde, herhangi) VALUES (?, ?, ?, ?)",
        (grup, tarih, json.dumps(sorted(hepsinde)), json.dumps(sorted(herhangi))),
    )
    conn.commit()


def ozet(conn: sqlite3.Connection) -> dict:
    kayit_durum = Counter(
        {s["durum"]: s["n"] for s in conn.execute("SELECT durum, count(*) n FROM kayit GROUP BY durum")}
    )
    kart_durum = Counter(
        {s["durum"]: s["n"] for s in conn.execute("SELECT durum, count(*) n FROM kart GROUP BY durum")}
    )
    calisma = {s["kaynak"]: dict(s) for s in conn.execute("SELECT * FROM calisma ORDER BY kaynak")}
    return {"kayit": dict(kayit_durum), "kart": dict(kart_durum), "calisma": calisma}


def haftalik_metin(conn: sqlite3.Connection, bitis: datetime) -> str:
    """Son 7 gunun ozeti (bildirim YOK; kullanici isterse bakar)."""
    bas = _metin(bitis - timedelta(days=7))
    son = _metin(bitis)
    satirlar = [f"# Fikir avi haftalik ozet ({bas[:10]} - {son[:10]})", ""]
    kaynaklar = conn.execute(
        "SELECT kaynak, count(*) n, sum(durum != 'ilgisiz') ilgili FROM kayit "
        "WHERE bulundu >= ? AND bulundu <= ? GROUP BY kaynak ORDER BY kaynak",
        (bas, son),
    ).fetchall()
    satirlar.append("## Kaynaklar")
    satirlar += [f"- {s['kaynak']}: {s['n']} kayit, {s['ilgili']} elemeye girdi" for s in kaynaklar] or ["- kayit yok"]
    satirlar += ["", "## Elenen kayitlar"]
    elenen = conn.execute(
        "SELECT kaynak, baslik, url, karar_notu FROM kayit WHERE durum = 'red' AND karar_zamani >= ? "
        "AND karar_zamani <= ? ORDER BY karar_zamani",
        (bas, son),
    ).fetchall()
    satirlar += [f"- [{s['kaynak']}] {s['baslik'] or s['url']} - {s['karar_notu']} ({s['url']})" for s in elenen] or [
        "- yok"
    ]
    satirlar += ["", "## Test edilen kartlar"]
    kartlar = conn.execute(
        "SELECT id, baslik, durum, sonuc, karar_notu FROM kart WHERE karar_zamani >= ? AND karar_zamani <= ? "
        "ORDER BY id",
        (bas, son),
    ).fetchall()
    for k in kartlar:
        ek = ""
        if k["sonuc"]:
            metrik = json.loads(k["sonuc"]).get("metrikler", {})
            ek = f" (islem {metrik.get('islem')}, PnL {metrik.get('pnl')}, ROI {metrik.get('roi')})"
        satirlar.append(f"- #{k['id']} {k['baslik']}: {k['durum']}{ek} {k['karar_notu']}".rstrip())
    if not kartlar:
        satirlar.append("- yok")
    bekleyen = conn.execute("SELECT count(*) FROM kart WHERE durum = 'bekliyor'").fetchone()[0]
    satirlar += ["", f"Bekleyen kart: {bekleyen}"]
    hatalar = conn.execute(
        "SELECT kaynak, son_hata, son_hata_zamani FROM calisma WHERE son_hata_zamani >= ? ORDER BY kaynak", (bas,)
    ).fetchall()
    if hatalar:
        satirlar += ["", "## Kaynak hatalari"]
        satirlar += [f"- {h['kaynak']} ({h['son_hata_zamani']}): {h['son_hata']}" for h in hatalar]
    return "\n".join(satirlar) + "\n"
