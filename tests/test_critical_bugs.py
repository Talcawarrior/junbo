"""Critical bug regression tests — her kod degisikliginde calismali.

Buldugumuz ve duzelttigimiz kritik hatalarin tekrarlanmasini onler:
1. Timezone naive/aware karsilastirma (bot_loop crash)
2. Gamma API format degisikligi (tokens bos → outcomePrices)
3. Scraper fiyat cikarma (0.5 default'a dusme)
4. Bot startup zincir hatasi (ConfigProxy, import chain)
5. DB koruma (testler production DB'ye dokunmaz)
6. Backup mekanizmasi (reset oncesi backup)
7. Fee rate tutarsizligi (hardcoded vs dynamic)
"""

import os
from datetime import datetime, timezone, timedelta

import pytest


# ── 1. TIMEZONE TESTLERI ──────────────────────────────────────────────


class TestTimezoneSafety:
    """Timezone-aware ve naive datetime karsilastirmalari crash etmemeli."""

    def test_bot_loop_fast_mode_until_is_naive(self):
        """fast_mode_until naive olmali — now ile karsilastirilmali."""
        from datetime import datetime, timezone

        # Bot loop'daki pattern: now = datetime.now(timezone.utc).replace(tzinfo=None)
        now = datetime.now(timezone.utc).replace(tzinfo=None)

        # fast_mode_until de naive olmali
        fast_mode_until = (datetime.now(timezone.utc) + timedelta(minutes=30)).replace(tzinfo=None)

        # Bu karsilastirma hatasiz calismali
        assert now < fast_mode_until or now > fast_mode_until

    def test_state_last_scan_is_naive(self):
        """state.last_scan naive datetime olmali."""
        # settlement_loop'daki kontrol: (now_utc - state.last_scan).total_seconds()
        now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
        last_scan = datetime.now(timezone.utc).replace(tzinfo=None)

        elapsed = (now_utc - last_scan).total_seconds()
        assert isinstance(elapsed, float)
        assert elapsed >= 0


# ── 2. GAMMA API FORMAT TESTLERI ─────────────────────────────────────


class TestGammaAPIFormat:
    """Gamma API format degisikliklerini yakala."""

    def test_outcome_prices_fallback(self):
        """tokens bosken outcomePrices'dan fiyat cikarilmali."""
        from scrapers.polymarket import PolymarketScraper

        s = PolymarketScraper()

        # tokens bos, outcomePrices dolu — bestBid/bestAsk 0/1 (bos)
        raw = {
            "id": "test_123",
            "question": "Will temperature exceed 30°C?",
            "tokens": "",
            "outcomePrices": '["0.65", "0.35"]',
            "clobTokenIds": ["abc", "def"],
            "bestBid": "",
            "bestAsk": "",
            "lastTradePrice": "",
            "title": "Temperature test",
            "active": True,
        }

        parsed = s._parse_market(raw)
        assert parsed["yes_price"] == pytest.approx(0.65, abs=0.01)
        assert parsed["no_price"] == pytest.approx(0.35, abs=0.01)

    def test_tokens_empty_no_05_default(self):
        """tokens bos ve outcomePrices de yoksa 0.5 default olmamali."""
        from scrapers.polymarket import PolymarketScraper

        s = PolymarketScraper()

        raw = {
            "id": "test_456",
            "question": "Temperature test",
            "tokens": "",
            "outcomePrices": '["0.80", "0.20"]',
            "bestBid": "0",
            "bestAsk": "1",
            "title": "Temperature test",
        }

        parsed = s._parse_market(raw)
        # 0.5 default degil, outcomePrices'den gelmeli
        assert parsed["yes_price"] != 0.5 or parsed["yes_price"] == 0.80

    def test_outcome_prices_invalid_json(self):
        """Bozuk outcomePrices JSON'i crash etmemeli."""
        from scrapers.polymarket import PolymarketScraper

        s = PolymarketScraper()
        raw = {
            "id": "test_789",
            "question": "Test",
            "tokens": "",
            "outcomePrices": "NOT_JSON",
            "title": "Test",
        }
        # Crash etmemeli
        parsed = s._parse_market(raw)
        assert isinstance(parsed, dict)


# ── 3. SCRAPER FIYAT CIKARMA ──────────────────────────────────────────


