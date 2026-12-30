"""Pure checks of the guardrail surface: run with `python3 tests/test_rules.py`.

No pytest, no dependency beyond pydantic (config models): the point is to keep
the risk-surface code regression-checked in one command from any environment.
"""

import os
import sys

_ROOT = os.path.dirname(__file__)
sys.path.insert(0, os.path.join(_ROOT, "..", "src"))

from worker.config import SessionConfig  # noqa: E402
from worker import pullback, rules  # noqa: E402

CHECKS = []


def check(name):
    def deco(fn):
        CHECKS.append((name, fn))
        return fn
    return deco


def now_ctx(minute_of_day, weekday=0, iso="2026-11-23T15:00:00+01:00"):
    return {"minute_of_day": minute_of_day, "weekday": weekday, "iso": iso}


@check("entry window: inside/outside (swing 01:00-22:15 Paris)")
def _():
    cfg = SessionConfig()
    assert rules.in_trading_window(now_ctx(8 * 60), cfg)
    assert rules.in_trading_window(now_ctx(22 * 60 + 15), cfg)
    assert not rules.in_trading_window(now_ctx(0 * 60 + 30), cfg)
    assert not rules.in_trading_window(now_ctx(22 * 60 + 16), cfg)
    assert not rules.in_trading_window(now_ctx(8 * 60, weekday=5), cfg), "Saturday"
    assert not rules.in_trading_window(now_ctx(8 * 60, weekday=6), cfg), "Sunday"


@check("force_window overrides the clock")
def _():
    cfg = SessionConfig(force_window=True)
    assert rules.in_trading_window(now_ctx(3 * 60), cfg)
    assert not rules.weekend_flat_due(now_ctx(22 * 60, weekday=4), cfg)


@check("weekend flat: due Friday 21:45+, not before, not other days")
def _():
    cfg = SessionConfig()
    assert rules.weekend_flat_due(now_ctx(21 * 60 + 45, weekday=4), cfg)
    assert rules.weekend_flat_due(now_ctx(23 * 60, weekday=4), cfg)
    assert not rules.weekend_flat_due(now_ctx(21 * 60 + 44, weekday=4), cfg)
    assert not rules.weekend_flat_due(now_ctx(22 * 60, weekday=1), cfg)


@check("daily stop hits at -1.5% of the day's start balance (v2b)")
def _():
    cfg = SessionConfig()
    assert cfg.daily_stop_pct == -0.015
    state = {"balance": 9900.0, "today_net_pnl": -200.0}
    assert rules.day_stop_hit(state, cfg)  # start 10100 -> stop at -151.50
    state2 = {"balance": 9900.0, "today_net_pnl": -120.0}
    assert not rules.day_stop_hit(state2, cfg)  # -120 > -151.50: keep trading
    assert not rules.day_stop_hit({"balance": None, "today_net_pnl": -50.0}, cfg)


@check("cooldown after a losing streak, not after a win")
def _():
    cfg = SessionConfig()  # max_consec_losses=3, pause 240 min
    ctx = now_ctx(15 * 60)
    losing = {"consec_losses": 3, "last_close": "2026-11-23T13:30:00+01:00"}
    assert rules.paused_after_losses(ctx, losing["last_close"], cfg)
    recovered = {"consec_losses": 3, "last_close": "2026-11-23T10:30:00+01:00"}
    assert not rules.paused_after_losses(ctx, recovered["last_close"], cfg)
    assert not rules.paused_after_losses(ctx, None, cfg)


@check("entry_blocked_reason: every blocking guardrail")
def _():
    cfg = SessionConfig()
    ok_state = {"balance": 10000.0, "positions": [], "today_trades": 0,
                "today_net_pnl": 0.0, "consec_losses": 0}
    assert rules.entry_blocked_reason(ok_state, now_ctx(15 * 60), cfg) is None
    assert "unreadable" in rules.entry_blocked_reason(
        {**ok_state, "read_error": "x"}, now_ctx(15 * 60), cfg)
    assert "daily stop" in rules.entry_blocked_reason(
        {**ok_state, "today_net_pnl": -200.0}, now_ctx(15 * 60), cfg)
    assert "max 6 trades/day" in rules.entry_blocked_reason(
        {**ok_state, "today_trades": 6}, now_ctx(15 * 60), cfg)
    assert "open positions" in rules.entry_blocked_reason(
        {**ok_state, "positions": [{"id": 1}, {"id": 2}, {"id": 3}]},
        now_ctx(15 * 60), cfg)
    assert "window" in rules.entry_blocked_reason(ok_state, now_ctx(23 * 60), cfg)
    streak = {**ok_state, "consec_losses": 3,
              "last_close": "2026-11-23T14:30:00+01:00"}
    assert "cooldown" in rules.entry_blocked_reason(streak, now_ctx(15 * 60), cfg)


