"""Polymarket scraper module fetching and filtering weather events."""

import json
import logging
import re
from datetime import datetime, timezone

import requests

from config.settings import bot_config, config
from database.db import get_session
from database.models import WeatherMarket
from engine.market_parser import MarketParser
from scrapers.async_client import AsyncHttpClient
from scrapers.metar import parse_temp_bucket
from utils.retry import retry

UTC = timezone.utc

logger = logging.getLogger("SCRAPER_POLYMARKET")

# Market statuses that mean the market is done (resolved/expired/closed).
# The fetch upsert must never overwrite these back to "open" — doing so
# would resurrect a settled market and let the bot re-bet / re-settle it.
_TERMINAL_MARKET_STATUSES = frozenset({"expired", "settled_win", "settled_loss", "closed_early", "won", "lost"})


class PolymarketScraper:
    """Scrapes weather prediction markets from Polymarket Gamma API."""

    def __init__(self):
        self.gamma_url = bot_config.polymarket.gamma_url
        self.keywords = bot_config.polymarket.weather_keywords
        self._async_client = None

    async def init_session(self):
        """Mock init session for test compatibility."""
        pass

    async def close_session(self):
        """Close the AsyncHttpClient aiohttp session (if any)."""
        client = getattr(self, "_async_client", None)
        if client is not None:
            await client.aclose()

    @retry(max_attempts=3, delay=5, exceptions=(requests.RequestException,))
    def _fetch_raw_markets(self) -> list[dict]:
        """Polymarket'ten ham veri cek — public-search + today+2 gun + parallel.

        Tier 3 #12: parallel path now goes through AsyncHttpClient which
        uses aiohttp + bounded concurrency (8) + 250 ms per-host throttle
        and an in-process cache. The sync ThreadPoolExecutor path is
        kept as the no-aiohttp fallback (the AsyncHttpClient handles
        that automatically via ``_HAS_AIOHTTP``).
        """
        from datetime import timedelta
        from urllib.parse import urlparse

        today = datetime.now(UTC).replace(tzinfo=None)
        # Generate date strings in multiple formats to match Polymarket titles
        # which use "June 7" (no zero-pad), "June 07" (zero-pad), or "Jun 7".
        # Cover a few days *back* as well: Polymarket keeps temperature markets
        # open/tradable for a day or two after the target date, and we hold
        # positions in them until settlement — so their prices must keep
        # refreshing instead of freezing the moment the date rolls over.
        import calendar

        date_strs = []
        for i in range(-2, 3):
            d = today + timedelta(days=i)
            month_name = calendar.month_name[d.month]  # "June"
            month_abbr = calendar.month_abbr[d.month]  # "Jun"
            day_no_pad = str(d.day)  # "7"
            day_zero_pad = f"{d.day:02d}"  # "07"
            date_strs.extend(
                [
                    f"{month_name} {day_no_pad}",  # "June 7"
                    f"{month_name} {day_zero_pad}",  # "June 07"
                    f"{month_abbr} {day_no_pad}",  # "Jun 7"
                    f"{month_abbr} {day_zero_pad}",  # "Jun 07"
                ]
            )

        queries = [
            "highest temperature",
            "lowest temperature",
            "temperature",
            "weather temperature",
        ]
        # City-specific queries to cover ALL Polymarket weather cities
        queries += [
            # US cities
            "dallas temperature",
            "miami temperature",
            "new york temperature",
            "chicago temperature",
            "houston temperature",
            "los angeles temperature",
            "phoenix temperature",
            "denver temperature",
            "seattle temperature",
            "atlanta temperature",
            "boston temperature",
            "san francisco temperature",
            "washington temperature",
            "philadelphia temperature",
            "detroit temperature",
            "minneapolis temperature",
            "portland temperature",
            "las vegas temperature",
            "nashville temperature",
            "austin temperature",
            "charlotte temperature",
            "indianapolis temperature",
            "columbus temperature",
            "san diego temperature",
            "tampa temperature",
            "orlando temperature",
            "sacramento temperature",
            "pittsburgh temperature",
            "st louis temperature",
            "baltimore temperature",
            "milwaukee temperature",
            "kansas city temperature",
            "salt lake city temperature",
            # International cities
            "london temperature",
            "paris temperature",
            "tokyo temperature",
            "seoul temperature",
            "istanbul temperature",
            "moscow temperature",
            "berlin temperature",
            "madrid temperature",
            "rome temperature",
            "barcelona temperature",
            "amsterdam temperature",
            "vienna temperature",
            "prague temperature",
            "warsaw temperature",
            "budapest temperature",
            "lisbon temperature",
            "copenhagen temperature",
            "stockholm temperature",
            "oslo temperature",
            "helsinki temperature",
            "dublin temperature",
            "zurich temperature",
            "brussels temperature",
            "munich temperature",
            "milan temperature",
            "toronto temperature",
            "vancouver temperature",
            "sydney temperature",
            "melbourne temperature",
            "bangkok temperature",
            "singapore temperature",
            "hong kong temperature",
            "taipei temperature",
            "shanghai temperature",
            "beijing temperature",
            "mumbai temperature",
            "delhi temperature",
            "dubai temperature",
            "abu dhabi temperature",
            "johannesburg temperature",
            "cape town temperature",
            "cairo temperature",
            "nairobi temperature",
            "lagos temperature",
            "buenos aires temperature",
            "sao paulo temperature",
            "rio de janeiro temperature",
            "mexico city temperature",
            "bogota temperature",
            "lima temperature",
            "santiago temperature",
            "ankara temperature",
            "tel aviv temperature",
            "riyadh temperature",
            "karachi temperature",
            "dhaka temperature",
            "jakarta temperature",
            "manila temperature",
            "hanoi temperature",
            "kuala lumpur temperature",
        ]

        gamma_host = urlparse(self.gamma_url).netloc
        # Build the batched (url, params, host) tuples once. AsyncHttpClient
        # takes care of bounded concurrency, per-host throttle and cache.
        items = [
            (
                f"{self.gamma_url}/public-search",
                {"q": q, "limit_per_type": 100},
                gamma_host,
            )
            for q in queries
        ]
        if not hasattr(self, "_async_client") or self._async_client is None:
            from config.settings import bot_config

            proxy = bot_config.polymarket.get_proxies().get("https") if bot_config.polymarket.get_proxies() else None
            self._async_client = AsyncHttpClient(proxy=proxy)
        results = self._async_client.fetch_many(items)
        # Each entry is the parsed JSON or None on failure; events live
        # under the "events" key. Skip failures.
        per_query_events: list[list[dict]] = []
        for r in results:
            if not r:
                per_query_events.append([])
                continue
            per_query_events.append(r.get("events", []) or [])

        all_events: list[dict] = []
        seen_slugs: set[str] = set()
        for events in per_query_events:
            for e in events:
                slug = e.get("slug", "")
                title = e.get("title", "")
                if slug in seen_slugs:
                    continue
                # Keep only today + next 2 days
                if not any(d in title for d in date_strs):
                    continue
                seen_slugs.add(slug)
                # Flatten event's markets so the rest of the pipeline
                # (which expects raw market dicts) keeps working.
                for m in e.get("markets", []):
                    m.setdefault("title", title)
                    m.setdefault("description", title)
                    m.setdefault("event_slug", slug)
                    all_events.append(m)

        logger.info(f"Toplam {len(all_events)} market cekildi ({len(seen_slugs)} event, {len(queries)} sorgu)")
        return all_events

    async def fetch_polymarket_events(self, limit: int = 100) -> list[dict]:
        """Fetch daily-temperature events for compatibility with test suite."""
        raw_markets = self._fetch_raw_markets()
        formatted = []
        for raw in raw_markets[:limit]:
            formatted.append(self._parse_market(raw))
        return formatted

    def _is_weather_market(self, market: dict) -> bool:
        """Weather market check: BOTH a known city AND a strong weather term required.

        Only temperature markets are accepted. Precipitation, wind, storm,
        and humidity markets are explicitly rejected.
        """
        question = (
            market.get("question", "") + " " + market.get("description", "") + " " + market.get("title", "")
        ).lower()
        # 1) Must mention a known city (any key from CITY_ICAO_MAP)
        city_match = any(city_key in question for city_key in config.CITY_ICAO_MAP.keys())
        if not city_match:
            return False
        # 2) Must contain a strong weather term (reject sports/politics that
        #    happen to share a city name like "Boston Bruins" or "Dallas Cowboys")
        strong_terms = (
            "temperature",
            "highest",
            "lowest",
            "heat",
            "cold",
            "°F",
            "°C",
            "celsius",
            "fahrenheit",
            "weather",
        )
        if not any(term in question for term in strong_terms):
            return False
        # 3) Explicitly reject non-temperature weather markets (rain, snow, storm, etc.)
        reject_terms = (
            "rain",
            "snow",
            "storm",
            "hurricane",
            "tornado",
            "precipitation",
            "humidity",
            "wind",
            "snowfall",
            "rainfall",
        )
        if any(term in question for term in reject_terms):
            return False
        return True

    def _parse_market(self, raw: dict) -> dict:
        """Ham marketi yapilandirilmis veriye cevir."""
        # 1) outcomePrices — CANONICAL source (Gamma API v2 format).
        #    Tokens[] often returns broken prices (e.g. both sides 0.75),
        #    while outcomePrices reflects actual trade prices.
        yes_price = None
        no_price = None
        op = raw.get("outcomePrices", "")
        if op:
            try:
                parsed_op = json.loads(op) if isinstance(op, str) else op
                if isinstance(parsed_op, list) and len(parsed_op) >= 2:
                    yes_price = float(parsed_op[0]) if parsed_op[0] else None
                    no_price = float(parsed_op[1]) if parsed_op[1] else None
            except (json.JSONDecodeError, ValueError, TypeError):
                pass

        # 2) Tokens[] — supplement/fallback only if outcomePrices missing
        if yes_price is None or no_price is None:
            for token in raw.get("tokens", []) or []:
                outcome = (token.get("outcome", "") or "").upper()
                try:
                    p = float(token.get("price", 0) or 0)
                except (TypeError, ValueError):
                    p = None
                if outcome == "YES" and p is not None and yes_price is None:
                    yes_price = p
                elif outcome == "NO" and p is not None and no_price is None:
                    no_price = p

        # 3) Fallback: public-search fields
        if yes_price is None:
            for key in ("lastTradePrice", "bestBid", "yes_price", "yesPrice"):
                v = raw.get(key)
                if v is not None:
                    try:
                        p = float(v)
                        if p > 0:
                            yes_price = p
                            break
                    except (TypeError, ValueError):
                        pass
        if no_price is None:
            for key in ("noPrice", "no_price", "bestAsk"):
                v = raw.get(key)
                if v is not None:
                    try:
                        p = float(v)
                        if p < 1:
                            no_price = p
                            break
                    except (TypeError, ValueError):
                        pass

        # 4) Binary invariant: no_price = 1 - yes_price
        #    This is the fundamental invariant for binary YES/NO markets.
        if yes_price is not None and no_price is None:
            no_price = max(0.0, min(1.0, 1.0 - yes_price))
        elif no_price is not None and yes_price is None:
            yes_price = max(0.0, min(1.0, 1.0 - no_price))

        # 5) Enforce binary invariant: if sum deviates, trust the canonical side
        #    (yes_price from outcomePrices) and recompute the other.
        if yes_price is not None and no_price is not None:
            total = yes_price + no_price
            if abs(total - 1.0) > 0.02:
                # Binary market invariant violated — recompute no from yes
                no_price = max(0.0, min(1.0, 1.0 - yes_price))

        if yes_price is None:
            yes_price = 0.5
        if no_price is None:
            no_price = 0.5

        # Extract city name dynamically from ICAO map keys
        city_name = "Unknown"
        title = raw.get("title", "") or raw.get("question", "")
        question = raw.get("question", "") or raw.get("description", "") or raw.get("title", "")
        title_lower = (title or "").lower()
        question_lower = (question or "").lower()
        for k in config.CITY_ICAO_MAP.keys():
            if k in title_lower or k in question_lower:
                city_name = k.title()
                break

        if city_name == "Unknown":
            event_title = title or ""
            city_name = (
                event_title.split(" - ")[0].strip()
                if event_title and " - " in event_title
                else (event_title.split()[0] if event_title else "Unknown")
            )

        # Parse structured market metadata
        # Oncelik gercek Polymarket endDate'de: weather marketleri gun icinde
        # (12:00 UTC) kapanir, 23:59:59 degil. Title'dan turetilen tarih
        # fallback olarak kullanilir.
        target_date = self._extract_end_date(raw) or self._extract_date(title)
        parser = MarketParser()
        threshold_result = parser._extract_threshold(question)
        threshold, threshold_unit, threshold_low, threshold_high = (
            threshold_result if threshold_result else (0.0, "celsius", None, None)
        )
        metric = "temperature_max" if "highest" in question_lower or "above" in question_lower else "temperature_min"
        city_code = self._extract_city(question)
        # Cozum kaynagi istasyonu (2026-08-13): Polymarket marketleri
        # resolutionSource'taki ICAO istasyonundan cozuluyor (orn. UUWW, EGLC).
        # Bu istasyon bazen city_code'dan (CITY_ICAO_MAP) farkli — yanlis
        # istasyondan meteo verisi alininca tahminler sapiyor. Resolution
        # source'taki ICAO config'te varsa onu kullan (koordinat dogru olsun).
        rs_icao = self._extract_resolution_icao(raw)
        if rs_icao and rs_icao in config.ICAO_COORDS:
            city_code = rs_icao
        market_type = self._determine_market_type(question)
        coords = self.get_city_coords(city_code) if city_code else None

        # Ensure correct numeric market ID matching the betting and settlement engines
        market_id_val = str(raw.get("id"))

        return {
            "id": market_id_val,
            "condition_id": raw.get("condition_id"),
            "question": question,
            "yes_price": yes_price,
            "no_price": no_price,
            "volume": float(raw.get("volume", 0) or 0),
            "liquidity": float(raw.get("liquidity", 0) or 0),
            "end_date": raw.get("end_date_iso") or raw.get("endDate"),
            "raw_data": json.dumps(raw),
            "city_name": city_name,
            "city": city_name,
            "target_date": target_date,
            "threshold": threshold,
            "threshold_parsed": threshold_result is not None,
            "threshold_unit": threshold_unit,
            "threshold_low": threshold_low,
            "threshold_high": threshold_high,
            "metric": metric,
            "city_code": city_code,
            "market_type": market_type,
            "latitude": coords[0] if coords else 0.0,
            "longitude": coords[1] if coords else 0.0,
        }

    def fetch_and_save(self) -> int:
        """Ana fonksiyon: Cek -> Filtrele -> Kaydet."""
        try:
            raw_markets = self._fetch_raw_markets()
        except Exception as e:
            raise Exception(f"Polymarket API hatasi: {e}")

        weather_markets = [m for m in raw_markets if self._is_weather_market(m)]
        logger.info(f"{len(weather_markets)} hava durumu marketi bulundu")

        saved = 0
        # Track (city, date_str, threshold) to prevent duplicates within
        # this fetch cycle.  Different Polymarket events can track the
        # same strike — we only keep the first one encountered.
        _seen_strikes: set[tuple] = set()

        with get_session() as session:
            for raw in weather_markets:
                try:
                    parsed = self._parse_market(raw)

                    # Markets without ICAO coordinates → no_coords status
                    has_coords = parsed["latitude"] != 0.0 or parsed["longitude"] != 0.0
                    if not has_coords and parsed["city_code"]:
                        logger.warning(
                            "No coordinates for city=%s (ICAO=%s) market=%s question=%r — status=no_coords",
                            parsed.get("city_name", "?"),
                            parsed["city_code"],
                            parsed["id"],
                            (parsed.get("question") or "")[:80],
                        )

                    # Skip markets with missing target_date or unparsed threshold
                    if parsed["target_date"] is None:
                        logger.warning(f"Skipping market {parsed['id']}: no target_date parsed")
                        continue
                    # 2026-12-09: 0.0 GERCEK bir esiktir ("be 0°C"); onceden "okunamadi"
                    # isareti sanilip 0°C marketleri hic kaydedilmiyordu.
                    if not parsed["threshold_parsed"]:
                        logger.warning(f"Skipping market {parsed['id']}: no threshold parsed")
                        continue
                    threshold_c = parsed["threshold"]
                    # Sanity guard: Celsius deger -40..55 araliginda degilse atla
                    if threshold_c < -40 or threshold_c > 55:
                        logger.warning(
                            "Skipping market %s: threshold %.1f°C outside sane range [-40, 55] — question=%r",
                            parsed["id"],
                            threshold_c,
                            (parsed.get("question") or "")[:80],
                        )
                        continue

                    status = "no_coords" if not has_coords else "open"

                    # --- Duplicate prevention ---
                    # Build a strike key: (city, date_str, threshold, metric).
                    # 2026-08-19 BUG (kullanici buldu): metric YOKTU — highest ve
                    # lowest pazarlari ayni °F araliginda (orn. NY 76-77°F) AYNI
                    # threshold uretir (24.7°C); lowest once islenince highest
                    # "duplicate" sanilip ATILIYORDU (3687084/85 DB'ye hic
                    # girmemisti). Metric eklenince highest/lowest ayrisir.
                    _td = parsed["target_date"]
                    _td_str = _td.strftime("%Y-%m-%d") if hasattr(_td, "strftime") else str(_td)[:10]
                    _strike_key = (parsed["city"], _td_str, parsed["threshold"], parsed["metric"])

                    # Check by Polymarket ID first (fast path)
                    existing = session.query(WeatherMarket).filter_by(id=parsed["id"]).first()
                    # Also check in-memory set + DB for cross-event duplicates
                    if not existing and _strike_key in _seen_strikes:
                        # Already processed this strike in this cycle — skip
                        continue
                    if not existing:
                        existing = (
                            session.query(WeatherMarket)
                            .filter(
                                WeatherMarket.city == parsed["city"],
                                WeatherMarket.metric == parsed["metric"],
                                WeatherMarket.threshold == parsed["threshold"],
                                WeatherMarket.target_date.isnot(None),
                                # Filter by same date (string comparison in DB)
                                WeatherMarket.target_date.like(f"{_td_str}%"),
                            )
                            .first()
                        )
                        # Verify same date
                        if existing:
                            ex_str = str(existing.target_date)[:10] if existing.target_date else ""
                            if ex_str != _td_str:
                                existing = None
                        # 2026-12-09: ayni esik ayni market DEMEK DEGIL. Isareti kayip eski
                        # "-1°C" satiri (threshold=1.0) her taramada "1°C" marketinin fiyati ve
                        # raw_data'siyla eziliyordu; kopya, sorudaki kova da ayniysa kopyadir.
                        if existing and parse_temp_bucket(existing.question) != parse_temp_bucket(parsed["question"]):
                            existing = None

                    if existing:
                        existing.yes_price = parsed["yes_price"]
                        existing.no_price = parsed["no_price"]
                        existing.volume = parsed["volume"]
                        existing.liquidity = parsed["liquidity"]
                        existing.city = parsed["city"]
                        existing.last_updated = datetime.now(UTC).replace(tzinfo=None)
                        existing.raw_data = parsed["raw_data"]
                        existing.target_date = parsed["target_date"]
                        existing.threshold = parsed["threshold"]
                        existing.metric = parsed["metric"]
                        existing.city_code = parsed["city_code"]
                        existing.latitude = parsed["latitude"]
                        existing.longitude = parsed["longitude"]
                        existing.threshold_low = parsed.get("threshold_low")
                        existing.threshold_high = parsed.get("threshold_high")
                        # Never resurrect a settled/expired market: keep its
                        # terminal status so the bot does not re-bet or
                        # re-settle it. Open/no_coords markets keep tracking.
                        # 2026-12-09: eskiden yukarida duran kosulsuz `existing.status = status`
                        # satiri (2026-07-14) bu korumayi hic calistirmiyordu; sonuclanan
                        # marketler her taramada 'open', sonra 'expired' oluyordu.
                        if existing.status not in _TERMINAL_MARKET_STATUSES:
                            existing.status = status
                    else:
                        market = WeatherMarket(
                            id=parsed["id"],
                            question=parsed["question"],
                            yes_price=parsed["yes_price"],
                            no_price=parsed["no_price"],
                            volume=parsed["volume"],
                            liquidity=parsed["liquidity"],
                            city=parsed["city"],
                            first_seen=datetime.now(UTC).replace(tzinfo=None),
                            last_updated=datetime.now(UTC).replace(tzinfo=None),
                            raw_data=parsed["raw_data"],
                            status=status,
                            target_date=parsed["target_date"],
                            threshold=parsed["threshold"],
                            threshold_low=parsed.get("threshold_low"),
                            threshold_high=parsed.get("threshold_high"),
                            metric=parsed["metric"],
                            city_code=parsed["city_code"],
                            market_type=parsed["market_type"],
                            latitude=parsed["latitude"],
                            longitude=parsed["longitude"],
                        )
                        session.add(market)
                    saved += 1
                    _seen_strikes.add(_strike_key)

                except Exception as e:
                    logger.error(f"Market parse hatasi {raw.get('id')}: {e}")
                    continue

            logger.info(f"{saved} market kaydedildi/guncellendi")
        return saved

    @staticmethod
    def get_city_coords(city_code: str) -> tuple | None:
        """ICAO kodundan koordinat bul — merkezi Config.ICAO_COORDS."""
        return config.ICAO_COORDS.get(city_code)

    def _extract_date(self, title: str) -> datetime | None:
        """Parse a date from a market title string.

        Tries three patterns in order:
          1. "June 9 2026" or "June 9th, 2026"
          2. "2026-06-09" (ISO)
          3. "June 9"       (yearless — uses current year)

        Returns a datetime at 23:59:59 on the parsed day, or None.
        """
        if not title:
            return None
        # Pattern 1: "June 9 2026" or "June 9th, 2026" or "Jun 9 2026"
        match = re.search(r"([A-Za-z]+)\s+(\d{1,2})(?:st|nd|rd|th)?,?\s*(\d{4})", title)
        if match:
            month_str, day, year = (
                match.group(1),
                int(match.group(2)),
                int(match.group(3)),
            )
            for fmt in ("%B %d %Y", "%b %d %Y"):
                try:
                    dt = datetime.strptime(f"{month_str} {day} {year}", fmt)
                    return dt.replace(hour=23, minute=59, second=59)
                except ValueError:
                    continue
        # Pattern 2: ISO "2026-06-09"
        match = re.search(r"(\d{4})-(\d{2})-(\d{2})", title)
        if match:
            year, month, day = (
                int(match.group(1)),
                int(match.group(2)),
                int(match.group(3)),
            )
            return datetime(year, month, day, 23, 59, 59)
        # Pattern 3: "June 9" (yearless) — only valid month names to avoid
        # false matches like "above 90" or "will 100"
        _MONTH_NAMES = (  # noqa: N806
            "January|February|March|April|May|June|July|"
            "August|September|October|November|December|"
            "Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec"
        )
        match = re.search(rf"(?:{_MONTH_NAMES})\s+(\d{{1,2}})", title, re.IGNORECASE)
        if match:
            month_str, day = match.group(0).split()[0], int(match.group(1))
            today = datetime.now()
            for fmt in ("%B %d %Y", "%b %d %Y"):
                try:
                    dt = datetime.strptime(f"{month_str} {day} {today.year}", fmt)
                    return dt.replace(hour=23, minute=59, second=59)
                except ValueError:
                    continue
        return None

    def _extract_end_date(self, raw: dict) -> datetime | None:
        """Gercek Polymarket endDate (ornek: 2026-08-08T12:00:00Z).

        Weather marketleri gece yarisi degil, gun icinde (12:00 UTC)
        kapanir. target_date olarak endDate kullanilmasi 24h kuralini
        dogru uygulatir (DB'de 23:59:59 saklanirsa 12 saat kayma olur).
        """
        end = raw.get("end_date_iso") or raw.get("endDate")
        if not end:
            return None
        try:
            s = str(end).strip().replace("Z", "+00:00")
            dt = datetime.fromisoformat(s)
            if dt.tzinfo:
                dt = dt.replace(tzinfo=None)
            return dt
        except (ValueError, TypeError):
            return None

    def _extract_city(self, text: str) -> str:
        if not text:
            return ""
        text_lower = text.lower()
        for city_name, icao_code in config.CITY_ICAO_MAP.items():
            if city_name in text_lower:
                return icao_code
        return ""

    def _extract_resolution_icao(self, raw: dict) -> str:
        """Cozum istasyonu ICAO'sunu cikar: resolutionSource URL'inden veya
        description'daki 'site=XXXX' (NOAA timeseries) kaynagindan.

        Polymarket marketleri bu istasyondan cozuluyor; city_code ile farkli
        olabiliyor. ICAO bulunamazsa bos doner.
        """
        import re

        try:
            rs = raw.get("resolutionSource") or raw.get("resolution_source") or ""
            if rs:
                # 2026-10-23'ten beri ".../api/data/metar?ids=KDEN&..."; onceki bicim
                # ".../timeseries?site=KBKF", daha once ".../aurora/KBKF". Yeni bicim
                # taninmadigi icin Denver eski istasyonda (KBKF) kalmisti (2026-12-09).
                q = re.search(r"[?&](?:ids|site)=([A-Za-z]{4})\b", str(rs))
                if q:
                    return q.group(1).upper()
                parts = str(rs).rstrip("/").split("/")
                last = parts[-1] if parts else ""
                if len(last) == 4 and last.isalpha() and last.isupper():
                    return last
            desc = raw.get("description") or ""
            m = re.search(r"site=([A-Z]{4})", desc)
            if m:
                return m.group(1)
        except Exception:
            pass
        return ""

    def _determine_market_type(self, question: str) -> str:
        question_lower = question.lower()
        # 2026-12-09: "be at least 54°F" acik ucludur, tam kova (RANGE) DEGIL (NYC 16 Kas).
        if any(w in question_lower for w in ("above", "higher", "over", "at least")):
            return "HIGH"
        if any(w in question_lower for w in ("below", "lower", "under", "at most")):
            return "LOW"
        return "RANGE"