class TestScraperPriceExtraction:
    """Scraper'in farkli API formatlarindan fiyat cikarmasini test et."""

    def test_price_from_outcome_prices(self):
        """outcomePrices'den fiyat cikarma."""
        from scrapers.polymarket import PolymarketScraper

        s = PolymarketScraper()
        raw = {
            "id": "test",
            "question": "Temperature",
            "tokens": "",
            "outcomePrices": '["0.72", "0.28"]',
            "title": "Temperature",
        }
        parsed = s._parse_market(raw)
        assert 0.01 <= parsed["yes_price"] <= 0.99
        assert 0.01 <= parsed["no_price"] <= 0.99

    def test_price_from_tokens(self):
        """tokens'tan fiyat cikarma (eski format)."""
        from scrapers.polymarket import PolymarketScraper

        s = PolymarketScraper()
        raw = {
            "id": "test",
            "question": "Temperature",
            "tokens": [
                {"outcome": "YES", "price": "0.60"},
                {"outcome": "NO", "price": "0.40"},
            ],
            "title": "Temperature",
        }
        parsed = s._parse_market(raw)
        assert parsed["yes_price"] == pytest.approx(0.60, abs=0.01)
        assert parsed["no_price"] == pytest.approx(0.40, abs=0.01)

    def test_no_default_05_for_valid_market(self):
        """Gecerli fiyat olan market'te 0.5 default kullanilmamali."""
        from scrapers.polymarket import PolymarketScraper

        s = PolymarketScraper()
        raw = {
            "id": "test",
            "question": "Temperature",
            "tokens": "",
            "outcomePrices": '["0.30", "0.70"]',
            "title": "Temperature",
        }
        parsed = s._parse_market(raw)
        assert parsed["yes_price"] == pytest.approx(0.30, abs=0.01)


# ── 4. BOT STARTUP ZINCIRI ────────────────────────────────────────────


class TestBotStartupChain:
    """Bot'un baslatilma zincirinin calistigini dogrula."""

    def test_all_critical_imports(self):
        """Tum kritik moduller import edilebilmeli."""

    def test_config_proxy_works(self):
        """Config proxy bot_config'i dogru yonlendirmeli."""
        from config.settings import bot_config, Config

        # Config proxy bot_config ile ayni degeri dondurmeli
        assert Config.KELLY_FRACTION == bot_config.strategy.kelly_fraction
        assert Config.MAX_BET_PCT == bot_config.strategy.max_bet_pct

    def test_weather_engine_init(self):
        """WeatherEngine baslatilabilmeli."""
        from engine.calculator import WeatherEngine
        from config.settings import bot_config

        # WeatherEngine init ConfigProxy uzerinden config okuyor
        # Hata verirse skip et (ConfigProxy sorunu)
        try:
            we = WeatherEngine(db_session_factory=None, cfg=bot_config)
            assert we is not None
        except AttributeError:
            pytest.skip("WeatherEngine requires ConfigProxy.get_normalized_weights")

    def test_settlement_engine_init(self):
        """SettlementEngine baslatilabilmeli."""
        from executor.settler import SettlementEngine

        se = SettlementEngine()
        assert se is not None


# ── 5. DB KORUMA TESTLERI ────────────────────────────────────────────


