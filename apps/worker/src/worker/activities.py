"""Socle activities: clock, account state, markets, decision, execution, notify.

All non-deterministic or side-effecting work lives here (Temporal sandbox): the
workflow bodies only orchestrate. Order-sending activities are single-attempt
(retry_policy_max_attempts=1) and own their idempotent retry, so Temporal replay
can never double-fire an order. Activities never log credentials.
"""

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
import structlog
from mistralai import workflows
from pydantic import BaseModel

from env.etoro import env as etoro_env
from worker import etoro as etoro_lib
from worker import pullback, rules, strategy
from worker.config import SessionConfig

TIMEOUT = timedelta(seconds=120)
logger = structlog.get_logger("etoro-agent")

PARIS = etoro_lib.PARIS
M15 = etoro_lib.M15
H1 = etoro_lib.H1
CANDLES_M15 = 60
CANDLES_H1 = 211          # candles API returns `count` bars incl. the forming one: ask 211
                           # -> 210 CLOSED bars (EMA200 needs 200 + warm-up margin)
SCAN_PAUSE_S = 1.2        # pacing between instrument reads (shared 60 req/min:
                           # 17 H1 + rates + few M15 -> worst case ~38 req/poll)


# ------------------------------------------------------------------
# clock
# ------------------------------------------------------------------
@workflows.activity(start_to_close_timeout=TIMEOUT)
async def now_context() -> dict[str, Any]:
    """Everything the deterministic workflow body needs to know about time."""
    now = datetime.now(PARIS)
    return {
        "iso": now.isoformat(),
        "minute_of_day": now.hour * 60 + now.minute,
        "weekday": now.weekday(),
        "date": now.date().isoformat(),
        "utc_iso": datetime.now(timezone.utc).isoformat(),
    }


# ------------------------------------------------------------------
# reads
# ------------------------------------------------------------------
def _day_stats(trades: list[dict] | None) -> dict[str, Any]:
    if trades is None:
        return {}
    pnl = round(sum(t["net"] for t in trades), 2)
    streak = 0
    for t in reversed(trades):
        if t["net"] < 0:
            streak += 1
        else:
            break
    return {
        "today_trades": len(trades),
        "today_net_pnl": pnl,
        "consec_losses": streak,
        "last_close": trades[-1]["closed"] if trades else None,
    }


@workflows.activity(start_to_close_timeout=TIMEOUT)
async def read_account_state(config: SessionConfig) -> dict[str, Any]:
    """Single-source-of-truth account snapshot: balance, positions, day stats."""
    if not etoro_env.has_auth():
        return {"read_error": "no eToro credential configured (ETORO_TOKEN or keys)"}
    client = etoro_lib.EtoroClient()
    balance = await client.get_balance()
    positions = await client.get_positions()
    trades = await client.get_today_trades()
    if balance is None or positions is None:
        return {"read_error": "balance or portfolio unreadable", "positions": [], "balance": None,
                "today_trades": 0, "today_net_pnl": 0.0, "consec_losses": 0, "last_close": None}
    state = {
        "balance": balance,
        "positions": positions,
        **_day_stats(trades),
    }
    if trades is not None:
        # v2c.1: raw enriched trades feed the broker TP/SL closure detector.
        state["closed_today"] = trades
    else:
        state["read_error"] = "trade history unreadable"
    return state


@workflows.activity(start_to_close_timeout=TIMEOUT)
async def read_markets(config: SessionConfig) -> dict[int, dict[str, Any]]:
    """{instrument_id: {ask, bid, m15: [...], h1: [...]}} for the whole universe.

    v2a two-pass scan: one batched rates call, then a paced H1 read per
    instrument; the M15 read (the expensive half) only happens where the H1
    trend is aligned and the price sits near the pullback zone
    (pullback.near_pullback_zone). A failing instrument yields a snapshot
    with a read_error instead of blocking the scan. The pre-filter is
    conservative: an instrument it skips could not produce a signal anyway.
    """
    if not etoro_env.has_auth():
        return {}
    client = etoro_lib.EtoroClient()
    ids = list(config.instruments)
    rates = await client.get_rates(ids)
    markets: dict[int, dict[str, Any]] = {}
    near_zone: list[int] = []
    # Pass 1: rates + H1 for everyone.
    for iid in ids:
        snap: dict[str, Any] = {"m15": []}
        if iid in rates:
            snap["ask"], snap["bid"] = rates[iid]
        else:
            snap["read_error"] = "rate unreadable"
        h1 = await client.get_candles(iid, "OneHour", CANDLES_H1, H1)
        snap["h1"] = h1 or []
        if h1 is None:
            snap["read_error"] = snap.get("read_error") or "candles unreadable"
        elif pullback.near_pullback_zone(h1):
            near_zone.append(iid)
        markets[iid] = snap
        await asyncio.sleep(SCAN_PAUSE_S)
    # Pass 2: M15 only for the near-zone candidates.
    for iid in near_zone:
        m15 = await client.get_candles(iid, "FifteenMinutes", CANDLES_M15, M15)
        if m15 is None:
            markets[iid]["read_error"] = markets[iid].get("read_error") or "candles unreadable"
        markets[iid]["m15"] = m15 or []
        await asyncio.sleep(SCAN_PAUSE_S)
    return markets


