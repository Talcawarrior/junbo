"""Tests for Polymarket-Gamma-API-based settlement engine.

Replaces the old Open-Meteo weather settlement tests (test_faz6.py).
"""

import importlib
import json
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest

import requests


# The database is redirected to a single temp file by tests/conftest.py
# (session-scoped autouse fixture). However, pytest imports this module
# (and therefore binds get_session) at COLLECTION time, BEFORE conftest
# swaps DB_PATH to the temp file. Every reference to get_session then
# points at the original engine, so settle_all() sees 0 markets.
#
# This autouse fixture reloads database.db + the production modules that
# import get_session so they rebind to conftest's temp DB for each test.
@pytest.fixture(autouse=True)
def _rebind_to_temp_db():
    import database.db as _db_mod

    importlib.reload(_db_mod)
    import executor.settler as _settler_mod

    importlib.reload(_settler_mod)
    import jobs.scheduler as _sched_mod

    importlib.reload(_sched_mod)
    from database.db import init_db

    init_db()
    yield


def get_session():
    """Proxy to database.db.get_session.

    Resolves the *current* engine (conftest-swapped / fixture-reloaded)
    on every call so tests never bind to the engine captured at import
    time. Lets all ``with get_session() as session:`` sites use the temp DB.
    """
    from database.db import get_session as _gs

    return _gs()


from database.models import Bet, Portfolio, WeatherMarket  # noqa: E402


def _clean():
    with get_session() as session:
        session.query(Bet).delete()
        session.query(WeatherMarket).delete()
        session.query(Portfolio).delete()
        session.commit()


def _setup_market_with_bets(
    market_id="test-poly-001",
    side_yes="YES",
    side_no="NO",
    yes_price=0.35,
    no_price=None,
    threshold=30.0,
    stake=10.0,
    days_ago=1,
):
    """Create a past-due market and two opposite-side bets (YES + NO).

    Returns (market, yes_bet, no_bet, portfolio).
    """
    _clean()
    if no_price is None:
        no_price = round(1.0 - yes_price, 2)
    target = datetime.now() - timedelta(days=days_ago)
    entry_yes = yes_price
    entry_no = no_price
    shares_yes = stake / entry_yes if entry_yes > 0 else 0
    shares_no = stake / entry_no if entry_no > 0 else 0

    with get_session() as session:
        pf = Portfolio(
            id=1,
            cash_balance=1000.0,
            total_value=1000.0,
            current_value=980.0,
            total_realized_pnl=0.0,
            total_won=0,
            total_lost=0,
        )
        session.add(pf)

        market = WeatherMarket(
            id=market_id,
            question="Test market",
            city="TestCity",
            city_code="TEST",
            metric="temperature_max",
            threshold=threshold,
            target_date=target,
            yes_price=yes_price,
            no_price=no_price,
            status="bet_placed",
            latitude=40.0,
            longitude=-70.0,
            market_type="HIGH",
        )
        session.add(market)

        bet_yes = Bet(
            market_id=market_id,
            side="YES",
            amount=stake,
            price=entry_yes,
            entry_price=entry_yes,
            shares=shares_yes,
            status="placed",
            unrealized_pnl=0.0,
        )
        session.add(bet_yes)

        bet_no = Bet(
            market_id=market_id,
            side="NO",
            amount=stake,
            price=entry_no,
            entry_price=entry_no,
            shares=shares_no,
            status="placed",
            unrealized_pnl=0.0,
        )
        session.add(bet_no)

        session.commit()

    return market, bet_yes, bet_no, pf


def _gamma_mock(
    closed=True,
    status="resolved",
    outcome_prices=None,
    end_date="2026-01-01T00:00:00Z",
    status_field="umaResolutionStatus",
):
    """Build a MagicMock that mimics the Gamma API response for a resolved market.

    ``outcome_prices=None`` means the market has NO outcomePrices yet
    (not-yet-resolved) — it is NOT silently replaced with a winner.
    ``status_field``: 2026-12-03'ten beri Polymarket cozumu ``resolutionStatus``
    alaninda verir (``umaResolutionStatus`` hic gelmez); eski marketler eski alanla.
    """
    mock = MagicMock()
    mock.json.return_value = {
        "closed": closed,
        status_field: status,
        "outcomePrices": outcome_prices,
        "endDate": end_date,
    }
    mock.raise_for_status = MagicMock()
    return mock


