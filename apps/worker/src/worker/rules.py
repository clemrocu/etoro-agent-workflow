"""Pure guardrails: windows, day stop, pauses, limits, swing exits and sizing.

Every function here is deterministic and side-effect free: it computes what
the session may or must do from the account state and the clock context.
This module is the project's core risk surface: change it with care.
"""

import math
from datetime import datetime, timedelta

from worker import pullback
from worker.config import SessionConfig


def in_trading_window(now_ctx: dict, config: SessionConfig) -> bool:
    """True when an entry is possible (inside the window, on a weekday)."""
    if config.force_window:
        return True
    if now_ctx["weekday"] not in config.weekdays:
        return False
    return config.window_start_min <= now_ctx["minute_of_day"] <= config.last_entry_min


def weekend_flat_due(now_ctx: dict, config: SessionConfig) -> bool:
    """True when everything must be closed before the weekend (Friday evening)."""
    if config.force_window or not config.weekend_flat:
        return False
    return now_ctx["weekday"] == 4 and now_ctx["minute_of_day"] >= config.friday_flat_min


def day_stop_hit(state: dict, config: SessionConfig) -> bool:
    """True when the day's realised P/L reached the daily stop."""
    balance = state.get("balance")
    pnl = state.get("today_net_pnl")
    if balance is None or pnl is None:
        return False
    start_balance = balance - pnl
    if start_balance <= 0:
        return False
    return pnl <= config.daily_stop_pct * start_balance


def paused_after_losses(now_ctx: dict, last_close: str | None, config: SessionConfig) -> bool:
    """True during the cooldown that follows the last loss after a losing streak."""
    if not last_close:
        return False
    last = datetime.fromisoformat(last_close)
    now = datetime.fromisoformat(now_ctx["iso"])
    return now < last + timedelta(minutes=config.pause_after_losses_min)


def asian_session_block(now_ctx: dict, config: SessionConfig) -> bool:
    """v2b: True inside the Asian-session entry block (Paris clock).

    w2 review (2026-12-11): 0/6 setups won in Asia with extreme MAE, so no NEW
    entry is taken there. Existing positions keep being managed (exits run).
    """
    if config.force_window:
        return False
    return config.asian_block_start_min <= now_ctx["minute_of_day"] < config.asian_block_end_min


# v2b: currencies whose High-impact releases black out an instrument.
# FX pairs map to both legs; USD maps to metals, energy and every index
# (risk-global transmission, knowledge calendrier-eco); European/Asian
# indices also map their home currency.
INSTRUMENT_CURRENCIES: dict[int, tuple[str, ...]] = {
    1: ("EUR", "USD"), 2: ("GBP", "USD"), 3: ("NZD", "USD"),
    4: ("USD", "CAD"), 5: ("USD", "JPY"), 7: ("AUD", "USD"),
    17: ("USD",), 18: ("USD",), 19: ("USD",),
    27: ("USD",), 28: ("USD",), 29: ("USD",),
    30: ("GBP", "USD"), 31: ("EUR", "USD"), 32: ("EUR", "USD"),
    33: ("AUD", "USD"), 36: ("JPY", "USD"),
}


def econ_blackout_reason(
    instrument_id: int, events: list[dict] | None, now_utc_iso: str, config: SessionConfig,
) -> str | None:
    """Why a High-impact release blocks this instrument right now, or None.

    v2b rule: no entry when now sits in [event - before; event + after] of a
    High event on one of the instrument's mapped currencies, i.e. when the
    event time falls in [now - after; now + before].
    `events`: [{"currency", "title", "time_utc"}] (UTC ISO).
    An empty/None calendar never blocks (fail-open, logged upstream).
    """
    currencies = INSTRUMENT_CURRENCIES.get(instrument_id)
    if not currencies or not events:
        return None
    from datetime import datetime, timedelta

    now = datetime.fromisoformat(now_utc_iso.replace("Z", "+00:00"))
    before = timedelta(minutes=config.econ_blackout_before_min)
    after = timedelta(minutes=config.econ_blackout_after_min)
    for ev in events:
        if ev.get("currency") not in currencies:
            continue
        try:
            t = datetime.fromisoformat(str(ev.get("time_utc")).replace("Z", "+00:00"))
        except ValueError:
            continue
        if (now - after) <= t <= (now + before):
            return (f"econ blackout: {ev.get('title')} ({ev.get('currency')}) "
                    f"at {t.strftime('%H:%M')} UTC inside "
                    f"[-{config.econ_blackout_before_min}; +{config.econ_blackout_after_min}] min")
    return None


def entry_blocked_reason(state: dict, now_ctx: dict, config: SessionConfig) -> str | None:
    """Why no new entry is allowed right now, or None when it is."""
    if state.get("read_error"):
        return "account state unreadable"
    if day_stop_hit(state, config):
        return "daily stop reached"
    trades_today = state.get("today_trades", 0) + len(state.get("positions") or [])
    if trades_today >= config.max_trades_per_day:
        return f"max {config.max_trades_per_day} trades/day reached"
    if len(state.get("positions") or []) >= config.max_open_positions:
        return f"max {config.max_open_positions} open positions reached"
    if not in_trading_window(now_ctx, config):
        return "outside the session window"
    if asian_session_block(now_ctx, config):
        return "asian session entry block"
    streak = state.get("consec_losses", 0)
    if streak >= config.max_consec_losses and paused_after_losses(
        now_ctx, state.get("last_close"), config
    ):
        return f"{streak} consecutive losses: cooldown {config.pause_after_losses_min} min"
    return None


