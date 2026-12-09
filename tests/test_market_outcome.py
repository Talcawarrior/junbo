"""Tests for utils/market_outcome.py — Polymarket outcome parse (JSON string bug)."""

from __future__ import annotations

import json

from utils.market_outcome import parse_resolved_outcome, market_is_resolved

# 2026-12-03'ten beri Polymarket'in cozulmus marketlerdeki GERCEK yanit bicimi
# (Gamma /markets/<id>, Tokyo 16C 4 Aralik, takili bet #1844; adres alanlari
# cikarildi): eski ``umaResolutionStatus`` alani YOK, cozum ``resolutionStatus``
# alaninda. Canli marketlerde ayni alan "active" gelir.
_DEC_RESOLVED = {
    "active": True,
    "archived": False,
    "automaticallyResolved": True,
    "closed": True,
    "fallbackResolutionType": "none",
    "outcomePrices": '["1", "0"]',
    "resolutionMechanism": "oracle",
    "resolutionStatus": "resolved",
    "umaResolutionStatuses": "[]",
}


class TestParseResolvedOutcome:
    def test_yes_won_json_string(self):
        """outcomePrices JSON STRING — bug 2026-08-12: list gibi davranilinca
        prices[0]='[' oluyordu. Dogru parse True (YES kazandi) dondurur."""
        raw = '{"closed": true, "umaResolutionStatus": "resolved", "outcomePrices": "[\\"1\\", \\"0\\"]"}'
        assert parse_resolved_outcome(raw) is True

    def test_no_won_json_string(self):
        raw = '{"closed": true, "umaResolutionStatus": "resolved", "outcomePrices": "[\\"0\\", \\"1\\"]"}'
        assert parse_resolved_outcome(raw) is False

    def test_yes_won_list(self):
        """outcomePrices zaten list olarak da gelebilir."""
        raw = {"closed": True, "umaResolutionStatus": "resolved", "outcomePrices": ["1", "0"]}
        assert parse_resolved_outcome(raw) is True

    def test_unresolved_returns_none(self):
        """umaResolutionStatus != resolved -> None (resmi cozum yok)."""
        raw = '{"closed": false, "umaResolutionStatus": null, "outcomePrices": "[\\"1\\", \\"0\\"]"}'
        assert parse_resolved_outcome(raw) is None

    def test_missing_prices_returns_none(self):
        raw = '{"closed": true, "umaResolutionStatus": "resolved"}'
        assert parse_resolved_outcome(raw) is None

    def test_none_input(self):
        assert parse_resolved_outcome(None) is None
        assert parse_resolved_outcome("") is None

    def test_malformed_json(self):
        assert parse_resolved_outcome("{not json") is None

    def test_partial_prices_returns_none(self):
        raw = '{"closed": true, "umaResolutionStatus": "resolved", "outcomePrices": "[\\"1\\"]"}'
        assert parse_resolved_outcome(raw) is None

    def test_non_numeric_price_returns_none(self):
        raw = '{"closed": true, "umaResolutionStatus": "resolved", "outcomePrices": "[\\"x\\", \\"0\\"]"}'
        assert parse_resolved_outcome(raw) is None


class TestMarketIsResolved:
    def test_resolved_closed(self):
        raw = '{"closed": true, "umaResolutionStatus": "resolved"}'
        assert market_is_resolved(raw) is True

    def test_not_closed(self):
        raw = '{"closed": false, "umaResolutionStatus": "resolved"}'
        assert market_is_resolved(raw) is False

    def test_none(self):
        assert market_is_resolved(None) is False

    def test_non_dict_json(self):
        """JSON gecerli ama sozluk degilse (liste) hata firlatmaz, cozulmemis sayilir."""
        assert market_is_resolved("[1, 2]") is False
        assert parse_resolved_outcome("[1, 2]") is None


class TestNewResolutionStatusField:
    """2026-12-09: 1 Aralik'tan beri hicbir bet sonuclanmiyordu. Polymarket 3 Aralik
    marketlerinden beri cozumu ``resolutionStatus`` alaninda veriyor; yalniz eski
    ``umaResolutionStatus`` alanina bakan kod her marketi "cozulmedi" sayiyordu."""

    def test_yes_won(self):
        assert parse_resolved_outcome(json.dumps(_DEC_RESOLVED)) is True

    def test_no_won(self):
        raw = dict(_DEC_RESOLVED, outcomePrices='["0", "1"]')
        assert parse_resolved_outcome(json.dumps(raw)) is False

    def test_dict_input(self):
        assert parse_resolved_outcome(dict(_DEC_RESOLVED)) is True

    def test_market_is_resolved(self):
        assert market_is_resolved(json.dumps(_DEC_RESOLVED)) is True

    def test_resolved_but_not_closed(self):
        """``closed`` sarti korunur."""
        raw = dict(_DEC_RESOLVED, closed=False)
        assert market_is_resolved(json.dumps(raw)) is False

    def test_active_market_not_resolved(self):
        """Canli market: ``resolutionStatus: "active"``, closed=false -> sonuc yok."""
        raw = dict(_DEC_RESOLVED, closed=False, resolutionStatus="active", outcomePrices='["0.0005", "0.9995"]')
        raw.pop("automaticallyResolved")
        assert parse_resolved_outcome(json.dumps(raw)) is None
        assert market_is_resolved(json.dumps(raw)) is False

    def test_other_status_values_not_resolved(self):
        for status in ("active", "proposed", "disputed", "", None):
            raw = dict(_DEC_RESOLVED, resolutionStatus=status)
            assert parse_resolved_outcome(json.dumps(raw)) is None, status
            assert market_is_resolved(json.dumps(raw)) is False, status

    def test_old_field_still_accepted(self):
        """Kasim ve oncesi marketler Gamma'da hala eski alanla geliyor."""
        raw = {
            "closed": True,
            "umaResolutionStatus": "resolved",
            "umaResolutionStatuses": '["proposed", "proposed"]',
            "outcomePrices": '["0", "1"]',
        }
        assert parse_resolved_outcome(json.dumps(raw)) is False
        assert market_is_resolved(json.dumps(raw)) is True
