"""Cheron20 init: buy the 20 equiponderated stock lines on the agent portfolio.

Portfolio Cheron20-FGQIKKD (created 2026-12-28, agentPortfolioId
679eb39d-2811-447f-825b-230f783d03dc, virtual balance 10 000 USD, mirrorId
11798898 copying at 10 % -> 50 USD per line in the caller's real account).
The 20 lines are the "Sélection Chéron" (Nicolas Chéron / Franck Morel
guide, screened 2026-12-28: 6 quantitative + 3 qualitative criteria), bought
equiponderated at 5 % of the virtual balance each, leverage 1, no SL/TP:
buy-and-hold, arbitrages only on the guide's four sell triggers.

Auth: the Cheron20 agent token lives in its OWN workspace secret
ETORO_TOKEN_CHERON20 (etoro_token_cheron20), so the swing bot's ETORO_TOKEN
(VibeBot1) is never touched. Same transport as the shared client: x-user-key
+ canonical partner x-api-key, never a Bearer.

Idempotent by design: a line with an open position on the account is skipped,
so a rerun only buys what is missing (e.g. a line rejected because its
market was closed, rerun the next session). dry_run defaults to True:
nothing is sent until it is explicitly flipped off.
"""

from typing import Any

from mistralai import workflows
from mistralai.workflows import workflow
from pydantic import BaseModel, Field

with workflow.unsafe.imports_passed_through():
    import asyncio
    import uuid
    from datetime import timedelta
    from urllib.parse import urlencode  # noqa: F401  (kept for call() extensions)

    import httpx
    import structlog

    from env.etoro import env as etoro_env
    from worker.etoro import (
        PARTNER_API_KEY,
        RETRYABLE,
        TIMEOUT_SECONDS,
        USER_AGENT,
        routes,
    )

logger = structlog.get_logger("cheron20")

# Sélection Chéron, screened 2026-12-28 (all allowOpen, min exposure 10 USD):
LINES: tuple[tuple[int, str], ...] = (
    (1004, "MSFT"), (1855, "SPGI"), (8678, "SAP"), (1914, "INTU"),
    (1450, "ACN"), (4254, "TMUS"), (1046, "V"), (1041, "MA"),
    (1136, "LMT"), (1534, "GD"), (1033, "RTX"), (5040, "HO.PA"),
    (4106, "MCO"), (1567, "LLY"), (4273, "ETN"), (1461, "COST"),
    (2068, "REL.L"), (9457, "TRI"), (6434, "GOOGL"), (1043, "PEP"),
)
ORDER_GAP_SECONDS = 2.5


class Cheron20Config(BaseModel):
    dry_run: bool = True
    amount_usd: float = Field(default=500.0, gt=0)
    min_line_usd: float = Field(default=10.0, gt=0)


class LineResult(BaseModel):
    symbol: str
    instrument_id: int
    action: str
    amount: float | None = None
    status: int | None = None
    detail: str | None = None


class Cheron20Result(BaseModel):
    status: str
    dry_run: bool
    balance_before: float | None = None
    balance_after: float | None = None
    lines: list[LineResult] = []


class _CheronClient:
    """Minimal client on the Cheron20 token: x-user-key + partner x-api-key."""

    def __init__(self, token: str) -> None:
        self._token = token.strip()
        self._base = etoro_env.etoro_base_url.rstrip("/")
        self._routes = routes(etoro_env.etoro_account)

    async def call(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        request_id: str | None = None,
    ) -> tuple[int, Any]:
        headers = {
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
            "x-request-id": request_id or str(uuid.uuid4()),
            "x-api-key": PARTNER_API_KEY,
            "x-user-key": self._token,
        }
        url = f"{self._base}{path}"
        async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS) as client:
            try:
                res = await client.request(method, url, headers=headers, json=body)
            except httpx.HTTPError:
                return 0, {"error": "network"}
            text = res.text
            parsed: Any = None
            if text:
                try:
                    parsed = res.json()
                except ValueError:
                    parsed = {"raw": text[:220]}
            return res.status_code, parsed

    async def balance(self) -> float | None:
        status, data = await self.call("GET", self._routes["pnl"])
        if status != 200 or not data:
            return None
        cp = data.get("clientPortfolio") or {}
        credit = cp.get("credit") or cp.get("amount")
        try:
            return float(credit) if credit is not None else None
        except (TypeError, ValueError):
            return None

    async def open_instrument_ids(self) -> set[int] | None:
        status, data = await self.call("GET", self._routes["portfolio"])
        if status != 200 or not data:
            return None
        out: set[int] = set()
        for p in data.get("clientPortfolio", {}).get("positions") or []:
            try:
                out.add(int(p.get("instrumentID") or 0))
            except (TypeError, ValueError):
                continue
        return out

    async def buy(self, instrument_id: int, amount: float) -> tuple[int, Any]:
        body = {
            "InstrumentID": int(instrument_id),
            "IsBuy": True,
            "Leverage": 1,
            "Amount": round(float(amount), 2),
        }
        rid = str(uuid.uuid4())
        status, data = await self.call(
            "POST", self._routes["market_open"], body=body, request_id=rid
        )
        if status in RETRYABLE:
            await asyncio.sleep(4)
            status, data = await self.call(
                "POST", self._routes["market_open"], body=body, request_id=rid
            )
        return status, data