# ── Tests ──────────────────────────────────────────────────────────────────


class TestSettlementPolymarket:
    """SettlementEngine tests using Gamma API resolution."""

    def test_resolved_yes(self):
        """Gamma returns YES -> YES bet wins, NO bet loses."""
        market, bet_yes, bet_no, pf = _setup_market_with_bets(yes_price=0.35, stake=10.0)
        try:
            with patch("executor.settler.requests.get") as mock_get:
                mock_get.return_value = _gamma_mock(
                    outcome_prices=["1", "0"],
                )
                from executor.settler import SettlementEngine

                engine = SettlementEngine()
                results = engine.settle_all()
                assert results["win"] == 1
                assert results["loss"] == 1
                assert results["pending"] == 0

            with get_session() as session:
                b_yes = session.query(Bet).filter(Bet.market_id == "test-poly-001", Bet.side == "YES").first()
                b_no = session.query(Bet).filter(Bet.market_id == "test-poly-001", Bet.side == "NO").first()

                # YES bet won
                assert b_yes.status == "won"
                entry = 0.35
                expected_payout = 10.0 / entry  # 28.5714...
                # Settlement fee = 0 (mathematically zero at p→1).
                # Entry fee for test bets is 0.0 (no entry_fee set).
                expected_pnl = round(expected_payout - 10.0, 2)  # no fee at settlement
                assert b_yes.realized_pnl == expected_pnl

                # NO bet lost
                assert b_no.status == "lost"
                # Lost bet: PnL = -(stake + entry_fee). entry_fee=0 for test bets.
                assert b_no.realized_pnl == -10.0

                mkt = session.query(WeatherMarket).filter(WeatherMarket.id == "test-poly-001").first()
                assert mkt.status == "settled_win"
                rd = json.loads(mkt.raw_data)
                assert rd["source"] == "polymarket"
                assert rd["outcome"] == "YES"

                pf_db = session.query(Portfolio).filter(Portfolio.id == 1).first()
                # YES bet: cash += FULL payout (fee = 0 at settlement, entry fee
                # was separately debited at bet placement time or is 0 for test bets).
                # NO bet: only total_lost incremented, cash unchanged.
                assert pf_db.cash_balance == round(1000.0 + expected_payout, 2)
                assert pf_db.total_won == 1
                assert pf_db.total_lost == 1
        finally:
            _clean()

    def test_resolved_no(self):
        """Gamma returns NO -> NO bet wins, YES bet loses."""
        market, bet_yes, bet_no, pf = _setup_market_with_bets(yes_price=0.35, stake=10.0)
        try:
            with patch("executor.settler.requests.get") as mock_get:
                mock_get.return_value = _gamma_mock(
                    outcome_prices=["0", "1"],
                )
                from executor.settler import SettlementEngine

                engine = SettlementEngine()
                results = engine.settle_all()
                assert results["win"] == 1
                assert results["loss"] == 1
                assert results["pending"] == 0

            with get_session() as session:
                b_yes = session.query(Bet).filter(Bet.market_id == "test-poly-001", Bet.side == "YES").first()
                b_no = session.query(Bet).filter(Bet.market_id == "test-poly-001", Bet.side == "NO").first()

                assert b_yes.status == "lost"
                assert b_yes.realized_pnl == -10.0  # -stake, entry_fee=0 for test bet

                assert b_no.status == "won"
                entry_no = 0.65
                expected_payout = 10.0 / entry_no  # 15.3846...
                # Settlement fee = 0 (p→1). entry_fee for test bets = 0.
                expected_pnl = round(expected_payout - 10.0, 2)
                assert b_no.realized_pnl == expected_pnl

                mkt = session.query(WeatherMarket).filter(WeatherMarket.id == "test-poly-001").first()
                assert mkt.status == "settled_loss"

                pf_db = session.query(Portfolio).filter(Portfolio.id == 1).first()
                assert pf_db.total_won == 1
                assert pf_db.total_lost == 1
        finally:
            _clean()

    def test_not_yet_resolved(self):
        """Gamma says closed=false -> None, no state changes."""
        market, bet_yes, bet_no, pf = _setup_market_with_bets()
        try:
            # Capture pre-settlement state
            with get_session() as session:
                mkt_before = session.query(WeatherMarket).filter(WeatherMarket.id == "test-poly-001").first()
                assert mkt_before.status == "bet_placed"

            with patch("executor.settler.requests.get") as mock_get:
                mock_get.return_value = _gamma_mock(
                    closed=False,
                    status="open",
                    outcome_prices=None,
                )
                from executor.settler import SettlementEngine

                engine = SettlementEngine()
                results = engine.settle_all()
                assert results["pending"] == 1
                assert results["win"] == 0
                assert results["loss"] == 0

            with get_session() as session:
                # Bet statuses unchanged
                bets = session.query(Bet).filter(Bet.market_id == "test-poly-001").all()
                for b in bets:
                    assert b.status in ("placed",), f"Bet {b.id} status changed: {b.status}"

                # Market status unchanged
                mkt = session.query(WeatherMarket).filter(WeatherMarket.id == "test-poly-001").first()
                assert mkt.status == "bet_placed"
                assert mkt.raw_data is None

                # Portfolio unchanged
                pf_db = session.query(Portfolio).filter(Portfolio.id == 1).first()
                assert pf_db.cash_balance == 1000.0
                assert pf_db.total_realized_pnl == 0.0
        finally:
            _clean()

    def test_split_resolution(self):
        """Market not yet officially resolved (closed=False) -> pending, no bets settled."""
        _setup_market_with_bets()
        try:
            with patch("executor.settler.requests.get") as mock_get:
                mock_get.return_value = _gamma_mock(
                    closed=False,
                    status="open",
                    outcome_prices=["0.5", "0.5"],
                )
                from executor.settler import SettlementEngine

                engine = SettlementEngine()
                results = engine.settle_all()
                assert results["pending"] == 1
                assert results["win"] == 0
                assert results["loss"] == 0

            with get_session() as session:
                bets = session.query(Bet).filter(Bet.market_id == "test-poly-001").all()
                for b in bets:
                    assert b.status == "placed"
        finally:
            _clean()

    def test_price_based_settlement_without_resolution(self):
        """Gamma NOT officially closed (closed=false) even though outcomePrices
        show a clear winner (["0.0005","0.9995"]).

        Price-based settlement is DISABLED — the bot waits for UMA's official
        resolution (closed=true + umaResolutionStatus="resolved"). Until then
        the market is pending and no bets are settled.
        """
        market, bet_yes, bet_no, pf = _setup_market_with_bets(yes_price=0.35, stake=10.0)
        try:
            with patch("executor.settler.requests.get") as mock_get:
                mock_get.return_value = _gamma_mock(
                    closed=False,
                    status="open",
                    outcome_prices=["0.0005", "0.9995"],
                    end_date="2026-07-19T12:00:00Z",
                )
                from executor.settler import SettlementEngine

                engine = SettlementEngine()
                results = engine.settle_all()
                assert results["pending"] == 1
                assert results["win"] == 0
                assert results["loss"] == 0

            with get_session() as session:
                # No bets settled — both remain "placed"
                b_no = session.query(Bet).filter(Bet.market_id == "test-poly-001", Bet.side == "NO").first()
                assert b_no.status == "placed"
                b_yes = session.query(Bet).filter(Bet.market_id == "test-poly-001", Bet.side == "YES").first()
                assert b_yes.status == "placed"
                mkt = session.query(WeatherMarket).filter(WeatherMarket.id == "test-poly-001").first()
                assert mkt.status == "bet_placed"
                assert mkt.raw_data is None
        finally:
            _clean()

    def test_price_based_blocked_before_enddate(self):
        """Price >=0.98 is ignored while the market is still live (endDate future)."""
        market, bet_yes, bet_no, pf = _setup_market_with_bets(yes_price=0.35, stake=10.0)
        try:
            with patch("executor.settler.requests.get") as mock_get:
                mock_get.return_value = _gamma_mock(
                    closed=False,
                    status="open",
                    outcome_prices=["0.0005", "0.9995"],
                    # Market has not ended yet — should NOT settle on price alone.
                    end_date="2099-12-31T23:59:59Z",
                )
                from executor.settler import SettlementEngine

                engine = SettlementEngine()
                results = engine.settle_all()
                assert results["pending"] == 1
                assert results["win"] == 0
                assert results["loss"] == 0

            with get_session() as session:
                bets = session.query(Bet).filter(Bet.market_id == "test-poly-001").all()
                for b in bets:
                    assert b.status == "placed"
        finally:
            _clean()

    def test_gamma_http_error(self):
        """requests.get raises -> None, no crash, no state change."""
        _setup_market_with_bets()
        try:
            with patch("executor.settler.requests.get") as mock_get:
                mock_get.side_effect = requests.ConnectionError("timeout")
                from executor.settler import SettlementEngine

                engine = SettlementEngine()
                results = engine.settle_all()
                assert results["pending"] == 1
                assert results["win"] == 0
                assert results["loss"] == 0

            with get_session() as session:
                bets = session.query(Bet).filter(Bet.market_id == "test-poly-001").all()
                for b in bets:
                    assert b.status == "placed"
                mkt = session.query(WeatherMarket).filter(WeatherMarket.id == "test-poly-001").first()
                assert mkt.status == "bet_placed"
        finally:
            _clean()

    def test_pnl_cash_reconciliation(self):
        """1 win + 1 loss: cash reflects win payout-fee only; total_realized_pnl sums both."""
        market, bet_yes, bet_no, pf = _setup_market_with_bets(yes_price=0.35, stake=10.0)
        try:
            with patch("executor.settler.requests.get") as mock_get:
                mock_get.return_value = _gamma_mock(
                    outcome_prices=["1", "0"],
                )
                from executor.settler import SettlementEngine

                engine = SettlementEngine()
                engine.settle_all()

            with get_session() as session:
                b_yes = session.query(Bet).filter(Bet.market_id == "test-poly-001", Bet.side == "YES").first()
                b_no = session.query(Bet).filter(Bet.market_id == "test-poly-001", Bet.side == "NO").first()
                pf_db = session.query(Portfolio).filter(Portfolio.id == 1).first()

                # Win PnL (entry_fee=0 for test bets, settlement fee=0 mathematically)
                entry = 0.35
                payout = 10.0 / entry
                win_pnl = round(payout - 10.0, 2)

                loss_pnl = -10.0

                # Cash should equal initial + FULL payout — fee at settlement is 0
                # (mathematical zero at p→1). Entry fee was not set for test bets.
                assert pf_db.cash_balance == round(1000.0 + payout, 2), (
                    f"cash={pf_db.cash_balance} != {round(1000.0 + payout, 2)}"
                )

                expected_total = win_pnl + loss_pnl
                assert pf_db.total_realized_pnl == pytest.approx(expected_total, rel=1e-3), (
                    f"total_realized_pnl={pf_db.total_realized_pnl} != {expected_total}"
                )

                assert b_yes.realized_pnl == win_pnl
                assert b_no.realized_pnl == loss_pnl
        finally:
            _clean()

    # ── 2026-12-09: yeni cozum alani (resolutionStatus) ─────────────────────

    def test_resolved_new_status_field(self):
        """2026-12-09 regresyonu: 3 Aralik marketlerinden beri Gamma cozumu
        ``resolutionStatus: "resolved"`` ile verir, ``umaResolutionStatus`` hic
        gelmez. Yalniz eski alana bakan settler 1 Aralik'tan beri hicbir beti
        sonuclandirmiyordu (11 bet ``placed`` kaldi)."""
        _setup_market_with_bets(yes_price=0.35, stake=10.0)
        try:
            with patch("executor.settler.requests.get") as mock_get:
                # Gamma outcomePrices'i JSON string olarak gonderir.
                mock_get.return_value = _gamma_mock(outcome_prices='["1", "0"]', status_field="resolutionStatus")
                from executor.settler import SettlementEngine

                results = SettlementEngine().settle_all()
                assert results["win"] == 1
                assert results["loss"] == 1
                assert results["pending"] == 0

            with get_session() as session:
                b_yes = session.query(Bet).filter(Bet.market_id == "test-poly-001", Bet.side == "YES").first()
                b_no = session.query(Bet).filter(Bet.market_id == "test-poly-001", Bet.side == "NO").first()
                assert b_yes.status == "won"
                assert b_no.status == "lost"
                assert b_yes.realized_pnl == round(10.0 / 0.35 - 10.0, 2)
                assert b_no.realized_pnl == -10.0

                mkt = session.query(WeatherMarket).filter(WeatherMarket.id == "test-poly-001").first()
                assert mkt.status == "settled_win"
                rd = json.loads(mkt.raw_data)
                assert rd["outcome"] == "YES"
                assert rd["resolutionStatus"] == "resolved"
                # Replay/analizler sonucu bu raw_data'dan okur: yeni alanla da okunmali.
                from utils.market_outcome import market_is_resolved, parse_resolved_outcome

                assert parse_resolved_outcome(mkt.raw_data) is True
                assert market_is_resolved(mkt.raw_data) is True
        finally:
            _clean()

    def test_new_status_field_active_is_pending(self):
        """Canli market: ``resolutionStatus: "active"``, closed=false -> bekler."""
        _setup_market_with_bets()
        try:
            with patch("executor.settler.requests.get") as mock_get:
                mock_get.return_value = _gamma_mock(
                    closed=False,
                    status="active",
                    outcome_prices='["0.0005", "0.9995"]',
                    status_field="resolutionStatus",
                )
                from executor.settler import SettlementEngine

                results = SettlementEngine().settle_all()
                assert results["pending"] == 1
                assert results["win"] == 0
                assert results["loss"] == 0

            with get_session() as session:
                for b in session.query(Bet).filter(Bet.market_id == "test-poly-001").all():
                    assert b.status == "placed"
                mkt = session.query(WeatherMarket).filter(WeatherMarket.id == "test-poly-001").first()
                assert mkt.status == "bet_placed"
                assert mkt.raw_data is None
        finally:
            _clean()

    def test_new_status_field_requires_closed(self):
        """``closed`` sarti korunur: alan "resolved" olsa da closed=false ise bekler."""
        _setup_market_with_bets()
        try:
            with patch("executor.settler.requests.get") as mock_get:
                mock_get.return_value = _gamma_mock(
                    closed=False,
                    status="resolved",
                    outcome_prices='["1", "0"]',
                    status_field="resolutionStatus",
                )
                from executor.settler import SettlementEngine

                results = SettlementEngine().settle_all()
                assert results["pending"] == 1
                assert results["win"] == 0
                assert results["loss"] == 0

            with get_session() as session:
                for b in session.query(Bet).filter(Bet.market_id == "test-poly-001").all():
                    assert b.status == "placed"
        finally:
            _clean()


