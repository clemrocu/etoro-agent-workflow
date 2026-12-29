"""Session poll: one bounded run per M5 close, stateless, API as source of truth.

The Vibe layer creates the bounded schedule (interval PT5M + end_at) that fires
this workflow. Each run: read the clock, the account and the whole market
universe, manage exits (day stop, weekend flat, time exit), evaluate at most one
pullback entry under the project guardrails, report. Nothing is kept between
runs, so any run is safely retryable and no Temporal state survives a session.
"""

from typing import Any

from mistralai import workflows
from mistralai.workflows import workflow
from pydantic import BaseModel

with workflow.unsafe.imports_passed_through():
    from worker.activities import (
        evaluate,
        manage_partial_exits,
        manage_positions,
        notify_market_closes,
        now_context,
        place_entry,
        read_account_state,
        read_econ_events,
        read_markets,
    )
    from worker.config import SessionConfig


class PollResult(BaseModel):
    status: str
    minute_of_day: int
    decision: str
    events: list[str] = []
    # Decision context (2026-12-03): the candidate's symbol, score and the
    # quote pair actually used, logged for every outcome so the weekly review
    # can reprice signals ex-post. None when no candidate existed.
    symbol: str | None = None
    score: float | None = None
    quote_ask: float | None = None
    quote_bid: float | None = None
    spread: float | None = None
    # v2a.1 observability (2026-12-04): the computed entry (last closed M15
    # close, the basis of the TP/SL structure), the candidate's H1/M15 bar
    # counts, and universe-level H1 read health (h1_ok / h1_bars_min), so the
    # weekly review can diagnose candles-read and sizing-block classes.
    entry_close: float | None = None
    h1_bars: int | None = None
    m15_bars: int | None = None
    h1_ok: int | None = None
    h1_bars_min: int | None = None


@workflows.workflow.define(
    name="session-poll",
    workflow_display_name="eToro agent: session poll",
    workflow_description=(
        "One 5-minute polling step of the pullback swing strategy on the eToro "
        "agent portfolio: manage exits (day stop, weekend flat, time exit), then "
        "evaluate at most one entry across the multi-session universe under the "
        "project guardrails. Stateless by design."
    ),
)
class SessionPoll:
    @workflows.workflow.entrypoint
    async def run(self, config: SessionConfig | None = None) -> PollResult:
        config = config or SessionConfig()
        now = await now_context()
        state = await read_account_state(config)
        markets = await read_markets(config)
        # v2b: High-impact econ events for the blackout filter. Unavailable
        # calendar fails OPEN (the blackout check is skipped, never blocking).
        econ_events = await read_econ_events()
        if econ_events is None:
            econ_events = []

        managed = await manage_positions(config, state, now)
        events = list(managed["events"])
        # v2c.1 (2026-12-29): broker-side TP/SL closures never pass through
        # manage_positions; detected on today's closed trades (stateless
        # window dedupe) and notified with their eToro close time (Paris).
        events.extend(await notify_market_closes(state))

        # A managed exit failure halts the session: skip the entry.
        if state.get("read_error"):
            events.append(f"account state: {state['read_error']}")
            return PollResult(
                status="halted", minute_of_day=now["minute_of_day"],
                decision="skip", events=events,
            )

        # Positions the exit pass may have closed are no longer candidates.
        closed_ids = set(managed.get("closed") or [])
        if closed_ids:
            state["positions"] = [
                p for p in state.get("positions") or [] if p["id"] not in closed_ids
            ]

        # v2c (2026-12-28): real partial exit at +partial_exit_r - close the
        # fraction, move the residual SL to breakeven. Skipped in dry-run.
        partial = await manage_partial_exits(config, state, markets)
        events.extend(partial.get("events") or [])

        decision = await evaluate(config, state, markets, now, econ_events)
        if decision["action"] == "open":
            if config.dry_run:
                events.append(
                    f"dry-run entry skipped: {decision['symbol']} "
                    f"{decision['direction']} @ {decision['entry_rate']:.5f} "
                    f"SL {decision['order_spec']['StopLossRate']} "
                    f"TP {decision['order_spec']['TakeProfitRate']}"
                )
                pe = decision.get("partial_exit")
                if pe:
                    events.append(
                        f"partial-exit plan: {decision['symbol']} "
                        f"{int(pe['fraction'] * 100)}% @ +{pe['r']:.1f}R ({pe['price']:.5f}), "
                        f"residual SL to breakeven after trigger"
                    )
                status = "dry-run"
            elif managed["halted"]:
                events.append("entry skipped: session halted by the exit pass")
                status = "halted"
            else:
                order = await place_entry(config, decision)
                events.append(
                    f"entry {decision['symbol']} {decision['direction']}: "
                    f"{'ok' if order.ok else order.detail}"
                )
                status = "entered" if order.ok else "halted"
        else:
            status = "ok"
            events.append(decision["reason"])

        return PollResult(
            status=status,
            minute_of_day=now["minute_of_day"],
            decision=(
                f"{decision.get('symbol')} {decision.get('direction')}"
                if decision["action"] == "open" else decision.get("reason", "skip")
            ),
            events=events,
            symbol=decision.get("symbol"),
            score=decision.get("score"),
            quote_ask=decision.get("quote_ask"),
            quote_bid=decision.get("quote_bid"),
            spread=decision.get("spread"),
            entry_close=decision.get("entry_close"),
            h1_bars=decision.get("h1_bars"),
            m15_bars=decision.get("m15_bars"),
            h1_ok=decision.get("h1_ok"),
            h1_bars_min=decision.get("h1_bars_min"),
        )
