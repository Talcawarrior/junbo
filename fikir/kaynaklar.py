"""Fikir avi kaynak toplayicilari (2026-12-12): yalniz standart kutuphane.

Her toplayici ``(kayitlar, hatalar)`` dondurur; bir sorgunun hatasi digerlerini durdurmaz.
Kod indirmez ve calistirmaz; yalniz baslik ve ozet metni okur. Yazar adi saklanmaz.

Kaynaklar ve sinirlari:
  - Hacker News (Algolia), GitHub arama + Polymarket istemci surum notlari, arXiv: anahtarsiz.
  - Reddit: anahtarsiz erisim bu makineden engelli (2026-12-12 olcum: API 403, RSS 429). Kullanici
    ``.env``'e kendi ucretsiz uygulama anahtarini (REDDIT_CLIENT_ID / REDDIT_CLIENT_SECRET) koyarsa
    resmi API kullanilir; yoksa kaynak atlanir (hata sayilmaz).
  - X: ucretsiz okuma API'si yok; giris duvarini ya da bot korumasini asmak kurallara aykiri.
    Kullanici linkleri ``x_gelen.txt``'e yazar; metin resmi oEmbed ucundan alinir.
"""

from __future__ import annotations

import base64
import hashlib
import html
import json
import os
import re
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone

USER_AGENT = "junbo-fikir/1.0 (arastirma, yalniz okuma)"
ZAMAN_ASIMI = 20
METIN_SINIRI = 4000

Getter = Callable[[str], bytes]

REDDIT_SORGULARI: dict[str, str] = {
    "Polymarket": "weather OR temperature OR strategy OR bot OR model",
    "PredictionMarkets": "weather OR temperature OR polymarket OR strategy",
    "Kalshi": "weather OR temperature OR strategy",
    "algotrading": 'polymarket OR kalshi OR "prediction market"',
    "quant": 'polymarket OR kalshi OR "prediction market"',
}
HN_SORGULARI = ("polymarket", "kalshi", "prediction market", "weather trading")
GITHUB_SORGULARI = ("polymarket weather", "polymarket temperature", "kalshi weather", "prediction market weather")
POLYMARKET_DEPOLARI = ("Polymarket/py-clob-client", "Polymarket/clob-client")
ARXIV_SORGUSU = (
    'abs:"prediction market" OR abs:"prediction markets" OR abs:"weather derivative" OR abs:"weather derivatives"'
)

# Ilgi puani: guclu terim 2, konu 1, strateji 1. Esik 3 = guclu terim + (konu ya da strateji).
GUCLU_TERIMLER = (
    "polymarket",
    "kalshi",
    "prediction market",
    "metar",
    "weather market",
    "temperature market",
    "weather derivative",
    "weather bet",
)
KONU_TERIMLERI = (
    "weather",
    "temperature",
    "forecast",
    "nws",
    "ecmwf",
    "gfs",
    "ensemble",
    "meteo",
    "climate",
    "celsius",
    "fahrenheit",
)
STRATEJI_TERIMLERI = (
    "strategy",
    "edge",
    "backtest",
    "bot",
    "arbitrage",
    "market making",
    "market-making",
    "liquidity",
    "model",
    "formula",
    "calibrat",
    "mispric",
    "alpha",
    "profit",
    "kelly",
    "signal",
    "spread",
    "fee",
    "pricing",
)
# Kendi depomuz GitHub aramasinda cikar; fikir kaynagi degildir.
KENDI_DEPOLARIMIZ = frozenset({"talcawarrior/junbo"})
# Kullanicinin ya da bekcinin getirdigi kayit her zaman elemeye girer.
HER_ZAMAN_BAKILAN = ("x", "elle", "web", "polymarket-alan", "polymarket-surum")


class KaynakAtlandi(Exception):
    """Kaynak bilerek calistirilmadi (or. Reddit anahtari yok); hata sayilmaz."""