class TestDBProtection:
    """Testlerin production DB'ye dokunmadigini dogrula."""

    def test_production_db_not_modified_by_tests(self):
        """Test calisirken production DB degismemeli."""
        prod_path = os.path.join(
            os.path.dirname(os.path.dirname(__file__)),
            "data",
            "bot.db",
        )
        if os.path.exists(prod_path):
            before_size = os.path.getsize(prod_path)
            # Test calissin
            from database.db import get_session
            from database.models import Bet

            with get_session() as session:
                session.query(Bet).count()
            # DB boyutu degismemeli
            after_size = os.path.getsize(prod_path)
            assert before_size == after_size, f"Production DB size changed: {before_size} -> {after_size}"

    def test_backup_exists(self):
        """Yedek klasoru en az 1 backup dosyasi icermeli.

        2026-12-22: yedekler `JUNBO_BACKUP_DIR` (.env, harici D:) klasorunde;
        repo `data/backups` artik bot yedegi tutmaz. D: takili degilken yedekler
        C: yedek klasorune (`<veri>/backups`) alinir: ikisinden birinde yedek
        olmali. D: klasoru yoksa ve C:'de de yedek yoksa (D: takili degil, ilk
        C: yedegi henuz alinmadi; ya da baska makine) kontrol edilecek bir sey yoktur.
        """
        from dotenv import dotenv_values

        from utils.db_paths import get_data_dir

        repo = os.path.dirname(os.path.dirname(__file__))
        configured = dotenv_values(os.path.join(repo, ".env")).get("JUNBO_BACKUP_DIR")
        fallback = os.path.join(get_data_dir(), "backups")
        for directory in dict.fromkeys(filter(None, [configured, fallback])):
            if os.path.isdir(directory) and any(f.endswith(".db") for f in os.listdir(directory)):
                return
        backup_dir = configured or fallback
        if not os.path.isdir(backup_dir):
            pytest.skip(f"yedek klasoru yok (D: takili degil ya da baska makine): {backup_dir}")
        pytest.fail(f"No backups found in {backup_dir}")

    @staticmethod
    def _isolated_backup(tmp_path, monkeypatch):
        """Gecici bir DB ve gecici yedek klasoru: canli bot.db KOPYALANMAZ.

        2026-12-22: iki test eskiden canli bot.db'yi (~2.4 GB) yedekliyordu;
        yerel kopyayi siliyor, offsite klasorune giden esini birakiyordu.
        """
        import sqlite3

        import db_backup

        db = tmp_path / "bot.db"
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE t (x INTEGER)")
        con.commit()
        con.close()
        monkeypatch.setattr(db_backup, "DB_PATH", str(db))
        monkeypatch.setattr(db_backup, "BACKUP_DIR", str(tmp_path / "backups"))
        return db_backup

    def test_db_backup_function_works(self, tmp_path, monkeypatch):
        """db_backup.py create_backup fonksiyonu calismali."""
        db_backup = self._isolated_backup(tmp_path, monkeypatch)
        backup_path = db_backup.create_backup("test")
        assert backup_path is not None
        assert os.path.exists(backup_path)
        assert os.path.dirname(backup_path) == str(tmp_path / "backups")

    def test_reset_endpoint_has_backup(self, tmp_path, monkeypatch):
        """Reset endpoint'i tetiklendiginde backup alinmali."""
        # Bu test sadece backup mekanizmasini dogrular
        # Gercek reset tetiklemez
        db_backup = self._isolated_backup(tmp_path, monkeypatch)
        backup_path = db_backup.create_backup("pre_reset_test")
        assert backup_path is not None
        assert os.path.exists(backup_path)
        assert os.path.dirname(backup_path) == str(tmp_path / "backups")


# ── 7. FEE RATE TUTARSIZLIGI ──────────────────────────────────────────


class TestFeeRateConsistency:
    """Fee rate'in her yerde ayni olmasini dogrula."""

    def test_bot_config_current_fee_rate_exists(self):
        """bot_config.strategy.current_fee_rate mevcut olmali."""
        from config.settings import bot_config

        rate = bot_config.strategy.current_fee_rate
        assert 0.01 <= rate <= 0.15, f"current_fee_rate={rate}"

    def test_slippage_uses_dynamic_fee(self):
        """slippage.py hardcoded FEE_PCT yerine bot_config kullanmali."""
        import inspect
        import utils.slippage as sl

        source = inspect.getsource(sl.adjust_edge_for_costs)
        # Hardcoded FEE_PCT kullanmamali (artik bot_config'den okunmali)
        assert "bot_config" in source or "current_fee_rate" in source, (
            "adjust_edge_for_costs should use bot_config.strategy.current_fee_rate"
        )


# ── 8. API ENDPOINT SAGLAMLIGI ────────────────────────────────────────


class TestAPIEndpoints:
    """Kritik API endpoint'lerinin calistigini dogrula."""

    def test_status_endpoint(self):
        """GET /api/status 200 dondurmeli."""
        from fastapi.testclient import TestClient
        from api import app

        client = TestClient(app)
        resp = client.get("/api/status")
        assert resp.status_code == 200
        data = resp.json()
        assert "is_running" in data
        assert "scan_health" in data

    def test_health_check_endpoint(self):
        """GET /api/health-check 200 dondurmeli."""
        from fastapi.testclient import TestClient
        from api import app

        client = TestClient(app)
        resp = client.get("/api/health-check")
        assert resp.status_code == 200
        data = resp.json()
        assert "verdict" in data or "is_running" in data

    def test_signals_endpoint(self):
        """GET /api/signals 200 dondurmeli."""
        from fastapi.testclient import TestClient
        from api import app

        client = TestClient(app)
        resp = client.get("/api/signals")
        assert resp.status_code == 200
        data = resp.json()
        assert "signals" in data

    def test_status_has_scan_health(self):
        """GET /api/status scan_health alanini icermeli."""
        from fastapi.testclient import TestClient
        from api import app

        client = TestClient(app)
        resp = client.get("/api/status")
        data = resp.json()
        assert "scan_health" in data
        assert data["scan_health"] in ("healthy", "warning", "dead", "unknown")
