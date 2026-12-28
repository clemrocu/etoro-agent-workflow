"""Order-plumbing checks (2026-12-28 real-session crash: int orderID)."""

from worker.activities import OrderResult, _coerce_order_id


def test_coerce_int_order_id():
    # The 2026-12-28 crash: eToro returns orderID as an int (e.g. 1676027392),
    # OrderResult.order_id is typed str -> pydantic ValidationError AFTER the
    # order was accepted, auto-pausing the real-session schedule.
    assert _coerce_order_id(1676027392) == "1676027392"


def test_coerce_none_order_id():
    assert _coerce_order_id(None) is None


def test_coerce_string_passthrough():
    assert _coerce_order_id("abc-123") == "abc-123"


def test_order_result_accepts_coerced_id():
    result = OrderResult(ok=True, order_id=_coerce_order_id(1675930259),
                         position_id=3665662002, detail="order 1675930259 accepted")
    assert result.order_id == "1675930259"
    assert result.ok is True