def test_refresh_open_prices_updates_stale_price():
    """run_refresh_open_prices fixes the stale yes_price for held markets.

    Reproduces the Denver bug: the bot holds a bet but the stored
    yes_price is frozen at a mid-range value while Gamma's outcomePrices
    have already moved to the resolved value. The refresh must pull the
    live price from the direct Gamma endpoint and write it back, WITHOUT
    touching market.status.
    """
    _setup_market_with_bets(
        market_id="refresh-001",
        yes_price=0.39,  # stale, frozen value
        days_ago=1,
    )
    try:
        from jobs.scheduler import run_refresh_open_prices

        with patch("executor.settler.requests.get") as mock_get:
            mock = MagicMock()
            mock.json.return_value = {
                "id": "refresh-001",
                "outcomePrices": ["0.0005", "0.9995"],
                "closed": False,
            }
            mock.raise_for_status = MagicMock()
            mock_get.return_value = mock

            result = run_refresh_open_prices()
            assert "1 market" in result

        with get_session() as session:
            mkt = session.query(WeatherMarket).filter(WeatherMarket.id == "refresh-001").first()
            # Stale price replaced by live Gamma outcomePrices.
            assert mkt.yes_price == pytest.approx(0.0005, abs=1e-6)
            assert mkt.no_price == pytest.approx(0.9995, abs=1e-6)
            # Status must NOT be resurrected / changed.
            assert mkt.status == "bet_placed"
    finally:
        _clean()