@dataclass
class Kayit:
    kaynak: str
    url: str
    baslik: str
    metin: str = ""
    yayin: str = ""  # ISO-8601 UTC; bilinmiyorsa bos

    @property
    def kimlik(self) -> str:
        return hashlib.sha1(_normal_url(self.url).encode("utf-8")).hexdigest()[:16]


_IZLEME_PARAMETRESI = re.compile(r"^(utm_.*|ref|ref_src|ref_url|s|si|t|fbclid|igshid|share_id)$")


def _normal_url(url: str) -> str:
    """Ayni icerigin farkli linklerini tek kimlige indirger (izleme parametreleri, www, twitter.com)."""
    parcalar = urllib.parse.urlsplit(url.strip())
    host = parcalar.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    if host in ("twitter.com", "mobile.twitter.com", "mobile.x.com"):
        host = "x.com"
    if host == "x.com":
        sorgu = ""
    else:
        sorgu = urllib.parse.urlencode(
            [(k, v) for k, v in urllib.parse.parse_qsl(parcalar.query) if not _IZLEME_PARAMETRESI.match(k)]
        )
    yol = parcalar.path.rstrip("/") or "/"
    return urllib.parse.urlunsplit(((parcalar.scheme or "https").lower(), host, yol, sorgu, ""))


def _get(url: str, basliklar: Mapping[str, str] | None = None) -> bytes:
    istek = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **(basliklar or {})})
    with urllib.request.urlopen(istek, timeout=ZAMAN_ASIMI) as yanit:
        return yanit.read()


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _zaman(iso: str) -> datetime:
    """ISO-8601 metni (Z ya da +00:00) -> UTC'li datetime."""
    zaman = datetime.fromisoformat(iso.strip().replace("Z", "+00:00"))
    return zaman if zaman.tzinfo else zaman.replace(tzinfo=timezone.utc)


def _temizle(metin: str) -> str:
    """HTML etiketlerini ve fazla boslugu atar, uzunlugu sinirlar."""
    metin = re.sub(r"<[^>]+>", " ", metin or "")
    metin = html.unescape(metin)
    return re.sub(r"\s+", " ", metin).strip()[:METIN_SINIRI]


def _hata(kaynak: str, sorgu: str, hata: Exception) -> str:
    return f"{kaynak}/{sorgu}: {type(hata).__name__}: {hata}"[:300]


def ilgi_puani(kayit: Kayit) -> int:
    """0-4 arasi puan; 3 ve ustu elemeye girer (``kutu.ILGI_ESIGI``)."""
    if kayit.kaynak in HER_ZAMAN_BAKILAN:
        return 3
    metin = f"{kayit.baslik} {kayit.metin}".lower()
    guclu = any(t in metin for t in GUCLU_TERIMLER)
    konu = any(t in metin for t in KONU_TERIMLERI)
    strateji = any(t in metin for t in STRATEJI_TERIMLERI)
    return 2 * int(guclu) + int(konu) + int(strateji)


def hn(since: datetime, getter: Getter = _get) -> tuple[list[Kayit], list[str]]:
    """Hacker News hikayeleri (Algolia arama API'si, anahtarsiz)."""
    kayitlar: list[Kayit] = []
    hatalar: list[str] = []
    for sorgu in HN_SORGULARI:
        url = "https://hn.algolia.com/api/v1/search_by_date?" + urllib.parse.urlencode(
            {
                "query": sorgu,
                "tags": "story",
                "hitsPerPage": "50",
                "numericFilters": f"created_at_i>{int(since.timestamp())}",
            }
        )
        try:
            veri = json.loads(getter(url))
        except Exception as e:  # noqa: BLE001 - bir sorgunun hatasi digerlerini durdurmaz
            hatalar.append(_hata("hn", sorgu, e))
            continue
        for hit in veri.get("hits", []):
            kimlik = hit.get("objectID")
            zaman = hit.get("created_at_i")
            if not kimlik or not isinstance(zaman, int) or zaman < since.timestamp():
                continue
            metin = _temizle(hit.get("story_text") or "")
            if hit.get("url"):
                metin = f"{metin} {hit['url']}".strip()
            kayitlar.append(
                Kayit(
                    "hn", f"https://news.ycombinator.com/item?id={kimlik}", hit.get("title") or "", metin, _iso(zaman)
                )
            )
    return kayitlar, hatalar