async def _notify(
    title: str, message: str, priority: str = "default", tags: str = "chart_with_upwards_trend"
) -> None:
    topic = etoro_env.ntfy_topic
    if not topic:
        return
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            await client.post(
                f"{etoro_env.ntfy_base_url.rstrip('/')}/{topic}",
                json={"title": title, "message": message, "priority": priority, "tags": tags},
            )
    except httpx.HTTPError:
        pass


@workflows.activity(start_to_close_timeout=timedelta(minutes=10), retry_policy_max_attempts=1)
async def buy_lines(config: Cheron20Config) -> dict[str, Any]:
    """Single-attempt activity: read the account, then buy every missing line."""
    token = etoro_env.etoro_token_cheron20
    if not token:
        raise RuntimeError(
            "ETORO_TOKEN_CHERON20 is not set (workspace secret etoro_token_cheron20)"
        )
    client = _CheronClient(token)

    balance = await client.balance()
    held = await client.open_instrument_ids()
    if balance is None or held is None:
        await _notify(
            "Cheron20 init: halted",
            "Account state unreadable (balance or portfolio route failed). No order sent.",
            priority="high", tags="warning",
        )
        return {
            "status": "halted", "dry_run": config.dry_run,
            "balance_before": balance, "balance_after": None, "lines": [],
        }

    lines: list[dict[str, Any]] = []
    bought = skipped = failed = 0
    spent = 0.0
    for instrument_id, symbol in LINES:
        if instrument_id in held:
            lines.append({
                "symbol": symbol, "instrument_id": instrument_id,
                "action": "skipped", "detail": "already open",
            })
            skipped += 1
            continue
        amount = config.amount_usd
        remaining = balance - spent
        if remaining < config.min_line_usd:
            lines.append({
                "symbol": symbol, "instrument_id": instrument_id,
                "action": "failed", "detail": f"insufficient balance ({remaining:.2f} USD left)",
            })
            failed += 1
            continue
        if remaining < amount:
            # Last line: invest what the balance still allows (spreads eat a
            # few cents, so the 20th 500 USD order would otherwise fail).
            amount = remaining
        if config.dry_run:
            lines.append({
                "symbol": symbol, "instrument_id": instrument_id,
                "action": "dry_run", "amount": round(amount, 2),
                "detail": "order body ready, nothing sent",
            })
            continue
        status, data = await client.buy(instrument_id, amount)
        if status == 200:
            bought += 1
            spent += amount
            order_id = ((data or {}).get("orderForOpen") or {}).get("orderID")
            lines.append({
                "symbol": symbol, "instrument_id": instrument_id,
                "action": "bought", "amount": round(amount, 2), "status": status,
                "detail": f"order {order_id}",
            })
        else:
            failed += 1
            lines.append({
                "symbol": symbol, "instrument_id": instrument_id,
                "action": "failed", "status": status,
                "detail": str(data)[:180],
            })
        await asyncio.sleep(ORDER_GAP_SECONDS)

    balance_after = await client.balance()
    if config.dry_run:
        status = "dry-run"
    elif bought and not failed:
        status = "ok"
    elif bought:
        status = "partial"
    elif failed:
        status = "failed"
    else:
        status = "nothing-to-do"
    summary = (
        f"Cheron20 init {status}: {bought} bought, {skipped} skipped, "
        f"{failed} failed. Balance {balance:.2f} -> "
        f"{balance_after if balance_after is not None else float('nan'):.2f} USD."
    )
    logger.info("cheron20 init done", status=status, bought=bought,
               skipped=skipped, failed=failed)
    await _notify(
        f"Cheron20 init: {status}",
        summary if not config.dry_run else summary + " (dry-run, nothing sent)",
        priority="high" if (failed and not config.dry_run) else "default",
        tags="warning" if (failed and not config.dry_run) else "chart_with_upwards_trend",
    )
    return {
        "status": status, "dry_run": config.dry_run,
        "balance_before": balance, "balance_after": balance_after,
        "lines": lines,
    }


@workflows.workflow.define(
    name="cheron20-init",
    workflow_display_name="Cheron20: initial 20-line buy",
    workflow_description=(
        "Buy the 20 equiponderated lines of the Sélection Chéron on the "
        "Cheron20 agent portfolio (virtual balance 10 000 USD, mirrored at "
        "10 % into the caller's real account). Idempotent: lines already "
        "open are skipped. dry_run defaults to True."
    ),
)
class Cheron20Init:
    @workflows.workflow.entrypoint
    async def run(self, config: Cheron20Config | None = None) -> Cheron20Result:
        config = config or Cheron20Config()
        res = await buy_lines(config)
        return Cheron20Result(**res)