@check("v2b asian session entry block: 01:00-08:00 Paris, exits unaffected")
def _():
    cfg = SessionConfig()
    ok_state = {"balance": 10000.0, "positions": [], "today_trades": 0,
                "today_net_pnl": 0.0, "consec_losses": 0}
    # Inside the window but inside the Asian block (03:17 Paris)
    assert "asian session entry block" in rules.entry_blocked_reason(
        ok_state, now_ctx(3 * 60 + 17), cfg)
    assert rules.asian_session_block(now_ctx(1 * 60), cfg)       # 01:00 edge in
    assert not rules.asian_session_block(now_ctx(8 * 60), cfg)   # 08:00 edge out
    assert not rules.asian_session_block(now_ctx(15 * 60), cfg)   # Europe ok
    # force_window (test mode) disables the block like every clock rule
    assert not rules.asian_session_block(now_ctx(3 * 60), SessionConfig(force_window=True))


@check("v2b econ blackout: High release on a mapped currency, [-60; +30] min")
def _():
    cfg = SessionConfig()
    fomc = [{"currency": "USD", "title": "Federal Funds Rate",
             "time_utc": "2026-12-09T19:00:00+00:00"}]
    # 30 min BEFORE the release: inside [-60; +30]: blocked
    r = rules.econ_blackout_reason(27, fomc, "2026-12-09T18:30:00Z", cfg)
    assert r and "econ blackout" in r and "Federal Funds Rate" in r
    # 5 min AFTER the release: still blocked (whipsaw window)
    assert rules.econ_blackout_reason(27, fomc, "2026-12-09T19:05:00Z", cfg)
    # 31 min after: free again
    assert not rules.econ_blackout_reason(27, fomc, "2026-12-09T19:31:00Z", cfg)
    # 61 min before: free
    assert not rules.econ_blackout_reason(27, fomc, "2026-12-09T17:59:00Z", cfg)
    # EURUSD also maps USD; a GBP event touches UK100 but not FRA40
    gbp = [{"currency": "GBP", "title": "GDP m/m", "time_utc": "2026-12-11T08:00:00+00:00"}]
    assert rules.econ_blackout_reason(30, gbp, "2026-12-11T07:45:00Z", cfg)
    assert not rules.econ_blackout_reason(31, gbp, "2026-12-11T07:45:00Z", cfg)
    # fail-open: unreadable or empty calendar never blocks
    assert not rules.econ_blackout_reason(27, None, "2026-12-09T19:00:00Z", cfg)
    assert not rules.econ_blackout_reason(27, [], "2026-12-09T19:00:00Z", cfg)


@check("one position per instrument")
def _():
    state = {"positions": [{"id": 1, "instrument_id": 1}, {"id": 2, "instrument_id": 32}]}
    assert rules.instrument_held(state, 1)
    assert rules.instrument_held(state, 32)
    assert not rules.instrument_held(state, 18)


@check("v2a spread filter: spread <= 10% of the stop distance")
def _():
    cfg = SessionConfig()  # max_spread_of_stop 0.10
    # spread 0.0010 vs stop distance 0.0150 -> 6.7 % of R: ok
    assert rules.spread_ok(1.1000, 1.0990, 1.1000, 1.0850, cfg)
    # spread 0.0020 vs 0.0150 -> 13.3 % of R: too expensive
    assert not rules.spread_ok(1.1000, 1.0980, 1.1000, 1.0850, cfg)
    # degenerate stop distance: never trade
    assert not rules.spread_ok(1.1000, 1.0999, 1.1000, 1.1000, cfg)


@check("v2a universe: 17 instruments, config and pullback.UNIVERSE in sync")
def _():
    from worker import pullback
    cfg = SessionConfig()
    assert len(cfg.instruments) == 17
    assert set(cfg.instruments) == set(pullback.UNIVERSE)
    for iid in (3, 17, 27):  # NZDUSD, OIL, SPX500 (v2a additions)
        assert iid in cfg.instruments
    assert 40 not in cfg.instruments  # PLATINUM: excluded by the cost verdict
    assert pullback.UNIVERSE[27] == "SPX500"
    assert pullback.UNIVERSE[17] == "OIL"
    assert pullback.UNIVERSE[3] == "NZDUSD"