def github(since: datetime, getter: Getter = _get) -> tuple[list[Kayit], list[str]]:
    """GitHub depo aramasi (yalniz baslik + aciklama; depo klonlanmaz, kod calistirilmaz)."""
    kayitlar: list[Kayit] = []
    hatalar: list[str] = []
    for sorgu in GITHUB_SORGULARI:
        url = "https://api.github.com/search/repositories?" + urllib.parse.urlencode(
            {"q": f"{sorgu} pushed:>={since.date().isoformat()}", "sort": "updated", "order": "desc", "per_page": "30"}
        )
        try:
            veri = json.loads(getter(url))
        except Exception as e:  # noqa: BLE001
            hatalar.append(_hata("github", sorgu, e))
            continue
        for depo in veri.get("items", []):
            if not depo.get("html_url") or str(depo.get("full_name") or "").lower() in KENDI_DEPOLARIMIZ:
                continue
            kayitlar.append(
                Kayit(
                    "github",
                    depo["html_url"],
                    depo.get("full_name") or "",
                    _temizle(depo.get("description") or ""),
                    depo.get("pushed_at") or "",
                )
            )
    return kayitlar, hatalar


def polymarket_surumleri(since: datetime, getter: Getter = _get) -> tuple[list[Kayit], list[str]]:
    """Polymarket resmi istemci depolarinin surum notlari (API degisikliklerinin erken isareti)."""
    kayitlar: list[Kayit] = []
    hatalar: list[str] = []
    for depo in POLYMARKET_DEPOLARI:
        try:
            surumler = json.loads(getter(f"https://api.github.com/repos/{depo}/releases?per_page=10"))
        except Exception as e:  # noqa: BLE001
            hatalar.append(_hata("polymarket-surum", depo, e))
            continue
        for surum in surumler if isinstance(surumler, list) else []:
            zaman = surum.get("published_at") or ""
            if not zaman or not surum.get("html_url") or _zaman(zaman) < since:
                continue
            kayitlar.append(
                Kayit(
                    "polymarket-surum",
                    surum["html_url"],
                    f"{depo} {surum.get('tag_name') or ''}".strip(),
                    _temizle(surum.get("body") or ""),
                    zaman,
                )
            )
    return kayitlar, hatalar


_ATOM = {"a": "http://www.w3.org/2005/Atom"}


def arxiv(since: datetime, getter: Getter = _get) -> tuple[list[Kayit], list[str]]:
    """arXiv makaleleri (Atom API'si, anahtarsiz)."""
    url = "https://export.arxiv.org/api/query?" + urllib.parse.urlencode(
        {"search_query": ARXIV_SORGUSU, "sortBy": "submittedDate", "sortOrder": "descending", "max_results": "40"}
    )
    try:
        kok = ET.fromstring(getter(url))
    except Exception as e:  # noqa: BLE001
        return [], [_hata("arxiv", "sorgu", e)]
    kayitlar: list[Kayit] = []
    for giris in kok.findall("a:entry", _ATOM):
        yayin = (giris.findtext("a:published", default="", namespaces=_ATOM) or "").strip()
        link = (giris.findtext("a:id", default="", namespaces=_ATOM) or "").strip()
        if not yayin or not link or _zaman(yayin) < since:
            continue
        kayitlar.append(
            Kayit(
                "arxiv",
                link,
                _temizle(giris.findtext("a:title", default="", namespaces=_ATOM) or ""),
                _temizle(giris.findtext("a:summary", default="", namespaces=_ATOM) or ""),
                yayin,
            )
        )
    return kayitlar, []


