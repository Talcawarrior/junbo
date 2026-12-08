"""FastAPI application for Junbo - Polymarket weather betting bot.

Provides REST API endpoints for status, markets, signals, history, cleanup,
and WebSocket push. The bot runs fetch -> parse -> forecast -> analyze ->
place -> settle cycles at configurable intervals.
"""

# pylint: disable=E1102,E1111  # SQLAlchemy func.* false positives

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import secrets

from fastapi import Depends, FastAPI, Header, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

from config.logging_config import setup_logging

# Package Imports
from config.settings import bot_config, config

from database.db import (
    ensure_initial_portfolio,
    get_db_session,
    get_db_session_factory,
    init_db,
)
from database.models import OPEN_BET_STATUSES, Analysis, Bet, Portfolio, WeatherMarket
from engine.calculator import WeatherEngine
from engine.strategy import BettingEngine, RiskManager
from executor.settler import SettlementEngine
from scrapers.polymarket import PolymarketScraper
from utils.formulas import max_exposure_cap, roi_pct, win_rate_pct
from utils.price_sanity import safe_ev

setup_logging()
logger = logging.getLogger(__name__)

# Turkish month name mapping for equity curve DD/MM display
TR_MONTHS = {
    1: "Oca",
    2: "Sub",
    3: "Mar",
    4: "Nis",
    5: "May",
    6: "Haz",
    7: "Tem",
    8: "Agu",
    9: "Eyl",
    10: "Eki",
    11: "Kas",
    12: "Ara",
}


# -- API Key Authentication --------------------------------------------------
# Protects sensitive POST endpoints (reset, start, stop, cleanup).
# JUNBO_API_KEY MUST be set. If not set, a random key is generated at startup
# and printed to console. Destructive endpoints are NEVER open.

API_KEY = os.getenv("JUNBO_API_KEY", "")
if not API_KEY:
    API_KEY = secrets.token_urlsafe(32)
    print(f"\n{'=' * 60}")
    print("WARNING: JUNBO_API_KEY not set. Generated random key:")
    print(f"  {API_KEY}")
    print(f"Add to .env: JUNBO_API_KEY={API_KEY}")
    print(f"{'=' * 60}\n")


async def verify_api_key(x_api_key: str = Header(default="")):
    """FastAPI dependency: verify X-API-Key header for protected endpoints.

    NEVER bypassed. If API_KEY is empty (shouldn't happen), still rejects.
    """
    if x_api_key != API_KEY:
        from fastapi import HTTPException

        raise HTTPException(status_code=401, detail="Invalid or missing API key")


def _code_version() -> str:
    """Calisan kodun git commit hash'i (yoksa dosya mtime'i).

    2026-08-19: restart dogrulamasi icin - eski surec tuzagina bir daha
    dusmemek icin /api/status'ta gorunur.
    """
    import subprocess

    try:
        out = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            cwd=os.path.dirname(os.path.abspath(__file__)),
        )
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.strip()
    except Exception:  # noqa: BLE001
        pass
    return "unknown"


def _recent_activity_events(limit: int = 200) -> list[dict]:
    """Son aktivite olaylari (peak bulundu / bet engellendi / hata / gunluk ozet)."""
    try:
        from utils.activity_log import recent_events

        return recent_events(limit=limit)
    except Exception:  # noqa: BLE001
        return []


def _peak_watch_status() -> list[dict]:
    """Canli peak takibi durumu (sehir, sicaklik, yon, kilit durumu)."""
    try:
        from utils.activity_log import peak_watch_list

        return peak_watch_list()
    except Exception:  # noqa: BLE001
        return []


# -- Global State tracking for FastAPI Web App -------------------------------
class BotState:
    """Global bot state tracking running status, modules, and tasks."""

    def __init__(self):
        self.is_running = False
        self.locked = False
        self.lock_reason = None
        self.last_scan = None
        self.last_price_update = None  # datetime of last price poll (price_poller_loop)
        self.fast_price_until = None  # datetime: price poller runs 1-min until this (2-day-ahead bet open)
        self.total_signals = 0
        self.total_bets = 0
        self.websocket_clients: list[WebSocket] = []
        self.tasks = {}
        self.start_stop_lock = asyncio.Lock()

        # Config reference
        self.config = config
        self.db_session_factory = None
        self.data_fetcher = None
        self.weather_engine = None
        self.risk_manager = None
        self.betting_engine = None
        self.settlement_engine = None

    def initialize_modules(self):
        """Initialize all modular components."""
        self.db_session_factory = get_db_session_factory()
        self.data_fetcher = PolymarketScraper()
        self.weather_engine = WeatherEngine(self.db_session_factory, config)
        self.risk_manager = RiskManager(None, bot_config)
        self.betting_engine = BettingEngine(None, self.risk_manager, self.weather_engine)
        self.settlement_engine = SettlementEngine()


