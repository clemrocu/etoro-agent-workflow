"""Pure checks of the strategy seam: run `python3 tests/test_strategy.py`.

Covers the decision-context contract (2026-12-03): whatever the outcome, the
Decision must carry the candidate's symbol and score so the PollResult log can
reprice every candidate ex-post during the weekly review. Pure stdlib fixtures
built on the module's own zone math, same spirit as test_pullback.
"""

import os
import sys

_ROOT = os.path.dirname(__file__)
sys.path.insert(0, os.path.join(_ROOT, "..", "src"))

from worker import pullback, strategy  # noqa: E402
from worker.config import SessionConfig  # noqa: E402

CHECKS = []


def check(name):
    def deco(fn):
        CHECKS.append((name, fn))
        return fn
    return deco


def candle(o, h, l, c):
    return {"open": o, "high": h, "low": l, "close": c}


def ramp_h1(n=220, start=100.0, slope=0.1):
    """Monotone H1 ramp: EMA20 > EMA50 > EMA200 guaranteed for slope > 0."""
    return [candle(c, c + 0.01, c - 0.01, c) for c in (start + slope * i for i in range(n))]


def signal_market(iid=1, side="up"):
    """A one-instrument snapshot that produces a valid pullback candidate."""
    sign = 1.0 if side == "up" else -1.0
    h1 = ramp_h1(slope=0.1 * sign)
    e20 = pullback.ema([c["close"] for c in h1], 20)[-1]
    step, rng = 0.02 * sign, 0.06
    m15 = [candle(b, b + rng / 2, b - rng / 2, b + step)
           for b in (e20 + 0.004 * e20 * sign + step * i for i in range(30))]
    if side == "up":
        m15 += [
            candle(e20 - 0.02, e20 + 0.02, e20 - 0.30, e20 + 0.01),
            candle(e20 + 0.01, e20 + 0.02, e20 - 1.00, e20 + 0.02),
            candle(e20 + 0.02, e20 + 0.02, e20 - 0.30, e20 + 0.03),
            candle(e20 + 0.03, e20 + 0.34, e20 + 0.02, e20 + 0.30),
        ]
    else:
        m15 += [
            candle(e20 + 0.02, e20 + 0.30, e20 - 0.02, e20 - 0.01),
            candle(e20 - 0.01, e20 + 1.00, e20 - 0.02, e20 - 0.02),
            candle(e20 - 0.02, e20 + 0.30, e20 - 0.02, e20 - 0.03),
            candle(e20 - 0.03, e20 + 0.02, e20 - 0.34, e20 - 0.30),
        ]
    return {iid: {"m15": m15, "h1": h1}}


@check("open decision carries symbol, score and the full geometry")
def _():
    d = strategy.decide(signal_market(1, "up"), {"balance": 10000.0, "positions": []}, SessionConfig())
    assert d.action == "open", d.reason
    assert d.symbol == "EURUSD"
    assert d.score is not None and d.score > 0, f"score not carried: {d.score}"
    assert d.direction == "buy"
    assert d.entry_rate and d.stop_rate and d.tp_rate
    assert d.entry_rate > d.stop_rate and d.tp_rate > d.entry_rate


@check("sell decision: context carried on the short side too")
def _():
    d = strategy.decide(signal_market(32, "down"), {"balance": 10000.0, "positions": []}, SessionConfig())
    assert d.action == "open", d.reason
    assert d.symbol == "GER40"
    assert d.score is not None and d.score > 0
    assert d.direction == "sell"
    assert d.stop_rate > d.entry_rate > d.tp_rate


@check("no candidate: skip with reason, context left None")
def _():
    d = strategy.decide({}, {"balance": 10000.0, "positions": []}, SessionConfig())
    assert d.action == "skip"
    assert d.reason == "no pullback candidate"
    assert d.symbol is None and d.score is None
    assert d.entry_rate is None and d.stop_rate is None


@check("flat market (no aligned trend): same skip contract")
def _():
    flat = [candle(100, 100.05, 99.95, 100) for _ in range(220)]
    m15 = [candle(100, 100.05, 99.95, 100) for _ in range(35)]
    d = strategy.decide({1: {"m15": m15, "h1": flat}}, {"balance": 10000.0, "positions": []}, SessionConfig())
    assert d.action == "skip"
    assert d.reason == "no pullback candidate"
    assert d.score is None


@check("blocked-candidate context: the pre-strategy guardrail sees the candidate")
def _():
    ctx = strategy.blocked_candidate_context(
        signal_market(1, "up"), {"balance": 10000.0, "positions": []}, SessionConfig())
    assert ctx["symbol"] == "EURUSD", ctx
    assert ctx["score"] is not None and ctx["score"] > 0, ctx
    empty = strategy.blocked_candidate_context(
        {}, {"balance": 10000.0, "positions": []}, SessionConfig())
    assert empty == {"symbol": None, "score": None}, empty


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