@check("time exit: past max_holding_hours, tolerant to bad timestamps")
def _():
    cfg = SessionConfig()  # 96 h
    ctx = now_ctx(15 * 60, iso="2026-11-23T15:00:00+01:00")
    old = {"id": 1, "opened_at": "2026-11-18T15:00:00+01:00"}  # 5 days: > 96 h
    fresh = {"id": 2, "opened_at": "2026-11-23T14:00:00+01:00"}
    bad = {"id": 3, "opened_at": "not-a-date"}
    none_ = {"id": 4, "opened_at": None}
    out = rules.time_exit_positions([old, fresh, bad, none_], ctx, cfg)
    assert [p["id"] for p in out] == [1]


@check("v2b fractional sizing: wide-stop indices no longer round to zero")
def _():
    cfg = SessionConfig()
    # w4 (2026-12-28): risk 0.1% -> 10 USD budget on the 10 000 USD balance.
    # balance 10000, risk 10 USD, stop distance 0.0044 -> 2272.72 fractional units
    sizing, reason = rules.size_trade(10000.0, 1.1050, 1.1006, cfg)
    assert sizing is not None, reason
    assert sizing["units"] == 2272.72
    assert sizing["leverage"] in cfg.allowed_leverages
    assert sizing["amount_usd"] * sizing["leverage"] >= 10000.0 * 0.25  # exposure sane
    # the w2 fixture (dist 0.0150) now sits BELOW the eToro 1000 USD minimum
    # exposure at the w4 budget (units 666.66 -> exposure 737 USD): a wide-stop
    # FX setup is measured and blocked at this risk level, never silently sized.
    sizing_fx, reason_fx = rules.size_trade(10000.0, 1.1050, 1.0900, cfg)
    assert sizing_fx is None, "w4 budget 10 USD cannot reach the 1000 USD FX minimum"
    assert "below the" in reason_fx and "minimum" in reason_fx, reason_fx
    # GER40-class block of w2 (dist 100 > budget 10) still sizes fractionally
    s_ger, r_ger = rules.size_trade(10000.0, 23000.0, 22900.0, cfg)
    assert s_ger is not None, r_ger
    assert s_ger["units"] == 0.1, "budget 10 / dist 100 = 0.1 unit, no more floor-to-zero"
    # NSDQ100-class deep pullback (dist 240): 0.04 unit
    s_nsdq, r_nsdq = rules.size_trade(10000.0, 26000.0, 25760.0, cfg)
    assert s_nsdq is not None, r_nsdq
    assert s_nsdq["units"] == 0.04
    # risk never overshoots: floor, not round-up
    assert s_nsdq["units"] * 240.0 <= 10.0 + 1e-9
    # a stop so wide even 0.01 unit busts the budget: still blocked, measured
    sizing4, reason4 = rules.size_trade(10000.0, 23000.0, 17000.0, cfg)
    assert sizing4 is None, "dist 6000 > budget/0.01: no fractional unit fits"
    assert "balance/risk too low for one unit" in reason4
    assert "one unit risks 6000.00 USD" in reason4
    # zero stop distance
    sizing3, reason3 = rules.size_trade(10000.0, 1.1050, 1.1050, cfg)
    assert sizing3 is None and "stop distance" in reason3
    # stop so close that units explode the margin even at max leverage
    sizing2, reason2 = rules.size_trade(10000.0, 1.1050, 1.1049, cfg)
    assert sizing2 is None and "margin" in reason2


@check("build_order_spec: structural SL, net 2% cap, eToro layout")
def _():
    cfg = SessionConfig()
    sizing = {"leverage": 5, "amount_usd": 2200.0, "units": 3333}
    # buy @1.10, structural stop -1%: closer than the 2% net cap -> structural kept
    spec = rules.build_order_spec(1, "buy", 1.1000, sizing, 1.0890, 1.1220, cfg)
    assert spec == {
        "InstrumentID": 1, "IsBuy": True, "Leverage": 5, "Amount": 2200.0,
        "StopLossRate": 1.089, "TakeProfitRate": 1.122,
    }
    # buy @1.10, structural stop -5%: capped by the 2% net SL
    spec2 = rules.build_order_spec(1, "buy", 1.1000, sizing, 1.0450, 1.2100, cfg)
    assert spec2["StopLossRate"] == 1.078
    # sell @1.10, structural stop above entry: closest of structural / +2%
    spec3 = rules.build_order_spec(32, "sell", 1.1000, sizing, 1.1180, 1.0520, cfg)
    assert spec3["IsBuy"] is False
    assert spec3["StopLossRate"] == 1.118
    assert spec3["TakeProfitRate"] == 1.052


