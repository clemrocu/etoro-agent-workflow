"""Swing session configuration: every parameter is explicit and overridable.

v2 defaults implement the swing pullback strategy guardrails (verified universe,
all sessions Europe/US/Asia). Project guardrails stay in force, and the v2b
set (2026-12-11, after the w2 dry-run review) relaxes the day caps that
censored winning setups, blocks new Asia-session entries, adds a High-impact
economic blackout, sizes fractionally (indices unlockable) and plans a partial
exit at +1 R. dry_run was ON for the whole dry-run validation (w1-w3);
w4 (2026-12-28) flips it OFF by Clement's explicit GO reel technique decision. Defaults per validated UI choices of 2026-11-23: real agent
portfolio VibeBot1 (virtual balance 10 000 USD, mirrored at 5 % into the
caller's account / mirrorId 11759623), token in ETORO_TOKEN.
"""

from pydantic import BaseModel, Field

# Validated eToro instrument ids (eToro Public API, 2026-11-23 live checks,
# all allowOpen, fractional units, min position exposure 1000 USD):
# FX majors + metals + energy + indices covering the Asia/Europe/US sessions.
# v2a (2026-11-27): NZDUSD, OIL and SPX500 added (validated 2026-11-23,
# see knowledge bot-ia-etoro/univers-et-couts.md); PLATINUM stays excluded
# by the cost verdict.
DEFAULT_INSTRUMENTS: tuple[int, ...] = (
    1,    # EURUSD
    2,    # GBPUSD
    3,    # NZDUSD
    4,    # USDCAD
    5,    # USDJPY
    7,    # AUDUSD
    17,   # OIL (WTI crude)
    18,   # GOLD
    19,   # SILVER
    27,   # SPX500
    28,   # NSDQ100
    29,   # DJ30
    30,   # UK100
    31,   # FRA40
    32,   # GER40
    33,   # AUS200
    36,   # JPN225
)


class SessionConfig(BaseModel):
    # identity
    session_name: str = "etoro-agent-swing"
    dry_run: bool = False           # w4 (2026-12-28): GO reel technique (Clement) - live orders, tiny risk
    force_window: bool = False       # test mode: ignore the clock window

    # market universe (all sessions: Asia opens ~01:00 Paris, US closes ~22:30)
    instruments: tuple[int, ...] = DEFAULT_INSTRUMENTS

    # session window (minute of day, Paris time), Monday..Friday
    window_start_min: int = 1 * 60          # 01:00 (Tokyo open)
    last_entry_min: int = 22 * 60 + 15      # 22:15 (last US entries)
    window_end_min: int = 22 * 60 + 30      # 22:30 (US close, poll ends)
    weekdays: tuple[int, ...] = (0, 1, 2, 3, 4)
    # weekend flat: no position is held through the weekend
    weekend_flat: bool = True
    friday_flat_min: int = 21 * 60 + 45     # 21:45 Paris Friday: close everything

    # v2b (2026-12-11, w2 review): no NEW entries in the Asian session
    # (0/6 setups won in w2, extreme MAE; existing positions stay managed).
    asian_block_start_min: int = 1 * 60     # 01:00 Paris
    asian_block_end_min: int = 8 * 60        # 08:00 Paris (Europe open)

    # v2b: no entry within [-before; +after] minutes of a High-impact
    # economic release touching one of the instrument's mapped currencies.
    econ_blackout_before_min: int = 60
    econ_blackout_after_min: int = 30

    # day guardrails
    max_open_positions: int = 3
    max_positions_per_instrument: int = 1
    max_trades_per_day: int = 6            # v2b: 4 -> 6 (the cap censored 20 setups incl. winners)
    daily_stop_pct: float = -0.015         # v2b: -1 % -> -1.5 % (3 losses at 0.5 % risk)
    max_consec_losses: int = 3
    pause_after_losses_min: int = 240       # swing: 4h cooldown after a streak

    # per-trade risk (agent virtual balance 10 000 USD)
    risk_per_trade: float = 0.001    # w4 GO reel technique: 0.5 % -> 0.1 % (~10 USD per trade)
    tp_r_multiple: float = 1.5             # v2b: residual take profit at 1.5x the stop distance
    partial_exit_r: float = 1.0            # v2b: plan: close this fraction at +1 R...
    partial_exit_fraction: float = 0.5      # ...then move the residual SL to breakeven
    broker_sl_pct: float = 0.02             # net broker SL 2 % (swing distances)
    max_holding_hours: int = 96              # time exit: no position older than 4 days
    margin_cap_ratio: float = 0.34
    min_exposure_usd: float = 1000.0
    allowed_leverages: tuple[int, ...] = (1, 2, 5, 10, 20)

    # costs (v2a, 2026-11-27): per-trade filter, the spread must stay under
    # a fraction of the structural stop distance R (replaces the flat
    # 0.05 %-of-price cap: the cost only makes sense relative to the risk)
    max_spread_of_stop: float = 0.10        # (ask-bid) <= 10 % of |entry - stop|