def _reddit_tokeni(istemci: str, sir: str) -> str:
    """Uygulama-yalniz (client_credentials) OAuth tokeni; kimlik kullanicinin kendi .env'inden gelir."""
    kimlik = base64.b64encode(f"{istemci}:{sir}".encode("utf-8")).decode("ascii")
    istek = urllib.request.Request(
        "https://www.reddit.com/api/v1/access_token",
        data=urllib.parse.urlencode({"grant_type": "client_credentials"}).encode("ascii"),
        headers={"User-Agent": USER_AGENT, "Authorization": f"Basic {kimlik}"},
    )
    with urllib.request.urlopen(istek, timeout=ZAMAN_ASIMI) as yanit:
        return str(json.loads(yanit.read())["access_token"])


def _yetkili_getter(token: str) -> Getter:
    def al(url: str) -> bytes:
        return _get(url, {"Authorization": f"bearer {token}"})

    return al


def reddit(
    since: datetime, getter: Getter | None = None, ortam: Mapping[str, str] | None = None
) -> tuple[list[Kayit], list[str]]:
    """Reddit aramasi (resmi OAuth API). Anahtar yoksa ``KaynakAtlandi``."""
    if getter is None:
        ortam = os.environ if ortam is None else ortam
        istemci, sir = ortam.get("REDDIT_CLIENT_ID", ""), ortam.get("REDDIT_CLIENT_SECRET", "")
        if not (istemci and sir):
            raise KaynakAtlandi("REDDIT_CLIENT_ID / REDDIT_CLIENT_SECRET yok; anahtarsiz erisim engelli")
        getter = _yetkili_getter(_reddit_tokeni(istemci, sir))
    kayitlar: list[Kayit] = []
    hatalar: list[str] = []
    for alt, sorgu in REDDIT_SORGULARI.items():
        url = f"https://oauth.reddit.com/r/{alt}/search?" + urllib.parse.urlencode(
            {"q": sorgu, "restrict_sr": "1", "sort": "new", "t": "month", "limit": "50", "raw_json": "1"}
        )
        try:
            veri = json.loads(getter(url))
        except Exception as e:  # noqa: BLE001
            hatalar.append(_hata("reddit", alt, e))
            continue
        for cocuk in veri.get("data", {}).get("children", []):
            d = cocuk.get("data", {})
            zaman = d.get("created_utc")
            link = d.get("permalink")
            if not link or not isinstance(zaman, (int, float)) or zaman < since.timestamp():
                continue
            kayitlar.append(
                Kayit(
                    "reddit",
                    "https://www.reddit.com" + link,
                    d.get("title") or "",
                    _temizle(d.get("selftext") or ""),
                    _iso(zaman),
                )
            )
    return kayitlar, hatalar


def x_metni(url: str, getter: Getter = _get) -> str:
    """X paylasiminin metni, resmi oEmbed ucundan (yazar/tarih satiri atilir)."""
    ucu = "https://publish.twitter.com/oembed?" + urllib.parse.urlencode(
        {"url": url, "omit_script": "true", "dnt": "true"}
    )
    parca = str(json.loads(getter(ucu)).get("html") or "")
    govde = re.split(r"&mdash;|—", parca, maxsplit=1)[0]
    return _temizle(govde)


def x_satirlari(metin: str) -> list[tuple[str, str]]:
    """``x_gelen.txt`` satirlari: 'URL [not]'. Bos ve '#' ile baslayan satirlar atlanir."""
    satirlar: list[tuple[str, str]] = []
    for satir in metin.splitlines():
        satir = satir.strip()
        if not satir or satir.startswith("#"):
            continue
        url, _, not_ = satir.partition(" ")
        if url.startswith(("http://", "https://")):
            satirlar.append((url, not_.strip()))
    return satirlar