state = BotState()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Lifespan context manager for startup and shutdown."""
    logger.info("Junbo Weather Prediction Bot starting...")

    # Startup'ta DB backup al (API ile baslatilsa bile)
    try:
        from db_backup import create_backup

        create_backup("startup")
    except Exception as e:
        logger.warning("Startup backup warning: %s", e)

    init_db()
    state.initialize_modules()

    # Ensure initial portfolio row exists in DB
    try:
        ensure_initial_portfolio()
    except Exception as e:
        logger.warning("Portfolio init warning: %s", e)

    logger.info("Database and all modules ready.")
    logger.info("Junbo Weather Prediction Bot v1.0")
    yield

    # Shutdown
    logger.info("Bot shutting down...")
    if state.tasks:
        for task in list(state.tasks.values()):
            if not task.done():
                task.cancel()
        await asyncio.gather(*state.tasks.values(), return_exceptions=True)
        state.tasks.clear()


app = FastAPI(title="Junbo - Self-Evolving Predictor", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:8093", "http://127.0.0.1:8093"],
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
)


async def broadcast_message(message: dict):
    """Broadcast message to all connected WebSocket clients."""
    if not state.websocket_clients:
        return
    disconnected = []
    for client in state.websocket_clients:
        try:
            await client.send_json(message)
        except Exception:
            disconnected.append(client)
    for client in disconnected:
        if client in state.websocket_clients:
            state.websocket_clients.remove(client)


@app.get("/")
async def root():
    """Serve Next.js Dashboard"""
    _base = os.path.dirname(os.path.abspath(__file__))
    _out = os.path.join(_base, "out")
    _dash = os.path.join(_base, "dashboard", "out")
    dashboard_out = _out if os.path.isdir(_out) else _dash
    index_path = os.path.join(dashboard_out, "index.html")
    if os.path.exists(index_path):
        return FileResponse(index_path)
    return HTMLResponse("<h1>Dashboard yukleniyor... Build gerekli: cd dashboard && npx next build</h1>")


@app.get("/api/status")
def get_status():
    """Get bot status and metrics with strict accounting."""
    from sqlalchemy import func
    from database.models import Analysis, Bet, Portfolio

    db = get_db_session()
    try:
        pf = db.query(Portfolio).filter(Portfolio.id == 1).first()

        # 1. Realized PnL (Closed bets)
        from datetime import datetime, timezone

        _ts = datetime.now(timezone.utc).replace(tzinfo=None)
        _today_start = _ts.replace(hour=0, minute=0, second=0, microsecond=0)
        # All closed bet statuses (settled + bot-closed early exits)
        _closed_statuses = ("won", "lost", "settled", "closed_early", "closed")
        from sqlalchemy import or_

        daily_pnl = (
            db.query(func.coalesce(func.sum(Bet.realized_pnl), 0.0))
            .filter(
                Bet.status.in_(_closed_statuses),
                or_(Bet.settled_at >= _today_start, Bet.closed_at >= _today_start),
            )
            .scalar()
        ) or 0.0
        daily_pnl = round(daily_pnl, 2)

        # Realized PnL (Closed bets) — SINGLE SOURCE: Bet.realized_pnl.
        # (Bet.pnl is legacy; rotation-close used to update only realized_pnl,
        # so Bet.pnl sums disagree. Do not use Bet.pnl here.)

        # 2. Unrealized PnL (Open bets)
        open_statuses = OPEN_BET_STATUSES
        unrealized_pnl_db = (
            db.query(func.coalesce(func.sum(Bet.unrealized_pnl), 0.0)).filter(Bet.status.in_(open_statuses)).scalar()
        ) or 0.0

        # 3. Counts - win/loss based on PnL (includes closed_early)
        _all_closed = db.query(Bet.realized_pnl).filter(Bet.status.in_(_closed_statuses)).all()
        win_count = sum(1 for b in _all_closed if (b.realized_pnl or 0) > 0)
        loss_count = sum(1 for b in _all_closed if (b.realized_pnl or 0) <= 0)
        total_bets_db = db.query(Bet).filter(Bet.status.in_(open_statuses)).count()
        total_signals_db = db.query(Analysis).filter(Analysis.should_bet.is_(True)).count()

        # Open positions with details for frontend
        open_bets = db.query(Bet).filter(Bet.status.in_(open_statuses)).all()
        open_positions = []
        for bet in open_bets:
            wm = db.query(WeatherMarket).filter(WeatherMarket.id == bet.market_id).first()
            open_positions.append(
                {
                    "id": str(bet.id),
                    "city": bet.city,
                    "side": bet.side,
                    "entry_price": float(bet.entry_price or 0),
                    "current_price": float(bet.current_price or bet.entry_price or 0),
                    "unrealized_pnl": float(bet.unrealized_pnl or 0),
                    "realized_pnl": float(bet.realized_pnl or 0),
                    "covered_fraction": float(bet.covered_fraction or 0.0),
                    "edge": float(bet.expected_value or 0) * 100,
                    "shares": float(bet.shares or 0),
                    "amount": float(bet.amount or 0),
                    "opened_at": bet.placed_at.isoformat() + "Z" if bet.placed_at else None,
                    "market_id": bet.market_id,
                    "market_type": wm.market_type if wm else None,
                    "threshold": float(wm.threshold) if wm and wm.threshold is not None else None,
                    "question": wm.question if wm else None,
                    "metric": wm.metric if wm else None,
                }
            )

        exposure_db = (
            db.query(func.coalesce(func.sum(Bet.amount), 0.0)).filter(Bet.status.in_(open_statuses)).scalar()
        ) or 0.0

        initial_capital = float(pf.initial_value) if pf and pf.initial_value else float(state.config.INITIAL_PORTFOLIO)
        # --- Dogru muhasebe katmanlari ---
        # 1) "Net kapanmis PnL": sadece kapanan betlerin realized_pnl toplami
        closed_realized = (
            db.query(func.coalesce(func.sum(Bet.realized_pnl), 0.0)).filter(Bet.status.in_(_closed_statuses)).scalar()
        ) or 0.0
        realized_pnl_db = round(float(closed_realized), 2)

        # 2) "Kapali+Acik PnL" ve "Toplam PnL": realized + unrealized
        equity_cash = (float(pf.cash_balance or 0.0) if pf else 0.0) + float(exposure_db) + float(unrealized_pnl_db)
        total_pnl = round(realized_pnl_db + float(unrealized_pnl_db), 2)

        # 3) Toplam entry fee (tum betlerden) + fee odenen islem sayisi
        total_entry_fees = (db.query(func.coalesce(func.sum(Bet.entry_fee), 0.0)).scalar()) or 0.0
        fee_charged_count = (db.query(func.count(Bet.id)).filter(Bet.entry_fee > 0).scalar()) or 0

        # 4. Available Cash (from Portfolio table)
        pf = db.query(Portfolio).filter(Portfolio.id == 1).first()
        available_cash = float(pf.cash_balance) if pf and pf.cash_balance is not None else 0.0

        # Total amount staked in settled bets (sum of all bet amounts
        # regardless of win/loss). ROI = PnL / total_stake, NOT PnL / initial.
        total_stake_settled = (
            db.query(func.coalesce(func.sum(Bet.amount), 0.0)).filter(Bet.status.in_(_closed_statuses)).scalar()
        ) or 0.0

        # Realized PnL from bets closed BEFORE today (for daily exposure cap)
        realized_before_today = (
            db.query(func.coalesce(func.sum(Bet.realized_pnl), 0.0))
            .filter(
                Bet.status.in_(_closed_statuses),
                or_(
                    Bet.settled_at < _today_start,
                    Bet.closed_at < _today_start,
                ),
            )
            .scalar()
        ) or 0.0

        # ROI for CLOSED bets: realized PNL / total stake (bet amounts)
        total_roi = roi_pct(realized_pnl_db, total_stake_settled)
        # Daily ROI: daily realized PNL / total stake settled today
        total_stake_today = (
            db.query(func.coalesce(func.sum(Bet.amount), 0.0))
            .filter(
                Bet.status.in_(_closed_statuses),
                or_(Bet.settled_at >= _today_start, Bet.closed_at >= _today_start),
            )
            .scalar()
        ) or 0.0
        daily_roi = roi_pct(daily_pnl, total_stake_today)

        # --- Sharpe Ratio & Max Drawdown ---
        import math

        sharpe_ratio = 0.0
        max_drawdown_pct = 0.0
        closed_bets = (
            db.query(Bet.realized_pnl, Bet.settled_at)
            .filter(Bet.status.in_(_closed_statuses))
            .order_by(Bet.settled_at.asc())
            .all()
        )
        if len(closed_bets) > 1:
            pnls = [float(b.realized_pnl or 0.0) for b in closed_bets]
            mean_pnl = sum(pnls) / len(pnls)
            std_pnl = math.sqrt(sum((p - mean_pnl) ** 2 for p in pnls) / len(pnls))
            sharpe_ratio = round(mean_pnl / std_pnl, 4) if std_pnl > 0 else 0.0

            # Max Drawdown: simulate portfolio from initial capital
            port_val = float(initial_capital)
            peak = port_val
            for b in closed_bets:
                port_val += float(b.realized_pnl or 0.0)
                if port_val > peak:
                    peak = port_val
                dd = (peak - port_val) / peak * 100 if peak > 0 else 0
                if dd > max_drawdown_pct:
                    max_drawdown_pct = round(dd, 2)

        # Scan loop saglik kontrolu
        scan_health = "unknown"
        minutes_since_scan = None
        if state.last_scan:
            elapsed = (datetime.now(timezone.utc).replace(tzinfo=None) - state.last_scan).total_seconds()
            minutes_since_scan = round(elapsed / 60)
            if elapsed < 900:
                scan_health = "healthy"
            elif elapsed < 1800:
                scan_health = "warning"
            else:
                scan_health = "dead"

        # Price poller saglik kontrolu (her 5 dk'da bir calisir)
        price_poller_health = "unknown"
        minutes_since_price_update = None
        if state.last_price_update:
            elapsed_pu = (datetime.now(timezone.utc).replace(tzinfo=None) - state.last_price_update).total_seconds()
            minutes_since_price_update = round(elapsed_pu / 60)
            if elapsed_pu < 600:
                price_poller_health = "healthy"
            elif elapsed_pu < 1200:
                price_poller_health = "warning"
            else:
                price_poller_health = "stalled"
        price_poller_running = bool(state.tasks.get("price_poller") and not state.tasks["price_poller"].done())

        # Calculate derived values
        equity = equity_cash  # Portfoy Degeri = cash + acik pozisyon + unrealized
        available_cash = float(pf.cash_balance or 0.0) if pf else 0.0  # Nakit (Hemen Cekilebilir)
        exposure = float(exposure_db)  # Acik Pozisyonlar Toplami
        max_exposure_allowed = round(
            max_exposure_cap(
                initial_capital,
                realized_before_today,
                state.config.TOTAL_EXPOSURE_PCT,
            ),
            2,
        )
        capital_basis = max(0.0, float(initial_capital + realized_before_today))

        # 2026-08-08 bugfix: max_openable NOW nakitle sinirli.
        # Eski formul (max_exposure - exposure) nakit ust sinirini gormezden
        # geliyordu -> "max acilabilir $884" derken cuzdanda $849 vardi.
        # Gercek acilabilir = min(nakit, exposure limitinden kalan).
        max_openable_now = round(
            min(
                available_cash,
                max(0.0, max_exposure_allowed - exposure),
            ),
            2,
        )

        return {
            "is_running": state.is_running,
            # 2026-08-19: hangi KOD calisiyor - restart dogrulamasinin tek kaynagi.
            # (Ders: 18 saatlik eski surec portu tuttu, yeni kod hic yuklenmedi,
            # "is_running True" eski surecin yanitiydi.)
            "code_version": _code_version(),
            "locked": state.locked,
            "scan_health": scan_health,
            "last_scan": state.last_scan.isoformat() + "Z" if state.last_scan else None,
            "minutes_since_last_scan": minutes_since_scan,
            "price_poller_health": price_poller_health,
            "price_poller_running": price_poller_running,
            "last_price_update": state.last_price_update.isoformat() + "Z" if state.last_price_update else None,
            "minutes_since_last_price_update": minutes_since_price_update,
            "portfolio": {
                # Yeni Turkce alanlar (yeni format)
                "sermaye": initial_capital,  # Baslangic Sermayesi
                "nakit": available_cash,  # Cekilebilir Nakit (Free Cash)
                "portfoy_degeri": equity,  # Portfoy Degeri = Sermaye + Realized PnL + Unrealized PnL
                "acik_pozisyonlar": exposure,  # Acik Pozisyonlar Toplami (Bet Tutari)
                "maks_pozisyon": max_exposure_allowed,  # Izin Verilen Maksimum Pozisyon
                "max_acilabilir": max_openable_now,  # Nakitle sinirli acilabilir tutar
                "kullanilan_pozisyon_pct": round(
                    (exposure / max_exposure_allowed * 100) if max_exposure_allowed > 0 else 0, 1
                ),
                # Meta kutulari
                "sermayeden_kalan": round(float(available_cash), 2),
                # Sermayeden Kalan = Mevcut Nakit Bakiyesi (cekilebilir para)
                "acik_betlerin_net_pnl": round(float(exposure) + float(unrealized_pnl_db), 2),
                # Acik Betlerin Net PnL = Acik Betlerin Toplami + Gerceklesmemis PnL
                # Acik betlerin toplam maliyeti ile su anki degerleri arasindaki fark
                # PnL
                "gunluk_pnl": daily_pnl,
                "gunluk_roi_pct": daily_roi,
                "gerceklenmis_pnl": float(realized_pnl_db),  # Kapanan Betlerden Kar/Zarar
                "gerceklenmemis_pnl": float(unrealized_pnl_db),  # Acik Pozisyonlardan Kar/Zarar (Kagit Uzerinde)
                "toplam_pnl": total_pnl,  # Toplam Kar/Zarar = Gerceklesmis + Gerceklesmemis
                "toplam_roi_pct": total_roi,
                "toplam_entry_fee": round(float(total_entry_fees), 2),  # Toplam giris ucreti
                "entry_fee_islem_sayisi": int(fee_charged_count),  # Fee odenen islem sayisi
                # Eski Ingilizce alanlar (Geriye uyumluluk - Frontend icin)
                "initial": initial_capital,
                "current": equity,
                "free_cash": available_cash,
                "daily_pnl": daily_pnl,
                "daily_roi": daily_roi,
                "unrealized_pnl": float(unrealized_pnl_db),
                "realized_pnl": float(realized_pnl_db),
                "total_pnl": total_pnl,
                "total_roi": total_roi,
                "total_entry_fee": round(float(total_entry_fees), 2),
                "entry_fee_trade_count": int(fee_charged_count),
                "exposure": exposure,
                "max_exposure": max_exposure_allowed,
                "max_openable_now": max_openable_now,
                "capital_basis": round(capital_basis, 2),
                "previous_day_realized_pnl": round(float(realized_before_today), 2),
                # Formuller (Seffaflik icin) — ekranda gosterilen degerlerin KAYNAGI.
                # portfoy_degeri o anki DB degerlerinden hesaplanir:
                # nakit + acik stake + acik PnL (Sermaye + toplam PnL DEGIL;
                # nakit gecmis reset/islemlerden gelen birikimli bakiyedir).
                "formullar": {
                    "portfoy_degeri": "Nakit + Acik Pozisyonlar Toplami + Gerceklesmemis PnL",
                    "nakit": "Portfolio tablosundaki birikimli nakit bakiyesi",
                    "acik_pozisyonlar": "Tum Acik Bet Tutari Toplami",
                    "toplam_pnl": "Gerceklesmis PnL + Gerceklesmemis PnL",
                    "sermaye_bazi": "Baslangic sermayesi + bugunden once kapanan betlerin net PnL'i",
                },
            },
            "stats": {
                "total_signals": total_signals_db,
                "total_bets": total_bets_db,
                "win_count": win_count,
                "loss_count": loss_count,
                "total_closed": win_count + loss_count,
                "last_scan": state.last_scan.isoformat() + "Z" if state.last_scan else None,
            },
            "limits": {
                "max_bet_pct": state.config.MAX_BET_PCT * 100,
                "max_exposure_pct": state.config.TOTAL_EXPOSURE_PCT * 100,
                "city_cap": state.config.CITY_CAP,
            },
            "metrics": {
                "sharpe_ratio": sharpe_ratio,
                "max_drawdown_pct": max_drawdown_pct,
            },
            "open_positions": open_positions,
        }
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})
    finally:
        db.close()


@app.get("/api/markets")
def get_markets(limit: int = 200):
    """Get future active weather markets AND recent missed signals (rejected bets).

    2026-08-17: 15k missed-signal + 1900 open market = 4.7MB JSON -> 12-20s /
    timeout ('baglaniyor'da kalma). Artik limitli: varsayilan 200, ?limit=N ile
    buyutulebilir. Dashboard hizi icin 200 yeterli.
    """
    from datetime import timedelta

    from database.models import Analysis, Bet, WeatherForecast, WeatherMarket
    from engine.calculator import Calculator

    db = get_db_session()
    try:
        now = datetime.now(timezone.utc).replace(tzinfo=None)

        # 1. Missed signals - SADECE son `limit` kadari (dashboard icin)
        # 15k satirin tamami serialized edilince 4.7MB / timeout oluyordu.
        missed_signals = (
            db.query(Analysis, WeatherMarket)
            .join(WeatherMarket, Analysis.market_id == WeatherMarket.id)
            .filter(Analysis.should_bet.is_(True))
            .filter(~Analysis.market_id.in_(db.query(Bet.market_id).filter(Bet.status.in_(OPEN_BET_STATUSES))))
            .order_by(Analysis.analyzed_at.desc())
            .limit(limit)
            .all()
        )

        market_list = []
        for analysis, m in missed_signals:
            market_list.append(
                {
                    "id": m.id,
                    "city": m.city,
                    "city_code": "SIGNAL",
                    "date": m.target_date.isoformat() if m.target_date else None,
                    "outcome_type": m.metric or "YES",
                    "strike_temp": float(m.threshold) if m.threshold else 0,
                    "current_yes_bid": float(m.yes_price) if m.yes_price else 0,
                    "current_no_bid": float(m.no_price) if m.no_price else 0,
                    "model_prob": float(analysis.estimated_probability),
                    "edge": float(analysis.edge),
                    "ev": safe_ev(analysis.estimated_probability, m.yes_price or 0.5),
                    "status": "REJECTED (Risk Cap)",
                }
            )

        # 2. Fetch other open markets (today + 7 days)
        # No limit: return ALL open markets so the frontend/comparison
        # scripts see the full picture.
        upper = now + timedelta(days=7)
        existing_ids = [m["id"] for m in market_list]
        markets = (
            db.query(WeatherMarket)
            .filter(
                WeatherMarket.target_date >= now,
                WeatherMarket.target_date <= upper,
                WeatherMarket.status == "open",
                ~WeatherMarket.id.in_(existing_ids) if existing_ids else True,
            )
            .limit(limit)
            .all()
        )

        # Batch-load forecasts for all open markets (one query, no N+1)
        market_ids = [m.id for m in markets]
        forecasts = (
            db.query(WeatherForecast)
            .filter(WeatherForecast.market_id.in_(market_ids))
            .order_by(WeatherForecast.market_id, WeatherForecast.fetched_at.desc())
            .all()
        )
        # Group forecasts by market_id (limit 8 per market)
        forecast_map: dict[str, list[WeatherForecast]] = {}
        for f in forecasts:
            if f.market_id not in forecast_map:
                forecast_map[f.market_id] = []
            if len(forecast_map[f.market_id]) < 8:
                forecast_map[f.market_id].append(f)

        calc = Calculator()
        for m in markets:
            if m.yes_price is None or m.threshold is None:
                continue
            current_price = float(m.yes_price)
            model_prob = current_price
            m_forecasts = forecast_map.get(m.id, [])
            if m_forecasts:
                latest_vals = [float(f.predicted_value) for f in m_forecasts]
                days_ahead = max((m.target_date.date() - now.date()).days, 1)
                model_prob = calc.estimate_probability(latest_vals, float(m.threshold), days_ahead)

            market_list.append(
                {
                    "id": m.id,
                    "city": m.city,
                    "city_code": "",
                    "date": m.target_date.isoformat() if m.target_date else None,
                    "outcome_type": m.metric or "YES",
                    "strike_temp": float(m.threshold),
                    "current_yes_bid": current_price,
                    "current_no_bid": m.no_price or (1 - current_price),
                    "model_prob": model_prob,
                    "edge": model_prob - current_price,
                    "ev": safe_ev(model_prob, current_price),
                    "status": "OPEN",
                }
            )

        return {"markets": market_list, "count": len(market_list)}
    except Exception as e:
        logger.error("Markets API error: %s", e)
        return JSONResponse(status_code=500, content={"error": str(e), "markets": []})
    finally:
        db.close()


@app.get("/api/bets")
def get_bets(status: str = "", limit: int = 100, offset: int = 0):
    """Get all bets with optional status filter and pagination.

    Query params:
      status  (str, optional)  -- comma-separated list of statuses to filter by.
                                Omitting returns ALL statuses.
      limit   (int, default 100)
      offset  (int, default 0)
    """
    db = get_db_session()
    try:
        q = db.query(Bet)
        if status:
            statuses = [s.strip() for s in status.split(",") if s.strip()]
            q = q.filter(Bet.status.in_(statuses))
        total = q.count()
        rows = q.order_by(Bet.placed_at.desc()).offset(offset).limit(limit).all()
        bets = []
        for b in rows:
            bets.append(
                {
                    "id": b.id,
                    "market_id": b.market_id,
                    "city": b.city or "",
                    "side": b.side or b.outcome or "YES",
                    "amount": float(b.amount or 0),
                    "entry_price": float(b.entry_price or b.price or 0),
                    "current_price": float(b.current_price or b.entry_price or b.price or 0),
                    "status": b.status,
                    "realized_pnl": float(b.realized_pnl or 0),
                    "unrealized_pnl": float(b.unrealized_pnl or 0),
                    "placed_at": b.placed_at.isoformat() if b.placed_at else None,
                    "settled_at": b.settled_at.isoformat() if b.settled_at else None,
                }
            )
        return {"bets": bets, "count": len(bets), "total": total}
    except Exception as e:
        logger.error("Bets API error: %s", e)
        return JSONResponse(status_code=500, content={"error": str(e), "bets": [], "count": 0, "total": 0})
    finally:
        db.close()


# Keep other endpoints (signals, history, cleanup, start, stop,
# reset, ws, loops, run_cli) exactly as they were.


@app.get("/api/signals")
def get_signals():
    """Get all currently active (open) bets with live edge/price data."""
    db = get_db_session()
    try:
        active_bets = (
            db.query(Bet).filter(Bet.status.in_(OPEN_BET_STATUSES)).order_by(Bet.placed_at.desc().nullslast()).all()
        )

        # Pre-fetch all WeatherMarket data in one query
        market_ids = {bet.market_id for bet in active_bets if bet.market_id}
        markets_by_id = {}
        if market_ids:
            for m in db.query(WeatherMarket).filter(WeatherMarket.id.in_(market_ids)).all():
                markets_by_id[m.id] = m

        # Pre-fetch latest Analysis per market_id in batch
        latest_analysis_by_market = {}
        if market_ids:
            from sqlalchemy import func as sa_func

            latest_subq = (
                db.query(
                    Analysis.market_id,
                    sa_func.max(Analysis.analyzed_at).label("max_ts"),
                )
                .filter(Analysis.market_id.in_(market_ids))
                .group_by(Analysis.market_id)
                .subquery()
            )
            for a in (
                db.query(Analysis)
                .join(
                    latest_subq,
                    (Analysis.market_id == latest_subq.c.market_id) & (Analysis.analyzed_at == latest_subq.c.max_ts),
                )
                .all()
            ):
                latest_analysis_by_market[a.market_id] = a

        # Pre-fetch origin analyses for entry_edge (by analysis_id)
        analysis_ids_needed = [bet.analysis_id for bet in active_bets if bet.analysis_id]
        origin_analyses_by_id = {}
        if analysis_ids_needed:
            for a in db.query(Analysis).filter(Analysis.id.in_(analysis_ids_needed)).all():
                origin_analyses_by_id[a.id] = a

        signals = []
        for bet in active_bets:
            market = markets_by_id.get(bet.market_id)
            res_date = market.target_date if market else None
            entry = bet.entry_price if bet.entry_price is not None else bet.price
            current = bet.current_price if bet.current_price is not None else bet.entry_price
            fair_value = None
            live_edge = None
            entry_edge = None
            move_pct = None
            try:
                latest = latest_analysis_by_market.get(bet.market_id)
                if latest:
                    fair_value = float(latest.estimated_probability)
                    if current is not None:
                        live_edge = fair_value - current
                if bet.analysis_id:
                    origin = origin_analyses_by_id.get(bet.analysis_id)
                    if origin:
                        entry_edge = float(origin.edge)
                if entry and current and entry > 0:
                    move_pct = (current - entry) / entry
            except Exception:
                pass
            signals.append(
                {
                    "id": bet.id,
                    "market_id": bet.market_id,
                    "city": bet.city or (market.city if market else "Unknown"),
                    "outcome": bet.side or bet.outcome or "YES",
                    "entry_price": entry,
                    "current_price": current,
                    "stake_amount": bet.amount or bet.stake_amount,
                    "unrealized_pnl": float(bet.unrealized_pnl or 0.0),
                    "realized_pnl": float(bet.realized_pnl or 0.0),
                    "covered_fraction": float(bet.covered_fraction or 0.0),
                    "fair_value": fair_value,
                    "edge": live_edge,
                    "entry_edge": entry_edge,
                    "live_edge": live_edge,
                    "move_pct": move_pct,
                    "placed_at": bet.placed_at.isoformat() if bet.placed_at else None,
                    "resolution_date": res_date.isoformat() if res_date else None,
                    "status": bet.status,
                    "market_type": market.market_type if market else None,
                    "threshold": float(market.threshold) if market and market.threshold is not None else None,
                    "strike_temp": float(market.threshold) if market and market.threshold is not None else None,
                    "question": market.question if market else None,
                    "metric": market.metric if market else None,
                }
            )
        return {"signals": signals, "count": len(signals)}
    finally:
        db.close()


@app.get("/api/city-bets")
def get_city_bets():
    """Active bets grouped by city - for first-page dashboard."""
    from collections import defaultdict
    from datetime import datetime, timezone, timedelta

    def _resolve_icao(city: str) -> str | None:
        """City name -> ICAO code via WeatherMarket."""
        row = (
            db.query(WeatherMarket.city_code)
            .filter(WeatherMarket.city.ilike(city), WeatherMarket.city_code.isnot(None))
            .first()
        )
        return row[0] if row else None

    def _get_forecast_temp(city: str, icao: str, metric: str, target_date: datetime) -> float | None:
        """Get latest temperature forecast (cache-first)."""
        from database.models import WeatherForecast

        forecasts = (
            db.query(WeatherForecast)
            .filter(
                WeatherForecast.city.ilike(icao),
                WeatherForecast.metric == metric,
                WeatherForecast.target_date == target_date,
                WeatherForecast.source.isnot(None),
            )
            .order_by(WeatherForecast.fetched_at.desc())
            .all()
        )
        if not forecasts:
            return None
        latest_by_source = {}
        for f in forecasts:
            if f.source not in latest_by_source:
                latest_by_source[f.source] = f.predicted_value
        values = list(latest_by_source.values())
        if not values:
            return None
        return sum(values) / len(values)

    db = get_db_session()
    try:
        target_date = (datetime.now(timezone.utc) + timedelta(days=2)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        pf = db.query(Portfolio).filter(Portfolio.id == 1).first()
        portfolio_value = (pf.total_value or 0) if pf else 0
        portfolio_initial = (pf.initial_value or 1000) if pf else 1000

        active_bets = db.query(Bet).filter(Bet.status.in_(OPEN_BET_STATUSES)).order_by(Bet.placed_at.desc()).all()

        by_city = defaultdict(list)
        for b in active_bets:
            if b.side and b.side.upper() == "YES":
                city_key = (b.city or "").lower()
                by_city[city_key].append(b)

        # Aktif bet olan sehirleri listele (city-bets = acik pozisyonlar)
        cities_out = []
        for city_key in sorted(by_city):
            city = by_city[city_key][0].city
            bets = by_city[city_key]
            total_pnl = sum(float(b.unrealized_pnl or 0) for b in bets)
            total_stake = sum(float(b.amount or 0) for b in bets)
            icao = _resolve_icao(city)
            temp = _get_forecast_temp(city, icao, "temperature_max", target_date) if icao else None

            bet_details = []
            for b in bets:
                market = db.query(WeatherMarket).filter(WeatherMarket.id == b.market_id).first()
                threshold = int(market.threshold) if market and market.threshold is not None else None
                bet_details.append(
                    {
                        "id": b.id,
                        "market_id": b.market_id,
                        "threshold": threshold,
                        "side": b.side,
                        "amount": float(b.amount or 0),
                        "entry_price": float(b.entry_price or b.price or 0),
                        "current_price": float(b.current_price or b.price or 0),
                        "pnl": float(b.unrealized_pnl or 0),
                        "shares": float(b.shares or 0),
                        "placed_at": b.placed_at.isoformat() if b.placed_at else None,
                        "target_date": market.target_date.isoformat() if market and market.target_date else None,
                    }
                )

            bet_details.sort(key=lambda x: x["threshold"] or 0)
            cities_out.append(
                {
                    "city": city,
                    "city_display": city.title().replace("newyork", "New York"),
                    "forecast_temp": round(temp, 1) if temp else None,
                    "target_date": target_date.isoformat(),
                    "total_pnl": round(total_pnl, 2),
                    "total_stake": round(total_stake, 2),
                    "bet_count": len(bets),
                    "bets": bet_details,
                }
            )

        return {
            "portfolio_value": round(portfolio_value, 2),
            "portfolio_initial": portfolio_initial,
            "total_pnl": round(sum(c["total_pnl"] for c in cities_out), 2),
            "total_stake": round(sum(c["total_stake"] for c in cities_out), 2),
            "total_bets": sum(c["bet_count"] for c in cities_out),
            "bet_amount": bot_config.strategy.flat_bet_usd,
            "spread": 0,
            "enabled": True,
            "cities": cities_out,
        }
    finally:
        db.close()


@app.get("/api/history")
def get_history():
    """Get settled bet history with win/loss stats."""
    db = get_db_session()
    try:
        from sqlalchemy import case, func

        # True settlement stats: won+lost+settled+closed_early+closed
        # closed_early bets are real exits - their PnL is realized cash.
        # closed bets (rotation) are also real exits.
        # Excluding them from stats gives a misleadingly small picture.
        real_settled_statuses = ["settled", "won", "lost", "closed_early", "closed"]

        stats_q = (
            db.query(
                func.count(Bet.id),
                func.sum(case((Bet.realized_pnl > 0, 1), else_=0)),
                func.sum(case((Bet.realized_pnl <= 0, 1), else_=0)),
                func.coalesce(func.sum(Bet.amount), 0.0),
                func.coalesce(func.sum(Bet.realized_pnl), 0.0),
                func.coalesce(func.sum(case((Bet.realized_pnl > 0, Bet.realized_pnl), else_=0.0)), 0.0),
                func.coalesce(func.sum(case((Bet.realized_pnl <= 0, func.abs(Bet.realized_pnl)), else_=0.0)), 0.0),
            )
            .filter(Bet.status.in_(real_settled_statuses))
            .one()
        )
        total_won = stats_q[1] or 0
        total_lost = stats_q[2] or 0
        total_stake_all = float(stats_q[3] or 0)
        total_pnl_all = float(stats_q[4] or 0)
        total_win_pnl = float(stats_q[5] or 0)
        total_loss_pnl = float(stats_q[6] or 0)

        # closed_early count and PnL (separate category)
        ce_q = (
            db.query(
                func.count(Bet.id),
                func.coalesce(func.sum(Bet.amount), 0.0),
                func.coalesce(func.sum(Bet.pnl), 0.0),
            )
            .filter(Bet.status == "closed_early")
            .one()
        )
        total_closed_early = ce_q[0] or 0
        ce_pnl = float(ce_q[2] or 0)

        # Average edge from settled bets (via Analysis join)
        avg_edge_q = (
            db.query(func.coalesce(func.avg(Analysis.edge), 0.0))
            .join(Bet, Bet.analysis_id == Analysis.id)
            .filter(Bet.status.in_(real_settled_statuses), Analysis.edge.isnot(None))
            .scalar()
        )
        avg_edge = float(avg_edge_q or 0.0)

        # History list: all settled + closed_early + closed (most recent 300)
        all_closed_statuses = ["settled", "won", "lost", "closed_early", "closed"]
        # Use coalesce(settled_at, closed_at) for correct ordering
        close_date = func.coalesce(Bet.settled_at, Bet.closed_at)
        settled_bets = (
            db.query(Bet)
            .filter(Bet.status.in_(all_closed_statuses))
            .order_by(close_date.desc(), Bet.placed_at.desc())
            .limit(300)
            .all()
        )

        # Batch-load analyses for edge data (N+1 fix)
        bet_analysis_ids = [b.analysis_id for b in settled_bets if b.analysis_id]
        bet_analyses = {}
        if bet_analysis_ids:
            for a in db.query(Analysis).filter(Analysis.id.in_(bet_analysis_ids)).all():
                bet_analyses[a.id] = a

        history = []
        for bet in settled_bets:
            pnl = bet.pnl or bet.realized_pnl or 0.0
            stake = bet.amount or 0.0
            roi = roi_pct(pnl, stake)
            # Get actual edge from Analysis (net edge after slippage+fee)
            analysis = bet_analyses.get(bet.analysis_id) if bet.analysis_id else None
            edge_pct = round((analysis.edge or 0) * 100, 2) if analysis and analysis.edge else None
            # Determine exit type code from status + close_reason
            if bet.status == "closed_early" and bet.close_reason:
                exit_type = "OT"
            elif bet.status == "closed" and bet.close_reason:
                cr = bet.close_reason.lower()
                if cr == "rotation":
                    exit_type = "RT"
                elif cr == "tie_loser":
                    exit_type = "TL"
                else:
                    exit_type = "CL"
            else:
                exit_type = "ST"  # settlement (Polymarket resolved)

            history.append(
                {
                    "id": bet.id,
                    "city": bet.city,
                    "strike_temp": float(bet.strike_temp) if bet.strike_temp is not None else None,
                    "outcome": bet.side or "YES",
                    "entry_price": bet.price,
                    "stake_amount": stake,
                    "realized_pnl": pnl,
                    "roi": round(roi, 2),
                    "edge": edge_pct,
                    "result": "WIN" if pnl > 0 else ("ROTATION" if exit_type == "RT" else "LOSS"),
                    "placed_at": bet.placed_at.isoformat() if bet.placed_at else None,
                    "settled_at": (bet.settled_at.isoformat() if bet.settled_at else None),
                    "closed_at": (bet.closed_at.isoformat() if bet.closed_at else None),
                    "exit_type": exit_type,
                }
            )
        win_rate = win_rate_pct(total_won, total_won + total_lost)
        overall_roi = roi_pct(total_pnl_all, total_stake_all)
        profit_factor = round(total_win_pnl / total_loss_pnl, 2) if total_loss_pnl > 0 else 0.0
        # Realized performance split by entry-price band. This deliberately
        # uses closed bets only; open/unrealized PnL must not contaminate ROI.
        price_bands = [(i / 100, (i + 10) / 100) for i in range(10, 90, 10)] + [(0.90, 0.95)]
        roi_by_price_band = []
        closed_for_bands = db.query(Bet).filter(Bet.status.in_(all_closed_statuses)).all()
        for band_min, band_max in price_bands:
            in_band = []
            for bet in closed_for_bands:
                entry = bet.entry_price if bet.entry_price is not None else bet.price
                if entry is not None and band_min <= float(entry) < band_max:
                    in_band.append(bet)
            stake = sum(float(b.amount or b.stake_amount or 0.0) for b in in_band)
            pnl = sum(float(b.pnl if b.pnl is not None else b.realized_pnl or 0.0) for b in in_band)
            wins = sum(1 for b in in_band if (b.pnl if b.pnl is not None else b.realized_pnl or 0.0) > 0)
            roi_by_price_band.append(
                {
                    "band": f"{band_min:.2f}-{band_max:.2f}",
                    "min_price": band_min,
                    "max_price": band_max,
                    "trades": len(in_band),
                    "wins": wins,
                    "losses": len(in_band) - wins,
                    "stake": round(stake, 2),
                    "pnl": round(pnl, 2),
                    "roi": round(roi_pct(pnl, stake), 2),
                    "win_rate": round(win_rate_pct(wins, len(in_band)), 2),
                }
            )
        return {
            "history": history,
            "roi_by_price_band": roi_by_price_band,
            "stats": {
                "total_won": total_won,
                "total_lost": total_lost,
                "total_closed_early": total_closed_early,
                "closed_early_pnl": round(ce_pnl, 2),
                "win_rate": round(win_rate, 2),
                "overall_roi": round(overall_roi, 2),
                "total_stake": round(total_stake_all, 2),
                "total_pnl": round(total_pnl_all, 2),
                "total_win_pnl": round(total_win_pnl, 2),
                "total_loss_pnl": round(total_loss_pnl, 2),
                "profit_factor": profit_factor,
                "avg_edge": round(avg_edge * 100, 2) if avg_edge else 0.0,
                "roi_by_price_band": roi_by_price_band,
            },
        }
    finally:
        db.close()


@app.get("/api/equity-curve")
def get_equity_curve():
    """Daily equity curve from ALL closed bets (no limit).

    SINGLE SOURCE: Bet.realized_pnl, statuses won/lost/settled/closed_early
    AND rotation-"closed" (2026-10-13 fix: "closed" eksikti, grafik rotation
    zararlarini gostermeyip ~800 yuksek ciziyordu).
    Returns [{date, pnl, count}] for every day that had at least one closure.
    The frontend starts from INITIAL_PORTFOLIO and accumulates daily PnL.
    """
    from sqlalchemy import func

    db = get_db_session()
    try:
        initial = state.config.INITIAL_PORTFOLIO
        closed_statuses = ("won", "lost", "settled", "closed_early", "closed")
        close_col = func.coalesce(Bet.settled_at, Bet.closed_at)
        # SQLite: use date() function to extract calendar date from datetime string
        day_expr = func.date(close_col)

        # Group PnL by calendar date (UTC)
        rows = (
            db.query(
                day_expr.label("day"),
                func.sum(Bet.realized_pnl).label("daily_pnl"),
                func.count(Bet.id).label("cnt"),
            )
            .filter(Bet.status.in_(closed_statuses))
            .group_by(day_expr)
            .order_by(day_expr.asc())
            .all()
        )

        points = []
        running = initial
        for row in rows:
            # row.day is "YYYY-MM-DD" string from SQLite date()
            day_str = row.day  # "2026-06-24"
            pnl = float(row.daily_pnl or 0)
            running += pnl
            # Format: "24 Haz"
            d = datetime.strptime(day_str, "%Y-%m-%d")
            label = f"{d.day} {TR_MONTHS[d.month]}"
            points.append(
                {
                    "date": label,
                    "value": round(running, 2),
                    "pnl": round(pnl, 2),
                    "count": row.cnt,
                }
            )

        # Add today with current unrealized value
        unrealized = (
            db.query(func.coalesce(func.sum(Bet.unrealized_pnl), 0.0))
            .filter(Bet.status.in_(OPEN_BET_STATUSES))
            .scalar()
        ) or 0.0
        realized_now = running - initial  # all realized PnL accumulated
        today_val = initial + realized_now + float(unrealized)
        today = datetime.now(timezone.utc).replace(tzinfo=None)
        label = f"{today.day} {TR_MONTHS[today.month]}"
        if points and points[-1]["date"] == label:
            points[-1]["value"] = round(today_val, 2)
        else:
            points.append(
                {
                    "date": label,
                    "value": round(today_val, 2),
                    "pnl": 0,
                    "count": 0,
                }
            )

        return {"initial": initial, "points": points}
    except Exception as e:
        logger.error("Equity curve error: %s", e)
        return JSONResponse(
            status_code=500,
            content={"error": str(e), "initial": config.INITIAL_PORTFOLIO, "points": []},
        )
    finally:
        db.close()


@app.get("/api/slippage")
def get_slippage():
    """Return recent slippage data from analyses joined with market info."""
    db = get_db_session()
    try:
        rows = (
            db.query(
                Analysis,
                WeatherMarket.city,
                Bet.side,
                Bet.entry_price,
                Bet.pnl,
                Bet.status,
            )
            .outerjoin(WeatherMarket, WeatherMarket.id == Analysis.market_id)
            .outerjoin(Bet, Bet.analysis_id == Analysis.id)
            .filter(Analysis.slippage_pct.isnot(None))
            .order_by(Analysis.analyzed_at.desc())
            .limit(50)
            .all()
        )

        entries = []
        for analysis, city, _bet_side, entry_price, bet_pnl, _bet_status in rows:
            # Use Analysis fields for expected values, Bet fields for actuals
            expected_price = round(float(analysis.market_implied_prob or 0), 4)
            side = analysis.recommended_side or "-"
            # entry_price: 0 if no bet placed (frontend expects number)
            entry_price_val = round(float(entry_price), 4) if entry_price is not None else 0.0
            # result: PENDING if no bet, WIN/LOSS if bet settled
            if bet_pnl is not None:
                result = "WIN" if bet_pnl > 0 else "LOSS"
            else:
                result = "PENDING"
            entries.append(
                {
                    "id": str(analysis.id),
                    "city": city or "-",
                    "side": side,
                    "expected_price": expected_price,
                    "entry_price": entry_price_val,
                    "slippage_pct": round(float(analysis.slippage_pct), 6),  # as decimal (0.005)
                    "result": result,
                    "analyzed_at": (analysis.analyzed_at.isoformat() if analysis.analyzed_at else None),
                }
            )
        return {"slippage": entries}
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})
    finally:
        db.close()


@app.post("/api/cleanup")
def cleanup_old_data(_key: str = Depends(verify_api_key)):
    """Cancel stale open bets and refund their single-fill stakes."""
    db = get_db_session()
    try:
        _ts = datetime.now(timezone.utc).replace(tzinfo=None)
        _today_start = _ts.replace(hour=0, minute=0, second=0, microsecond=0)
        stale_analyses = (
            db.query(Analysis)
            .filter(Analysis.should_bet.is_(True), Analysis.analyzed_at < _today_start)
            .delete(synchronize_session=False)
        )
        stale_bets = db.query(Bet).filter(Bet.status.in_(OPEN_BET_STATUSES), Bet.placed_at < _today_start).all()
        cancelled = 0
        for bet in stale_bets:
            bet.status = "cancelled"
            bet.settled_at = datetime.now(timezone.utc).replace(tzinfo=None)

            from utils.accounting import credit_sale

            refund_amount = float(bet.amount or 0)

            credit_sale(db, refund_amount, f"cleanup_refund:bet_{bet.id}")
            cancelled += 1
        db.commit()
        return {"deleted_analyses": stale_analyses, "cancelled_bets": cancelled}
    finally:
        db.close()


@app.post("/api/start")
async def start_bot(_key: str = Depends(verify_api_key)):
    """Start the scan-and-bet and settlement background loops."""
    async with state.start_stop_lock:
        if state.is_running:
            return {"status": "already_running"}
        state.is_running = True
        state.locked = False
        state.tasks["scan_and_bet"] = asyncio.create_task(scan_and_bet_loop(state))
        state.tasks["settlement"] = asyncio.create_task(settlement_loop(state))
        state.tasks["price_poller"] = asyncio.create_task(price_poller_loop(state))
        state.tasks["snapshot"] = asyncio.create_task(snapshot_loop(state))
        return {"status": "started"}


@app.post("/api/stop")
async def stop_bot(_key: str = Depends(verify_api_key)):
    """Stop all background loops and cancel pending tasks."""
    async with state.start_stop_lock:
        state.is_running = False
        tasks_to_await = []
        for t in list(state.tasks.values()):
            if not t.done():
                t.cancel()
                tasks_to_await.append(t)
        if tasks_to_await:
            await asyncio.gather(*tasks_to_await, return_exceptions=True)
        state.tasks.clear()
        return {"status": "stopped"}


@app.post("/api/restart")
async def restart_bot(_key: str = Depends(verify_api_key)):
    """Kod guncelleme restart'i - islem kasitli olarak exit(1) ile cikar.

    Windows servis yoneticisinin (SCM) JunboBot failure-recovery ayari
    (RESTART 5s/10s/30s, `sc qfailure JunboBot`) sayesinde surec beklenmedik
    cikista OTOMATIK yeniden baslatilir ve diskteki GUNCEL kod yuklenir.
    /api/stop tek basina yetersiz: sadece loop'lari durdurur, ayni surec
    eski kodla yasamaya devam eder. Non-admin shell LocalSystem servisini
    dogrudan restart edemedigi icin (2026-08-18 kullanici: "onaysiz yap")
    onaysiz restart yolu bu endpoint'tir. SQLite WAL crash-safe'dir.
    """
    logger.warning("RESTART endpoint tetiklendi - surec exit(1) ile cikiyor, SCM yeniden baslatacak")
    import os as _os

    _os._exit(1)


@app.post("/api/reset")
async def reset_bot(_key: str = Depends(verify_api_key)):
    """Reset the bot state and clear in-flight DB rows WITHOUT auto-restart."""
    # Silmeden ONCE backup al - asla veri kaybi olmasin
    try:
        from db_backup import create_backup

        create_backup("pre_reset")
    except Exception as e:
        logger.warning("Pre-reset backup failed: %s", e)

    # Bets ve portfolio'yu parquet'a arsivle (reset sonrasi kurtarma icin)
    try:
        from database.db_cleanup import archive_bets_and_portfolio

        archive_bets_and_portfolio()
    except Exception as e:
        logger.warning("Pre-reset archive failed: %s", e)

    async with state.start_stop_lock:
        state.is_running = False
        tasks_to_await = []
        for t in list(state.tasks.values()):
            if not t.done():
                t.cancel()
                tasks_to_await.append(t)
        if tasks_to_await:
            await asyncio.gather(*tasks_to_await, return_exceptions=True)
        state.tasks.clear()

        db = get_db_session()
        try:
            # Clear all operational data
            db.query(Bet).delete()
            db.query(Analysis).delete()

            # Reset portfolio to exactly 1000
            pf = db.query(Portfolio).filter(Portfolio.id == 1).first()
            if not pf:
                pf = Portfolio(id=1)
                db.add(pf)

            pf.cash_balance = config.INITIAL_PORTFOLIO
            pf.initial_value = config.INITIAL_PORTFOLIO
            pf.current_value = config.INITIAL_PORTFOLIO
            pf.total_value = config.INITIAL_PORTFOLIO
            pf.total_realized_pnl = 0.0
            pf.daily_pnl = 0.0
            pf.total_won = 0
            pf.total_lost = 0

            db.commit()

            # Reset in-memory state
            state.total_signals = 0
            state.total_bets = 0
            state.last_scan = None

            return {
                "status": "reset",
                "message": "Sistem sifirlandi. Lutfen manuel olarak baslatin.",
                "portfolio": {
                    "current": config.INITIAL_PORTFOLIO,
                    "exposure": 0.0,
                    "realized_pnl": 0.0,
                    "unrealized_pnl": 0.0,
                },
            }
        except Exception as e:
            db.rollback()
            logger.error("Reset error: %s", e)
            return JSONResponse(status_code=500, content={"error": str(e)})
        finally:
            db.close()


@app.get("/api/health-check")
def get_health_check():
    """Comprehensive health check for bot performance evaluation."""
    from datetime import timedelta

    db = get_db_session()
    try:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        h24 = now - timedelta(hours=24)
        h48 = now - timedelta(hours=48)

        # 1. Activity in last 24h (2026-08-19 fix: h48 -> h24, etiket "24h"
        # yanilticiydi; pass_reasons 48h kalir)
        bets_opened_24h = (
            db.query(Bet)
            .filter(
                Bet.placed_at >= h24,
                Bet.status.in_(OPEN_BET_STATUSES),
            )
            .count()
        )

        # 2. PASS reasons
        pass_analyses = (
            db.query(Analysis)
            .filter(
                Analysis.analyzed_at >= h48,
                Analysis.should_bet.is_(False),
            )
            .order_by(Analysis.analyzed_at.desc())
            .limit(20)
            .all()
        )

        pass_reasons = []
        for a in pass_analyses:
            pass_reasons.append(
                {
                    "market_id": a.market_id,
                    "edge_pct": round((a.edge or 0) * 100, 2),
                    "reason": a.reason or "Bilinmeyen neden",
                    "time": a.analyzed_at.isoformat() + "Z" if a.analyzed_at else None,
                }
            )

        # 3. Edge distribution for all closed bets (settled + closed_early)
        settled_bet_statuses = ["won", "lost", "settled", "closed_early"]
        settled_for_edge = db.query(Bet).filter(Bet.status.in_(settled_bet_statuses)).all()

        # Batch-load analyses for all bets (N+1 fix)
        analysis_ids = [b.analysis_id for b in settled_for_edge if b.analysis_id]
        analyses_by_id = {}
        if analysis_ids:
            for a in db.query(Analysis).filter(Analysis.id.in_(analysis_ids)).all():
                analyses_by_id[a.id] = a

        edge_values = []
        for b in settled_for_edge:
            if b.analysis_id:
                analysis = analyses_by_id.get(b.analysis_id)
                if analysis:
                    edge_values.append(
                        {
                            "bet_id": b.id,
                            "raw_edge_pct": (round((analysis.raw_edge or 0) * 100, 2) if analysis.raw_edge else None),
                            "net_edge_pct": (round((analysis.edge or 0) * 100, 2) if analysis.edge else None),
                            "slippage_pct": (
                                round((analysis.slippage_pct or 0) * 100, 2)
                                if hasattr(analysis, "slippage_pct") and analysis.slippage_pct
                                else None
                            ),
                            "market_id": b.market_id,
                            "city": b.city,
                            "stake": b.stake_amount,
                            "status": b.status,
                            "pnl": b.pnl or 0.0,
                        }
                    )

        net_edges = [e["net_edge_pct"] for e in edge_values if e["net_edge_pct"] is not None]
        avg_net_edge = sum(net_edges) / len(net_edges) if net_edges else 0
        min_net_edge = min(net_edges) if net_edges else 0
        max_net_edge = max(net_edges) if net_edges else 0

        # 4. All-Time Closed Bets Summary (settled + closed_early)
        # 2026-08-19 tutarlilik: KPI ile ayni tanim - TUM sonuclanmis (closed
        # DAHIL), win = realized_pnl > 0. Eski: closed haric + pnl sutunu.
        settled_all = (
            db.query(Bet)
            .filter(
                Bet.status.in_(("won", "lost", "settled", "closed_early", "closed")),
            )
            .all()
        )

        def _bet_pnl(b: Bet) -> float:
            """Tek kaynak: realized_pnl, yoksa legacy pnl."""
            return float(b.realized_pnl if b.realized_pnl is not None else (b.pnl or 0.0))

        def _is_rotation(b: Bet) -> bool:
            return b.status in ("closed", "closed_early") and (b.close_reason or "").lower() == "rotation"

        total_settled = len(settled_all)
        wins_all = sum(1 for b in settled_all if _bet_pnl(b) > 0)
        losses_all = sum(1 for b in settled_all if _bet_pnl(b) <= 0)
        win_rate_all = win_rate_pct(wins_all, total_settled)
        total_pnl_all_health = sum(_bet_pnl(b) for b in settled_all)
        total_stake_all_health = sum(b.amount or 0.0 for b in settled_all)
        roi_all = roi_pct(total_pnl_all_health, total_stake_all_health)

        # 4a. Rotation vs settlement breakdown. Rotation closes are real
        # exits but they are not settlement wins/losses; reporting them as
        # one pool makes the health verdict misleading for spread mode.
        settlement_all = [b for b in settled_all if b.status in ("won", "lost", "settled")]
        rotation_all = [b for b in settled_all if _is_rotation(b)]
        settlement_wins_all = sum(1 for b in settlement_all if _bet_pnl(b) > 0)
        settlement_losses_all = len(settlement_all) - settlement_wins_all
        settlement_pnl_all = sum(_bet_pnl(b) for b in settlement_all)
        rotation_pnl_all = sum(_bet_pnl(b) for b in rotation_all)
        settlement_win_rate_all = win_rate_pct(settlement_wins_all, len(settlement_all))

        # 4b. Exit type breakdown for wins/losses (donut charts)
        # Early exits: rotation / tie-loser / manual. Settlement = ST.
        wins_by_exit = {"RT": 0, "TL": 0, "CL": 0, "OT": 0, "ST": 0}
        losses_by_exit = {"RT": 0, "TL": 0, "CL": 0, "OT": 0, "ST": 0}
        for b in settled_all:
            is_win = _bet_pnl(b) > 0
            code = "ST"
            if b.status in ("closed", "closed_early") and b.close_reason:
                cr = b.close_reason.lower()
                if cr == "rotation":
                    code = "RT"
                elif cr == "tie_loser":
                    code = "TL"
                elif b.status == "closed":
                    code = "CL"
                else:
                    code = "OT"
            if is_win:
                wins_by_exit[code] = wins_by_exit.get(code, 0) + 1
            else:
                losses_by_exit[code] = losses_by_exit.get(code, 0) + 1

        # 5. Red Flags - son 48 saatlik verilere gore
        red_flags = []

        # 5a. Son 48 saat: rotation ve settlement ayri degerlendirilir.
        recent_bets = [
            b for b in settled_all if ((b.settled_at and b.settled_at >= h48) or (b.closed_at and b.closed_at >= h48))
        ]
        recent_total = len(recent_bets)
        recent_wins = sum(1 for b in recent_bets if _bet_pnl(b) > 0)
        recent_losses = sum(1 for b in recent_bets if _bet_pnl(b) <= 0)
        recent_net_pnl = round(sum(_bet_pnl(b) for b in recent_bets), 2)
        recent_win_rate = win_rate_pct(recent_wins, recent_total)

        recent_rotation = [b for b in recent_bets if _is_rotation(b)]
        recent_settlement = [b for b in recent_bets if b.status in ("won", "lost", "settled")]
        recent_rotation_pnl = round(sum(_bet_pnl(b) for b in recent_rotation), 2)
        recent_settlement_pnl = round(sum(_bet_pnl(b) for b in recent_settlement), 2)
        recent_settlement_wins = sum(1 for b in recent_settlement if _bet_pnl(b) > 0)
        recent_settlement_win_rate = win_rate_pct(recent_settlement_wins, len(recent_settlement))

        if recent_total >= 10 and recent_losses >= 7:
            if recent_net_pnl < 0:
                red_flags.append(
                    {
                        "severity": "critical",
                        "message": (
                            f"Son 48 saatte {recent_losses} kayip "
                            f"(toplam {recent_total}), net PnL ${recent_net_pnl:.2f}. "
                            f"Rotation maliyeti ${recent_rotation_pnl:.2f}. "
                            f"Kalibrasyon/strateji bozuk olabilir."
                        ),
                        "action": "Botu durdur ve kalibrasyonu kontrol et.",
                    }
                )
            else:
                red_flags.append(
                    {
                        "severity": "info",
                        "message": (
                            f"Son 48 saatte {recent_losses} kapanis zararla kapandi "
                            f"ama net PnL +${recent_net_pnl:.2f} "
                            f"(rotation ${recent_rotation_pnl:.2f}, "
                            f"settlement +${recent_settlement_pnl:.2f}). "
                            f"Kayip sayisi tek basina yaniltici."
                        ),
                        "action": "Rotation maliyetini izle; settlement sonucu pozitif.",
                    }
                )

        if state.is_running and bets_opened_24h == 0:
            any_analyses = db.query(Analysis).filter(Analysis.analyzed_at >= h48).count()
            if any_analyses > 0:
                red_flags.append(
                    {
                        "severity": "warning",
                        "message": (
                            f"Son 24 saatte {any_analyses} analiz yapildi"
                            f" ama hic bet acilmadi."
                            f" Edge threshold cok yuksek olabilir."
                        ),
                        "action": "min_edge'i dusur veya marketleri kontrol et.",
                    }
                )
            else:
                red_flags.append(
                    {
                        "severity": "info",
                        "message": ("Son 24 saatte hic analiz yapilmadi. Market taramasi calisiyor mu?"),
                        "action": "Market taramasini kontrol et.",
                    }
                )

        if net_edges and all(e < 2.5 for e in net_edges):
            red_flags.append(
                {
                    "severity": "critical",
                    "message": (
                        f"Tum net edge'ler %2.5 altinda (ortalama: %{avg_net_edge:.1f}). Maliyeti karsilamiyor."
                    ),
                    "action": ("Botu durdur. min_edge veya kalibrasyon ayarlarini gozden gecir."),
                }
            )

        if recent_total >= 5 and recent_win_rate < 50:
            if recent_net_pnl < 0:
                red_flags.append(
                    {
                        "severity": "critical",
                        "message": (
                            f"Son 48 saatte win rate %{recent_win_rate:.1f} "
                            f"(net PnL ${recent_net_pnl:.2f}). Model tahminleri guvenilmez."
                        ),
                        "action": "Kalibrasyon verisini kontrol et, evrim calistir.",
                    }
                )
            else:
                red_flags.append(
                    {
                        "severity": "info",
                        "message": (
                            f"Son 48 saatte win rate %{recent_win_rate:.1f} gorunuyor "
                            f"ama net PnL +${recent_net_pnl:.2f}; rotation kapanislari sayiliyor. "
                            f"Settlement win rate %{recent_settlement_win_rate:.1f}."
                        ),
                        "action": "Settlement win rate'i esas al; rotation oranini izle.",
                    }
                )

        open_total = db.query(Bet).filter(Bet.status.in_(OPEN_BET_STATUSES)).count()
        if bets_opened_24h > 50 or open_total > 50:
            red_flags.append(
                {
                    "severity": "warning",
                    "message": (
                        f"Asiri bahis: 24s'de {bets_opened_24h} acilan, {open_total} acik. Risk yonetimi asiliyor."
                    ),
                    "action": "min_edge'i yukselt, Kelly fraction'i dusur.",
                }
            )

        if recent_net_pnl < 0 and recent_total >= 5:
            red_flags.append(
                {
                    "severity": "warning",
                    "message": (f"Son 48 saatte net PnL negatif: ${recent_net_pnl:.2f}. Zarar trendi devam ediyor."),
                    "action": "Botu izlemeye devam et. 3 gun sonunda karar ver.",
                }
            )

        # 6. Daily PnL Timeline - every day the bot has been running, up to today.
        # Previously this only looked 1 day into the past (yesterday) plus 29
        # days into the future, so any day older than yesterday (e.g. 16/07,
        # 17/07) never appeared. Now it anchors at the first bet and stops at
        # today, so the full history is shown with no $0 future placeholders and
        # no empty padding before the first real betting day.
        from sqlalchemy import func, or_

        earliest = db.query(func.min(Bet.placed_at)).scalar()
        if earliest:
            days_back = max((now.date() - earliest.date()).days, 1)
        else:
            days_back = 1

        daily_pnl = []
        for i in range(-days_back, 1):
            day_start = (now + timedelta(days=i)).replace(hour=0, minute=0, second=0, microsecond=0)
            day_end = (now + timedelta(days=i + 1)).replace(hour=0, minute=0, second=0, microsecond=0)
            day_bets = (
                db.query(Bet)
                .filter(
                    or_(
                        Bet.settled_at >= day_start,
                        Bet.closed_at >= day_start,
                    ),
                    or_(
                        Bet.settled_at < day_end,
                        Bet.closed_at < day_end,
                    ),
                    Bet.status.in_(("won", "lost", "settled", "closed_early", "closed")),
                )
                .all()
            )
            day_pnl = sum(_bet_pnl(b) for b in day_bets)
            day_stake = sum(b.amount or 0.0 for b in day_bets)
            day_wins = sum(1 for b in day_bets if _bet_pnl(b) > 0)
            day_losses = sum(1 for b in day_bets if _bet_pnl(b) <= 0)
            day_total = day_wins + day_losses
            daily_pnl.append(
                {
                    "date": f"{day_start.day}/{day_start.month}",
                    "pnl": round(day_pnl, 2),
                    "stake": round(day_stake, 2),
                    "wins": day_wins,
                    "losses": day_losses,
                    "total": day_total,
                    "win_rate": round(day_wins / day_total * 100, 1) if day_total > 0 else 0.0,
                    "roi": round(day_pnl / day_stake * 100, 2) if day_stake > 0 else 0.0,
                }
            )
        # Ascending order already: 17/07, 18/07, 19/07, ... (no reverse needed)

        # 7. Overall verdict
        if not red_flags or all(f["severity"] == "info" for f in red_flags):
            verdict = "healthy"
        elif any(f["severity"] == "critical" for f in red_flags):
            verdict = "critical"
        else:
            verdict = "warning"

        strategy_mode = getattr(bot_config.strategy, "betting_strategy", "edge")
        # 2026-11-18: spread kapaliyken etkin mod METAR-only'dir; dashboard
        # yanlislikla "spread" gostermesin.
        if strategy_mode == "spread" and not getattr(bot_config.strategy, "spread_enabled", True):
            strategy_mode = "metar"
        edge_metrics_available = bool(net_edges)

        return {
            "verdict": verdict,
            "is_running": state.is_running,
            "strategy_mode": strategy_mode,
            "edge_metrics_available": edge_metrics_available,
            "activity_24h": {
                "bets_opened": bets_opened_24h,
                "pass_reasons": pass_reasons,
                "total_analyses": db.query(Analysis).filter(Analysis.analyzed_at >= h48).count(),
            },
            "edge_distribution": {
                "values": edge_values,
                "available": edge_metrics_available,
                "avg_net_edge_pct": round(avg_net_edge, 2),
                "min_net_edge_pct": round(min_net_edge, 2),
                "max_net_edge_pct": round(max_net_edge, 2),
                "count": len(edge_values),
            },
            "activity_events": _recent_activity_events(),
            "peak_watch": _peak_watch_status(),
            "summary_all": {
                "total_settled": total_settled,
                "wins": wins_all,
                "losses": losses_all,
                "win_rate_pct": round(win_rate_all, 1),
                "total_pnl": round(total_pnl_all_health, 2),
                "total_stake": round(total_stake_all_health, 2),
                "roi_pct": round(roi_all, 2),
                "avg_net_edge_pct": round(avg_net_edge, 2),
                "wins_by_exit": wins_by_exit,
                "losses_by_exit": losses_by_exit,
                "settlement": {
                    "count": len(settlement_all),
                    "wins": settlement_wins_all,
                    "losses": settlement_losses_all,
                    "win_rate_pct": round(settlement_win_rate_all, 1),
                    "pnl": round(settlement_pnl_all, 2),
                },
                "rotation": {
                    "count": len(rotation_all),
                    "pnl": round(rotation_pnl_all, 2),
                },
            },
            "recent_48h": {
                "total": recent_total,
                "wins": recent_wins,
                "losses": recent_losses,
                "win_rate_pct": round(recent_win_rate, 1),
                "net_pnl": recent_net_pnl,
                "rotation_count": len(recent_rotation),
                "rotation_pnl": recent_rotation_pnl,
                "settlement_count": len(recent_settlement),
                "settlement_pnl": recent_settlement_pnl,
                "settlement_win_rate_pct": round(recent_settlement_win_rate, 1),
            },
            "red_flags": red_flags,
            "daily_pnl_timeline": daily_pnl,
        }
    except Exception as e:
        logger.error("Health check error: %s", e)
        return JSONResponse(status_code=500, content={"error": str(e), "verdict": "error"})
    finally:
        db.close()


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket, api_key: str = ""):
    if api_key != API_KEY:
        await websocket.close(code=4001, reason="Invalid API key")
        return
    await websocket.accept()
    state.websocket_clients.append(websocket)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        if websocket in state.websocket_clients:
            state.websocket_clients.remove(websocket)


# Re-export loop functions from bot_loop module so existing
# callers (e.g. bot_lifespan in main.py) can import from here.
from bot_loop import price_poller_loop, scan_and_bet_loop, settlement_loop, snapshot_loop  # noqa: E402, F401