def instrument_held(state: dict, instrument_id: int) -> bool:
    """One position per instrument (config.max_positions_per_instrument == 1)."""
    return any(p.get("instrument_id") == instrument_id for p in state.get("positions") or [])


def spread_ok(ask: float, bid: float, entry_rate: float, stop_rate: float, config: SessionConfig) -> bool:
    """v2a per-trade cost filter: the spread must stay under a fraction of the
    structural stop distance (the cost is capped relative to the risk R)."""
    dist = abs(entry_rate - stop_rate)
    if dist <= 0:
        return False
    return (ask - bid) <= config.max_spread_of_stop * dist


def time_exit_positions(positions: list[dict], now_ctx: dict, config: SessionConfig) -> list[dict]:
    """Positions held too long (opened_at parsing failure keeps the position)."""
    out = []
    now = datetime.fromisoformat(now_ctx["iso"])
    for p in positions or []:
        opened = p.get("opened_at")
        if not opened:
            continue
        try:
            start = datetime.fromisoformat(str(opened).replace("Z", "+00:00"))
        except ValueError:
            continue
        if now - start > timedelta(hours=config.max_holding_hours):
            out.append(p)
    return out


def size_trade(
    balance: float, entry_rate: float, stop_rate: float, config: SessionConfig
) -> tuple[dict | None, str | None]:
    """(order sizing | None, reason | None): risk-based units under the exposure rule.

    v2b fractional sizing: units = floor(budget / stop distance, 2 decimals),
    so a wide-stop index candidate no longer rounds to zero (the w2 review
    measured 20/20 NSDQ100 and 17 GER40 candidates lost to that floor).
    The rounded units never exceed the risk budget (floor, never round up).
    """
    dist = abs(entry_rate - stop_rate)
    if dist <= 0:
        return None, "non-positive stop distance"
    risk_usd = balance * config.risk_per_trade
    units = math.floor(risk_usd / dist * 100) / 100
    if units < 0.01:
        # v2a.1 observability: carry the measurement so a blocked candidate
        # (a stop so wide even 0.01 unit busts the budget) is priced in the
        # weekly review.
        return None, (f"balance/risk too low for one unit: one unit risks "
                      f"{dist:.2f} USD vs the {risk_usd:.2f} USD budget")
    exposure = units * entry_rate
    if exposure < config.min_exposure_usd:
        return None, f"exposure {exposure:.0f} USD below the {config.min_exposure_usd:.0f} USD minimum"
    for lev in config.allowed_leverages:
        margin = exposure / lev
        if margin <= balance * config.margin_cap_ratio:
            return {"leverage": lev, "amount_usd": round(margin, 2), "units": units}, None
    return None, f"margin above {config.margin_cap_ratio:.0%} of the balance even at max leverage"


def build_order_spec(
    instrument_id: int, direction: str, entry_rate: float, sizing: dict,
    stop_rate: float, tp_rate: float, config: SessionConfig,
) -> dict:
    """The body of a market-open order, eToro public API layout."""
    is_buy = direction == "buy"
    # Net broker SL: the tighter of the structural stop and the 2 % net.
    # (If the structural stop sits beyond 2 %, the net caps it. If eToro's own
    # minimum SL distance is wider than what we ask, eToro widens it itself.)
    max_sl = entry_rate * (1 - config.broker_sl_pct if is_buy else 1 + config.broker_sl_pct)
    if is_buy:
        sl = max(stop_rate, max_sl)      # both sit below entry: keep the closest
    else:
        sl = min(stop_rate, max_sl)      # both sit above entry: keep the closest
    return {
        "InstrumentID": instrument_id,
        "IsBuy": is_buy,
        "Leverage": sizing["leverage"],
        "Amount": sizing["amount_usd"],
        "StopLossRate": round(sl, 6),
        "TakeProfitRate": round(tp_rate, 6),
    }


# ------------------------------------------------------------------
# v2c partial exit (real execution, 2026-12-28)
# ------------------------------------------------------------------
def partial_exit_done(position: dict) -> bool:
    """True when the residual stop already sits at/beyond breakeven.

    The structural stop always opens on the losing side of the entry, so a
    stop at or beyond the open rate is the stateless marker of a partial exit
    already executed: no run-to-run state exists to remember it, and the SL
    move happens BEFORE the partial close so a failed close never retries
    (a retry could double-close; the reverse order could).
    """
    sl = position.get("stop_loss_rate")
    open_rate = position.get("open_rate")
    if not sl or open_rate is None:
        return False
    try:
        sl = float(sl)
    except (TypeError, ValueError):
        return False
    if sl <= 0 or open_rate <= 0:
        return False
    return sl >= open_rate if position.get("is_buy") else sl <= open_rate