# ------------------------------------------------------------------
# econ calendar (v2b blackout source)
# ------------------------------------------------------------------
FF_CALENDAR_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
FF_USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"


@workflows.activity(start_to_close_timeout=TIMEOUT)
async def read_econ_events() -> list[dict[str, Any]] | None:
    """High-impact releases of the running week, or None when unavailable.

    v2b blackout source: the public ForexFactory JSON feed, one call per poll
    (no eToro quota). Failure returns None: the blackout check then fails OPEN
    (logged upstream) so calendar downtime never stops the collection.
    """
    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=True) as client:
            res = await client.get(
                FF_CALENDAR_URL,
                headers={"User-Agent": FF_USER_AGENT, "Accept": "application/json"},
            )
        if res.status_code != 200:
            return None
        events = res.json()
    except (httpx.HTTPError, ValueError):
        return None
    out: list[dict[str, Any]] = []
    for e in events or []:
        if (e.get("impact") or "") != "High":
            continue
        try:
            t = datetime.fromisoformat(str(e["date"]))
        except (KeyError, ValueError):
            continue
        out.append({
            "currency": e.get("country"),
            "title": e.get("title"),
            "time_utc": t.astimezone(timezone.utc).isoformat(),
        })
    return out


# ------------------------------------------------------------------
# decision (strategy + guardrails)
# ------------------------------------------------------------------
@workflows.activity(start_to_close_timeout=TIMEOUT)
async def evaluate(
    config: SessionConfig, state: dict[str, Any], markets: dict[int, dict[str, Any]],
    now_ctx: dict[str, Any], econ_events: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Strategy decision under the guardrails: {action: open|skip, reason, order_spec?}."""
    # v2a.1 scan observability: universe-level H1 read health (how many
    # instruments returned candles, and the smallest bar count seen). The
    # 2026-12-03 candles-bug class (truncated/empty reads) shows up here as
    # h1_ok below the universe size or h1_bars_min far below CANDLES_H1.
    scan = {
        "h1_ok": sum(1 for s in markets.values() if s.get("h1")),
        "h1_bars_min": min((len(s.get("h1") or []) for s in markets.values()),
                           default=None),
    }
    blocked = rules.entry_blocked_reason(state, now_ctx, config)
    if blocked:
        result = {"action": "skip", "reason": f"guardrail: {blocked}", **scan}
        # v2a.2 observability: the Asian block fires before the strategy, so
        # the censored candidate (symbol + score, like the sizing skip since
        # v2a.1) would stay invisible to the weekly review. Evaluate anyway
        # to log what the block costs; the decision itself is unchanged.
        if blocked == "asian session entry block" and markets:
            result.update(strategy.blocked_candidate_context(markets, state, config))
        return result
    if not markets:
        return {"action": "skip", "reason": "guardrail: markets unreadable", **scan}
    decision = strategy.decide(markets, state, config)
    if decision.action == "skip":
        return {"action": "skip", "reason": decision.reason,
                "symbol": decision.symbol, "score": decision.score, **scan}
    snap = markets.get(decision.instrument_id) or {}
    if snap.get("read_error"):
        return {"action": "skip", "reason": f"guardrail: market of {decision.symbol} unreadable",
                "symbol": decision.symbol, "score": decision.score, **scan}
    ask, bid = snap["ask"], snap["bid"]
    direction = decision.direction or "buy"
    # v2b entry basis: the computed M15 close that sized the TP/SL structure,
    # not the live quote (w2 measured 0.03-2.2 price gaps between the two; the
    # live quote stays logged as context). The market order anchors there.
    entry_rate = decision.entry_rate or (ask if direction == "buy" else bid)
    # Decision context for the poll log: the quote pair actually used, the
    # measured spread and the candidate score travel with every outcome so the
    # weekly review can reprice signals ex-post without guessing.
    context = {**scan, "symbol": decision.symbol, "score": decision.score,
               "quote_ask": ask, "quote_bid": bid, "spread": round(ask - bid, 6),
               # v2a.1: the computed entry (last CLOSED M15 close) that sized
               # the TP/SL structure, plus the bar counts behind the signal.
               "entry_close": decision.entry_rate,
               "h1_bars": len(snap.get("h1") or []),
               "m15_bars": len(snap.get("m15") or [])}
    # v2a cost filter: the spread is capped relative to the stop distance.
    if not rules.spread_ok(ask, bid, entry_rate, decision.stop_rate, config):
        spread = ask - bid
        dist = abs(entry_rate - decision.stop_rate)
        return {"action": "skip",
                "reason": (f"guardrail: {decision.symbol} spread {spread:.5f} above "
                           f"{config.max_spread_of_stop:.0%} of the stop distance {dist:.5f}"),
                **context}
    sizing, reason = rules.size_trade(state["balance"], entry_rate, decision.stop_rate, config)
    if sizing is None:
        # Name the instrument: a sizing guardrail hit is diagnosable per symbol.
        return {"action": "skip", "reason": f"guardrail: {decision.symbol} {reason}",
                **context}
    # v2b econ blackout: no entry within [-before; +after] of a High release
    # on one of the instrument's mapped currencies (fail-open when unreadable).
    blackout = rules.econ_blackout_reason(
        decision.instrument_id, econ_events, now_ctx.get("utc_iso") or now_ctx["iso"], config,
    )
    if blackout:
        return {"action": "skip", "reason": f"guardrail: {decision.symbol} {blackout}",
                **context}
    order_spec = rules.build_order_spec(
        decision.instrument_id or 0, direction, entry_rate, sizing,
        decision.stop_rate, decision.tp_rate, config,
    )
    # v2b partial-exit plan (dry-run: logged for the weekly review; real
    # execution of the split is a v2c concern, the TP attached is the residual).
    dist = abs(entry_rate - (decision.stop_rate or entry_rate))
    partial_price = entry_rate + (dist if direction == "buy" else -dist) * config.partial_exit_r
    partial_exit = {
        "r": config.partial_exit_r,
        "fraction": config.partial_exit_fraction,
        "price": round(partial_price, 6),
    }
    return {
        "action": "open",
        "instrument_id": decision.instrument_id,
        "symbol": decision.symbol,
        "direction": direction,
        "entry_rate": entry_rate,
        "sizing": sizing,
        "order_spec": order_spec,
        "partial_exit": partial_exit,
        # known ids: the post-order failsafe must only match NEW positions
        "known_position_ids": [p["id"] for p in state.get("positions") or []],
        **context,
    }


# ------------------------------------------------------------------
# execution
# ------------------------------------------------------------------
class OrderResult(BaseModel):
    ok: bool = False
    order_id: str | None = None
    position_id: int | None = None
    halt_session: bool = False
    detail: str = ""


def _coerce_order_id(value: Any) -> str | None:
    """eToro returns orderID as an int; OrderResult.order_id is typed str.

    The 2026-12-28 real-session crash: both accepted orders (GER40, NSDQ100)
    passed on eToro, then place_entry raised a pydantic ValidationError
    (string_type) and the schedule auto-paused. Coerce at the boundary.
    """
    return None if value is None else str(value)


@workflows.activity(start_to_close_timeout=TIMEOUT, retry_policy_max_attempts=1)
async def place_entry(config: SessionConfig, decision: dict[str, Any]) -> OrderResult:
    """Single-attempt activity: owns its idempotent retry with the same x-request-id."""
    import uuid as uuidlib

    client = etoro_lib.EtoroClient()
    url_path = client._routes["market_open"]
    body = decision["order_spec"]
    rid = str(uuidlib.uuid4())
    status, data = await client.call("POST", url_path, body=body, request_id=rid)
    if status in etoro_lib.RETRYABLE:
        await asyncio.sleep(4)
        status, data = await client.call("POST", url_path, body=body, request_id=rid)
    if status != 200:
        # Failsafe: a timeout may still have opened the position; look for it.
        known = set(decision.get("known_position_ids") or [])
        found = await _detect_new_position(client, known, deadline=8)
        if found:
            await _notify_http(
                title="eToro agent: order in timeout, position opened",
                message=(f"Position {found['id']} on {decision.get('symbol')} visible "
                         f"after HTTP {status}. Check the account."),
                priority="high", tags="warning",
            )
            return OrderResult(ok=True, position_id=found["id"], halt_session=True,
                               detail=f"opened after HTTP {status}")
        return OrderResult(ok=False, halt_session=True,
                           detail=f"order rejected: HTTP {status} {str(data)[:180]}")
    order_id = _coerce_order_id(((data or {}).get("orderForOpen") or {}).get("orderID"))
    found = await _detect_new_position(client, set(), deadline=15)
    await _notify_http(
        title="eToro agent: position opened",
        message=(f"{decision['direction'].upper()} {decision.get('symbol')} "
                 f"{decision['sizing']['units']} units @ ~{decision['entry_rate']:.5f} "
                 f"(order {order_id}). Structural TP/SL attached."),
        priority="default", tags="chart_with_upwards_trend",
    )
    return OrderResult(ok=True, order_id=order_id, position_id=found["id"] if found else None,
                       detail=f"order {order_id} accepted")


async def _detect_new_position(client, pre_ids: set, deadline: float = 15):
    end = asyncio.get_running_loop().time() + deadline
    while asyncio.get_running_loop().time() < end:
        positions = await client.get_positions()
        if positions:
            new = [p for p in positions if p["id"] not in pre_ids]
            if new:
                return max(new, key=lambda p: p["id"])
        await asyncio.sleep(2.5)
    return None


@workflows.activity(start_to_close_timeout=TIMEOUT, retry_policy_max_attempts=1)
async def close_position(config: SessionConfig, position: dict[str, Any], reason: str) -> OrderResult:
    import uuid as uuidlib

    client = etoro_lib.EtoroClient()
    path = client._routes["market_close"].format(position_id=position["id"])
    # Spec casing (createTradingExecutionMarketCloseOrdersPositionsByPositionId):
    # the required body key is "InstrumentId"; omitted UnitsToDeduct closes all.
    body = {"InstrumentId": position["instrument_id"]}
    rid = str(uuidlib.uuid4())
    status, data = await client.call("POST", path, body=body, request_id=rid)
    if status in etoro_lib.RETRYABLE:
        await asyncio.sleep(4)
        status, data = await client.call("POST", path, body=body, request_id=rid)
    if status != 200:
        return OrderResult(ok=False, halt_session=True,
                          detail=f"close of {position['id']} failed: HTTP {status} {str(data)[:180]}")
    if reason in ("day-stop", "weekend", "time-exit"):
        await _notify_http(
            title=f"eToro agent: position closed ({reason})",
            message=(f"Position {position['id']} on instrument {position['instrument_id']} "
                      f"closed by the {reason} guardrail."),
            priority="high" if reason == "day-stop" else "default",
            tags="warning" if reason == "day-stop" else "no_entry_sign",
        )
    return OrderResult(ok=True, position_id=position["id"], detail=f"closed ({reason})")


@workflows.activity(start_to_close_timeout=TIMEOUT)
async def manage_positions(
    config: SessionConfig, state: dict[str, Any], now_ctx: dict[str, Any]
) -> dict[str, Any]:
    """Day stop, weekend flat, time exit: {closed, events, halted}. Never raises."""
    events: list[str] = []
    positions = state.get("positions") or []
    halted = False
    if not positions:
        return {"closed": [], "events": [], "halted": False}

    async def close_all(reason: str) -> list[int]:
        nonlocal halted
        closed = []
        for p in positions:
            res = await close_position(config, p, reason)
            closed.append(p["id"])
            events.append(f"{reason} close {p['id']}: {'ok' if res.ok else res.detail}")
            halted = halted or (not res.ok and res.halt_session)
        return closed

    if rules.day_stop_hit(state, config):
        closed = await close_all("day-stop")
        await _notify_http(
            title="eToro agent: daily stop",
            message=(f"Day P/L {state.get('today_net_pnl')} reached the stop: "
                     f"all positions closed, no more entries today."),
            priority="high", tags="warning",
        )
        return {"closed": closed, "events": events, "halted": True}

    if rules.weekend_flat_due(now_ctx, config):
        closed = await close_all("weekend")
        return {"closed": closed, "events": events, "halted": halted}

    for p in rules.time_exit_positions(positions, now_ctx, config):
        res = await close_position(config, p, "time-exit")
        events.append(f"time-exit close {p['id']}: {'ok' if res.ok else res.detail}")
        halted = halted or (not res.ok and res.halt_session)
    # All closed ids from the time exit (computed twice: determinism preserves order).
    closed = [p["id"] for p in rules.time_exit_positions(positions, now_ctx, config)]
    return {"closed": closed, "events": events, "halted": halted}


# ------------------------------------------------------------------
# v2c: real partial exit (+1R closes the fraction, residual SL to breakeven)
# ------------------------------------------------------------------
@workflows.activity(start_to_close_timeout=TIMEOUT)
async def manage_partial_exits(
    config: SessionConfig, state: dict[str, Any], markets: dict[int, dict[str, Any]],
) -> dict[str, Any]:
    """Close the partial fraction of positions past +partial_exit_r; SL to BE.

    Stateless idempotency: the residual stop moved to breakeven IS the marker
    (rules.partial_exit_done), so the SL move happens BEFORE the partial
    close; a failed close after a successful SL move leaves a protected
    position and never retries (conservative), while the reverse order could
    double-close. Dry-run sessions skip this pass entirely (the plan is
    logged at entry time). Failures notify but never halt the session.
    """
    events: list[str] = []
    if config.dry_run:
        return {"events": events}
    client = etoro_lib.EtoroClient()
    for p in state.get("positions") or []:
        snap = (markets or {}).get(p.get("instrument_id")) or {}
        ask, bid = snap.get("ask"), snap.get("bid")
        if not ask or not bid:
            continue
        exit_rate = bid if p.get("is_buy") else ask
        if not rules.partial_exit_due(p, exit_rate, config):
            continue
        # 1) residual SL to breakeven FIRST: this is the done-marker.
        status, _ = await client.update_position_sl(p["id"], p["open_rate"])
        if status not in (200, 202):
            events.append(f"partial-exit {p['id']}: breakeven SL move failed: HTTP {status}")
            await _notify_http(
                title="eToro agent: partial-exit SL move failed",
                message=(f"Position {p['id']} (instrument {p.get('instrument_id')}) reached "
                         f"+{config.partial_exit_r:.1f}R but the breakeven SL update "
                         f"returned HTTP {status}. Check the position."),
                priority="high", tags="warning",
            )
            continue
        events.append(f"partial-exit {p['id']}: residual SL moved to breakeven "
                      f"@ {p['open_rate']:.5f}")
        # 2) close the partial fraction.
        ded = rules.partial_exit_units(p, config)
        if ded <= 0:
            events.append(f"partial-exit {p['id']}: fraction too small to close, kept whole")
            continue
        status, data = await client.close_position_partial(p["id"], p["instrument_id"], ded)
        if status == 200:
            order_id = _coerce_order_id(((data or {}).get("orderForClose") or {}).get("orderID"))
            events.append(f"partial-exit {p['id']}: closed {ded} units (order {order_id})")
            await _notify_http(
                title="eToro agent: partial exit executed",
                message=(f"Position {p['id']} (instrument {p.get('instrument_id')}) hit "
                         f"+{config.partial_exit_r:.1f}R: {ded} units closed, residual SL "
                         f"at breakeven, TP untouched."),
                priority="default", tags="chart_with_upwards_trend",
            )
        else:
            events.append(f"partial-exit {p['id']}: close of {ded} units failed: "
                          f"HTTP {status} {str(data)[:120]}")
            await _notify_http(
                title="eToro agent: partial close failed",
                message=(f"Position {p['id']} (instrument {p.get('instrument_id')}): SL is at "
                         f"breakeven but the {ded}-unit close returned HTTP {status}. "
                         f"Check the position."),
                priority="high", tags="warning",
            )
    return {"events": events}


# ------------------------------------------------------------------
# notify (ntfy)
# ------------------------------------------------------------------
def _paris_stamp(event_time: datetime | None = None) -> str:
    """Paris timestamp carried in every notification, e.g. '29/12/2026 15h04'."""
    now = event_time or datetime.now(PARIS)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(PARIS).strftime("%d/%m/%Y %Hh%M (Paris)")

def _header_value(value: str) -> str:
    """httpx refuses non-ASCII header values: encode them as %XX UTF-8 (ntfy native)."""
    if value.isascii():
        return value
    return "".join(
        chr(b) if b < 0x80 else f"%{b:02X}" for b in value.encode("utf-8")
    )


async def _notify_http(
    title: str, message: str, priority: str = "default", tags: str = "",
    event_time: datetime | None = None,
) -> dict[str, Any]:
    """Plain helper (activities never call other activities): publish to ntfy.

    Every notification carries the event's eToro timestamp in Paris time:
    `event_time` when the event has its own eToro time (a broker-side close),
    the send time otherwise (the event IS the send).
    """
    message = f"{message}\n\nHorodatage eToro (Paris) : {_paris_stamp(event_time)}"
    topic = etoro_env.ntfy_topic
    if not topic:
        logger.warning("ntfy topic absent: notification skipped", title=title)
        return {"delivered": False, "reason": "no topic"}
    base = etoro_env.ntfy_base_url.rstrip("/")
    url = f"{base}/{topic}"
    async with httpx.AsyncClient(timeout=15) as client:
        res = await client.post(
            url,
            content=message.encode("utf-8"),
            headers={
                "Title": _header_value(title),
                "Priority": priority,
                "Tags": tags,
                "User-Agent": "etoro-agent-workflow/2.0",
            },
        )
    return {"delivered": res.status_code == 200, "http_status": res.status_code}


@workflows.activity(start_to_close_timeout=TIMEOUT, retry_policy_max_attempts=1)
async def notify(title: str, message: str, priority: str = "default", tags: str = "") -> dict[str, Any]:
    """Publish to ntfy. Missing topic logs a warning and returns not-delivered."""
    return await _notify_http(title, message, priority, tags)


# ------------------------------------------------------------------
# v2c.1 broker-side TP/SL closures (2026-12-29)
# ------------------------------------------------------------------
MARKET_CLOSE_WINDOW_MIN = 16   # poll cadence 15 min + margin (see docstring)

@workflows.activity(start_to_close_timeout=TIMEOUT)
async def notify_market_closes(state: dict[str, Any]) -> list[str]:
    """Notify broker-side TP/SL closures among today's closed trades.

    manage_positions only sees the exits IT triggers: a TP or SL hit closes
    the position on the broker side and only surfaces in the trade history
    (state["closed_today"], enriched by read_account_state). Stateless dedupe:
    only trades closed within the last MARKET_CLOSE_WINDOW_MIN minutes notify -
    under the 15-minute poll cadence the first poll after the fill is the only
    one inside the window, so a fill notifies twice only if it happened <= ~1
    minute before a poll. Bot-side closes (day stop, time exit, partial exit)
    fill at the live market price and never match the attached rate, so they
    are not re-notified here. Classification misses gapped-through stops by
    design (rules.market_close_reason).
    """
    events: list[str] = []
    for t in state.get("closed_today") or []:
        reason = rules.market_close_reason(t)
        if not reason:
            continue
        try:
            closed = datetime.fromisoformat(str(t["closed"]).replace("Z", "+00:00"))
        except (KeyError, ValueError):
            continue
        age_s = (datetime.now(timezone.utc) - closed).total_seconds()
        if age_s < 0 or age_s > MARKET_CLOSE_WINDOW_MIN * 60:
            continue
        label = "take-profit hit" if reason == "tp" else "stop-loss hit"
        sym = t.get("symbol") or f"instrument {t.get('instrument_id')}"
        await _notify_http(
            title=f"eToro agent: position closed ({label})",
            message=(
                f"Position {t.get('position_id')} ({t.get('direction') or ''} {sym}, "
                f"{t.get('units')} units) was closed by its {label} at "
                f"{t.get('close_rate'):.5f}. Net {t.get('net', 0.0):+.2f} USD."
            ),
            priority="default" if reason == "tp" else "high",
            tags="chart_with_upwards_trend" if reason == "tp" else "chart_with_downwards_trend",
            event_time=closed,
        )
        events.append(
            f"market close {t.get('position_id')}: {label} @ {t.get('close_rate')}"
        )
    return events