@check("weekly rhythm sanity: window covers all sessions")
def _():
    cfg = SessionConfig()
    assert cfg.window_start_min == 60          # Asia open ~01:00 Paris
    assert cfg.weekdays == (0, 1, 2, 3, 4)
    assert cfg.friday_flat_min < cfg.window_end_min
    assert cfg.max_holding_hours >= 24        # swing: multi-day holds allowed
    # w4 GO reel technique (2026-12-28): dry_run False, risk 0.5% -> 0.1%
    assert cfg.daily_stop_pct < 0 and cfg.risk_per_trade == 0.001
    assert cfg.dry_run is False
    # v2b review-actuated knobs (2026-12-11)
    assert cfg.max_trades_per_day == 6
    assert cfg.tp_r_multiple == 1.5
    assert cfg.partial_exit_r == 1.0 and cfg.partial_exit_fraction == 0.5
    assert cfg.asian_block_end_min <= 8 * 60  # Asia block ends at Europe open


@check("market close classification: TP/SL hits vs manual closes")
def _():
    # short EuroNatGas 2026-12-28 (live): close 64.70 vs SL 64.707 -> SL hit
    assert rules.market_close_reason({
        "close_rate": 64.70, "stop_loss_rate": 64.707, "take_profit_rate": 60.39,
    }) == "sl"
    # long OIL 2026-12-23 (live): close 81.38 vs SL 81.40 -> SL hit (TP 84 far)
    assert rules.market_close_reason({
        "close_rate": 81.38, "stop_loss_rate": 81.40, "take_profit_rate": 84.0,
    }) == "sl"
    # long OIL closing exactly at TP 84 -> TP hit
    assert rules.market_close_reason({
        "close_rate": 84.0, "stop_loss_rate": 81.40, "take_profit_rate": 84.0,
    }) == "tp"
    # guardrail/manual close (LiveCattle): close far from both attached rates -> None
    assert rules.market_close_reason({
        "close_rate": 223.83, "stop_loss_rate": 228.0, "take_profit_rate": 219.5,
    }) is None
    # close NEAR the SL but not a fill (Palladium: 919.5 vs SL 918.5, 0.11%
    # above the 0.1% tolerance) must NOT be classified as an SL hit
    assert rules.market_close_reason({
        "close_rate": 919.5, "stop_loss_rate": 918.5, "take_profit_rate": 1250.0,
    }) is None
    # placeholder TP never classifies; missing close rate never classifies
    assert rules.market_close_reason({
        "close_rate": 918.5, "stop_loss_rate": 918.5, "take_profit_rate": 0.0001,
    }) == "sl"
    assert rules.market_close_reason({"stop_loss_rate": 100.0}) is None
    assert rules.market_close_reason({}) is None


@check("market close notification: French, label, mirror value (v2c.2)")
def _():
    # First live SL (2026-12-30): NSDQ100 buy stopped, net -19.98 USD on
    # the agent -> label NSDQ100 (not 'instrument 28'), mirror headline.
    title, message = rules.market_close_notification({
        "position_id": 3666402381, "instrument_id": 28, "symbol": None,
        "is_buy": True, "units": 0.070071, "net": -19.98,
        "close_rate": 27611.2, "stop_loss_rate": 27610.94,
    }, "sl")
    assert title == "eToro agent : position fermée (stop-loss)", title
    assert "NSDQ100" in message and "instrument 28" not in message
    assert "achat NSDQ100" in message, message
    assert "-1,00 $ en valeur miroir" in message, message
    assert "(-19,98 $ sur le compte agent)" in message, message


@check("market close notification: TP, vente, unknown id, universe coverage")
def _():
    title, message = rules.market_close_notification({
        "position_id": 1, "instrument_id": 18, "symbol": "GOLD",
        "is_buy": False, "units": 0.015997, "net": 0.46,
        "close_rate": 3574.83, "take_profit_rate": 3577.21,
    }, "tp")
    assert title == "eToro agent : position fermée (take-profit)", title
    assert "vente GOLD" in message and "+0,02 $ en valeur miroir" in message
    # unknown instrument id: raw-label fallback, no crash, no side word
    _, msg = rules.market_close_notification({
        "instrument_id": 319, "is_buy": None, "units": 1, "net": -15.86,
        "close_rate": 64.7,
    }, "sl")
    assert "instrument 319" in msg and "achat" not in msg and "vente" not in msg
    # the label map covers exactly the traded universe
    assert set(pullback.UNIVERSE) == set(rules.INSTRUMENT_CURRENCIES)

def main() -> int:
    failed = 0
    for name, fn in CHECKS:
        try:
            fn()
            print(f"ok    - {name}")
        except AssertionError as e:
            failed += 1
            print(f"FAIL  - {name}: {e or 'assertion'}")
        except Exception as e:  # noqa: BLE001
            failed += 1
            print(f"ERROR - {name}: {type(e).__name__}: {e}")
    else:
        print(f"\n{len(CHECKS) - failed}/{len(CHECKS)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