def partial_exit_due(position: dict, exit_rate: float, config: SessionConfig) -> bool:
    """v2c: True when the favorable move reached partial_exit_r * R.

    R is the structural distance |entry - current stop| read from the live
    position; `exit_rate` is the tradable side (bid for longs, ask for
    shorts). A stop placeholder (near-zero) makes R huge and never triggers.
    """
    if partial_exit_done(position):
        return False
    sl = position.get("stop_loss_rate")
    open_rate = position.get("open_rate")
    if not sl or open_rate is None or exit_rate is None:
        return False
    try:
        r = abs(float(open_rate) - float(sl))
    except (TypeError, ValueError):
        return False
    if r <= 0:
        return False
    move = (exit_rate - open_rate) if position.get("is_buy") else (open_rate - exit_rate)
    return move >= config.partial_exit_r * r


def partial_exit_units(position: dict, config: SessionConfig) -> float:
    """Units to deduct in the partial close (0 when too small to split)."""
    try:
        units = float(position.get("units") or 0.0)
    except (TypeError, ValueError):
        return 0.0
    if units <= 0:
        return 0.0
    ded = round(units * config.partial_exit_fraction, 6)
    if ded <= 0 or ded >= units:
        return 0.0
    return ded


# ------------------------------------------------------------------
# v2c.1 broker TP/SL closure detection (2026-12-29)
# ------------------------------------------------------------------
CLOSE_MATCH_TOL = 0.001    # broker SL/TP fills land within a tick of the rate

def market_close_reason(trade: dict) -> str | None:
    """"tp" | "sl" | None: whether the broker closed the trade at its attached TP/SL.

    The trade-history route carries no close-reason field, so the classification
    is the proximity of the close rate to the attached structural rate (0.1%
    relative, verified on live fills: 64.70 vs SL 64.707 and 81.38 vs SL 81.40).
    Placeholder rates (near-zero TP/SL) never sit within 0.1% of a real close,
    and bot-side closes (day stop, time exit, partial exit) fill at the live
    market price, one R away from the stop by construction. A gapped-through
    stop filled far below the rate is deliberately NOT classified (misses are
    safer than false "SL hit" claims).
    """
    close_rate = trade.get("close_rate")
    if not close_rate:
        return None
    for kind, key in (("tp", "take_profit_rate"), ("sl", "stop_loss_rate")):
        ref = trade.get(key)
        if not ref or ref <= 0:
            continue
        if abs(close_rate - ref) / ref <= CLOSE_MATCH_TOL:
            return kind
    return None

# ------------------------------------------------------------------
# v2c.2 market-close notification text (2026-12-30)
# ------------------------------------------------------------------
# User-facing notifications are French, show the instrument LABEL and
# express results in MIRROR value: the agent portfolio's 10 000 USD
# virtual credit is mirrored at 5 % into the caller's account
# (mirrorId 11759623, config docstring) - the project's reporting
# convention (knowledge bot-ia-etoro: "toujours parler en valeur du
# miroir").
MIRROR_FRACTION = 0.05


def instrument_label(instrument_id) -> str:
    """User-facing label of an instrument id: eToro symbol, else the raw id.

    The trade-history rows carry NO symbol (verified live 2026-12-30:
    only instrumentId/isBuy/openRate/...), so labels resolve from the
    strategy universe (pullback.UNIVERSE).
    """
    try:
        iid = int(instrument_id)
    except (TypeError, ValueError):
        return "instrument inconnu"
    return pullback.UNIVERSE.get(iid) or f"instrument {iid}"


def _fr_amount(value: float) -> str:
    """French money format: signed, comma decimal ('-19,98' / '+1,00')."""
    return f"{float(value):+.2f}".replace(".", ",")


def market_close_notification(trade: dict, reason: str) -> tuple[str, str]:
    """(title, message) of the ntfy notification for a broker TP/SL close.

    v2c.2 (2026-12-30): French text, instrument label instead of the raw
    id, net converted to mirror value. The first live notification read
    'instrument 28' with an agent-only USD amount: the history rows
    carry no symbol and no direction. Pure: the caller owns
    priority/tags/dedup, and the PollResult event keeps its historical
    English format (the weekly review parses it).
    """
    label = "take-profit" if reason == "tp" else "stop-loss"
    sym = trade.get("symbol") or instrument_label(trade.get("instrument_id"))
    side = {True: "achat", False: "vente"}.get(trade.get("is_buy"))
    head = f"Position {trade.get('position_id')} ({sym}, {trade.get('units')} unités)"
    if side:
        head = (f"Position {trade.get('position_id')} ({side} {sym}, "
                f"{trade.get('units')} unités)")
    net = float(trade.get("net") or 0.0)
    rate = trade.get("close_rate") or 0.0
    message = (
        f"{head} fermée par son {label} à {rate:.5f}.\n"
        f"Résultat net ≈ {_fr_amount(net * MIRROR_FRACTION)} $ en valeur miroir "
        f"({_fr_amount(net)} $ sur le compte agent)."
    )
    return f"eToro agent : position fermée ({label})", message
