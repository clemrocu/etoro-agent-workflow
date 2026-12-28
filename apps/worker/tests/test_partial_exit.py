"""v2c partial-exit checks (real execution, 2026-12-28)."""

from worker.config import SessionConfig
from worker.rules import partial_exit_done, partial_exit_due, partial_exit_units

CFG = SessionConfig()


def _pos(is_buy=True, open_rate=100.0, sl=99.0, units=0.003278):
    return {"id": 1, "instrument_id": 32, "is_buy": is_buy,
            "open_rate": open_rate, "units": units, "stop_loss_rate": sl}


def test_done_when_sl_at_breakeven_long():
    assert partial_exit_done(_pos(sl=100.0)) is True
    assert partial_exit_done(_pos(sl=100.5)) is True   # SL beyond BE: done


def test_not_done_structural_sl():
    assert partial_exit_done(_pos(sl=99.0)) is False
    assert partial_exit_done(_pos(is_buy=False, open_rate=100.0, sl=101.0)) is False


def test_done_short_breakeven():
    assert partial_exit_done(_pos(is_buy=False, open_rate=100.0, sl=99.5)) is True


def test_due_at_1r_long_bid():
    # R = 1.0 (entry 100, SL 99): the bid must reach 101 to trigger.
    assert partial_exit_due(_pos(), exit_rate=101.0, config=CFG) is True
    assert partial_exit_due(_pos(), exit_rate=100.9, config=CFG) is False


def test_due_uses_ask_for_short():
    # short: entry 100, SL 101 (R = 1): the ask must fall to 99 to trigger.
    p = _pos(is_buy=False, open_rate=100.0, sl=101.0)
    assert partial_exit_due(p, exit_rate=99.0, config=CFG) is True
    assert partial_exit_due(p, exit_rate=99.1, config=CFG) is False


def test_due_never_after_done():
    assert partial_exit_due(_pos(sl=100.0), exit_rate=110.0, config=CFG) is False


def test_due_placeholder_sl_never_triggers():
    # eToro near-zero SL placeholder: R is huge, the move can never reach it.
    assert partial_exit_due(_pos(sl=0.0001), exit_rate=110.0, config=CFG) is False


def test_units_half():
    assert partial_exit_units(_pos(units=0.003278), CFG) == 0.001639


def test_units_too_small_returns_zero():
    # A fraction that rounds to 0 or to the whole position is not splittable.
    assert partial_exit_units(_pos(units=0.000001), CFG) == 0.0
    assert partial_exit_units(_pos(units=0.0), CFG) == 0.0
