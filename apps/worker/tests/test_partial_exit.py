"""v2c partial-exit checks (real execution, 2026-12-28).

House style: run with `python3 tests/test_partial_exit.py` (no pytest, no
dependency beyond pydantic via worker.config), same CHECKS runner as the other
pure checks, so the CI pure-checks job executes every function for real.
"""

import os
import sys

_ROOT = os.path.dirname(__file__)
sys.path.insert(0, os.path.join(_ROOT, "..", "src"))

from worker.config import SessionConfig  # noqa: E402
from worker.rules import (  # noqa: E402
    partial_exit_done,
    partial_exit_due,
    partial_exit_units,
)

CFG = SessionConfig()
CHECKS = []


def check(fn):
    CHECKS.append(fn)
    return fn


def _pos(is_buy=True, open_rate=100.0, sl=99.0, units=0.003278):
    return {"id": 1, "instrument_id": 32, "is_buy": is_buy,
            "open_rate": open_rate, "units": units, "stop_loss_rate": sl}


@check
def done_when_sl_at_breakeven_long():
    assert partial_exit_done(_pos(sl=100.0)) is True
    assert partial_exit_done(_pos(sl=100.5)) is True   # SL beyond BE: done


@check
def not_done_structural_sl():
    assert partial_exit_done(_pos(sl=99.0)) is False
    assert partial_exit_done(_pos(is_buy=False, open_rate=100.0, sl=101.0)) is False


@check
def done_short_breakeven():
    assert partial_exit_done(_pos(is_buy=False, open_rate=100.0, sl=99.5)) is True


@check
def due_at_1r_long_bid():
    # R = 1.0 (entry 100, SL 99): the bid must reach 101 to trigger.
    assert partial_exit_due(_pos(), exit_rate=101.0, config=CFG) is True
    assert partial_exit_due(_pos(), exit_rate=100.9, config=CFG) is False


@check
def due_uses_ask_for_short():
    # short: entry 100, SL 101 (R = 1): the ask must fall to 99 to trigger.
    p = _pos(is_buy=False, open_rate=100.0, sl=101.0)
    assert partial_exit_due(p, exit_rate=99.0, config=CFG) is True
    assert partial_exit_due(p, exit_rate=99.1, config=CFG) is False


@check
def due_never_after_done():
    assert partial_exit_due(_pos(sl=100.0), exit_rate=110.0, config=CFG) is False


@check
def due_placeholder_sl_never_triggers():
    # eToro near-zero SL placeholder: R is huge, the move can never reach it.
    assert partial_exit_due(_pos(sl=0.0001), exit_rate=110.0, config=CFG) is False


@check
def units_half():
    assert partial_exit_units(_pos(units=0.003278), CFG) == 0.001639


@check
def units_too_small_returns_zero():
    # A fraction that rounds to 0 or to the whole position is not splittable.
    assert partial_exit_units(_pos(units=0.000001), CFG) == 0.0
    assert partial_exit_units(_pos(units=0.0), CFG) == 0.0


def main() -> int:
    failed = 0
    for fn in CHECKS:
        try:
            fn()
            print(f"ok    - {fn.__name__}")
        except AssertionError as e:
            failed += 1
            print(f"FAIL  - {fn.__name__}: {e or 'assertion'}")
        except Exception as e:  # noqa: BLE001
            failed += 1
            print(f"ERROR - {fn.__name__}: {type(e).__name__}: {e}")
    else:
        print(f"\n{len(CHECKS) - failed}/{len(CHECKS)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
