"""Reconstruct a single USDT position from read-only Binance history.

Stream events trigger the close. Only a balanced, time-matched set of account
trades can settle it. No order totals, last remaining size or fee estimates.
"""
from __future__ import annotations

import time
from dataclasses import replace
from decimal import Decimal
from typing import Any

from trade_relay.binance_watch import BinanceReadClient
from trade_relay.models import ZERO, CloseLedger, TradeCardState

Row = dict[str, Any]
# A position update can follow the last execution by a few milliseconds.
# A manual audit can also specify the displayed time rounded to seconds.
SKEW_MS = 2_000


class IncompleteClose(ValueError):
    """Missing or ambiguous data. Leave the card pending rather than guessing."""


def number(row: Row, field: str) -> Decimal:
    value = Decimal(str(row[field]))
    if not value.is_finite():
        raise IncompleteClose("Non-finite amount")
    return value


def _unique(rows: list[Row], symbol: str, id_field: str) -> list[Row]:
    unique = {}
    for row in rows:
        if row["symbol"] != symbol:
            continue
        key = (row.get("incomeType"), int(row[id_field]))
        if key in unique and unique[key] != row:
            raise IncompleteClose("Conflicting history rows")
        unique[key] = row
    return sorted(unique.values(), key=lambda r: (int(r["time"]), int(r[id_field])))


def _cycle(card: TradeCardState, trades: list[Row]) -> list[Row]:
    """Walk backwards from the close to the preceding flat position."""
    entry = "BUY" if card.side == "LONG" else "SELL"
    exit_side = "SELL" if entry == "BUY" else "BUY"
    rows = [r for r in trades if r["positionSide"] == card.position_side]
    ends = [i for i, r in enumerate(rows)
            if r["side"] == exit_side
            and abs(int(r["time"]) - card.updated_event_time) <= SKEW_MS
            and (card.close_order_id is None or int(r["orderId"]) == card.close_order_id)]
    if not ends:
        raise IncompleteClose("No matching close")
    # Prefer the exchange transaction time. Never expand a match into a
    # subsequently reopened trade, even if it is on the same side.
    end = min(reversed(ends), key=lambda i: abs(int(rows[i]["time"]) - card.updated_event_time))
    balance = closed = ZERO
    for i in range(end, -1, -1):
        row = rows[i]
        qty = number(row, "qty")
        if qty <= ZERO or number(row, "price") <= ZERO or row["side"] not in {entry, exit_side}:
            raise IncompleteClose("Invalid trade")
        if row["side"] == exit_side:
            balance += qty
            closed += qty
        else:
            if number(row, "realizedPnl") != ZERO:
                raise IncompleteClose("Reversal needs separate accounting")
            balance -= qty
        if balance < ZERO:
            raise IncompleteClose("Missing exit or one-way reversal")
        if balance == ZERO:
            if card.opened_event_time and abs(int(row["time"]) - card.opened_event_time) > SKEW_MS:
                raise IncompleteClose("Opening time mismatch")
            if closed < (card.quantity or ZERO):
                raise IncompleteClose("Closed size is less than observed entries")
            return rows[i:end + 1]
    raise IncompleteClose("Missing opening fills")


def _average(rows: list[Row], volume: Decimal) -> Decimal:
    total = sum(number(r, "price") * number(r, "qty") for r in rows)
    return (total / volume).quantize(Decimal("0.00000001"))


async def _other_leg_at_funding(
    client: BinanceReadClient, card: TradeCardState, trades: list[Row], through: int, times: list[int],
) -> bool:
    """Symbol-level funding cannot be allocated between simultaneous hedge legs."""
    other = "SHORT" if card.position_side == "LONG" else "LONG"
    positions = await client.position_risk()
    amount = sum((abs(p.amount) for p in positions
                  if (p.symbol, p.position_side) == (card.symbol, other)), ZERO)
    now = int(time.time() * 1000)
    if now > through:
        trades = trades + await client.account_trades(card.symbol, through + 1, now)
    other_trades = [r for r in _unique(trades, card.symbol, "id") if r["positionSide"] == other]
    entry = "SELL" if other == "SHORT" else "BUY"
    for ts in sorted(times, reverse=True):
        while other_trades and int(other_trades[-1]["time"]) >= ts:
            row = other_trades.pop()
            if int(row["time"]) == ts:
                return True
            amount += number(row, "qty") * (-1 if row["side"] == entry else 1)
        if amount != ZERO:
            return True
    return False


async def reconcile_close(client: BinanceReadClient, card: TradeCardState) -> TradeCardState:
    """Return a new card without mutating the live book or Telegram pointers."""
    if card.updated_event_time <= 0 or not card.symbol.endswith("USDT"):
        raise IncompleteClose("Expected a timestamped USDT close")
    start = (card.opened_event_time - SKEW_MS if card.opened_event_time
             else card.updated_event_time - 7 * 86_400_000 + SKEW_MS + 1)
    end = min(int(time.time() * 1000), card.updated_event_time + SKEW_MS)
    trades = _unique(await client.account_trades(card.symbol, max(0, start), end), card.symbol, "id")
    if card.position_side == "AUTO":  # Read-only audit, infer one-way vs hedge mode.
        modes = {r["positionSide"] for r in trades if r["positionSide"] in ("BOTH", card.side)
                 and abs(int(r["time"]) - card.updated_event_time) <= SKEW_MS}
        if len(modes) != 1:
            raise IncompleteClose("Ambiguous position mode")
        card = replace(card, position_side=modes.pop())
    rows = _cycle(card, trades)
    entry_side = "BUY" if card.side == "LONG" else "SELL"
    entries = [r for r in rows if r["side"] == entry_side]
    exits = [r for r in rows if r["side"] != entry_side]
    opened, closed = int(rows[0]["time"]), int(rows[-1]["time"])
    volume = sum((number(r, "qty") for r in exits), ZERO)
    gross = sum((number(r, "realizedPnl") for r in exits), ZERO)
    commission = ZERO
    for r in rows:
        fee = number(r, "commission")
        if fee and r.get("commissionAsset") != "USDT":
            commission = None  # e.g. BNB cannot be subtracted as USDT.
            break
        commission += fee
    ledger = CloseLedger(gross=gross, commission=commission)
    average = _average(entries, volume)
    result = replace(
        card, quantity=volume, filled_entry=average, filled_close=_average(exits, volume),
        opened_event_time=opened, updated_event_time=closed, notional=average * volume,
        close_kind=card.close_kind if len({r["orderId"] for r in exits}) == 1 else None,
        realized_pnl=None, ledger=ledger,
    )
    if commission is None:
        return result
    # userTrades already includes commission and realized PnL in separate fields.
    # Selecting just the two adjustments avoids double counting income rows.
    income = await client.income_history(card.symbol, opened, end)
    # An empty/lagging income feed is not proof of zero funding. Wait until
    # the exchange has booked the last fill. Use these rows as a watermark,
    # never as a second source of commissions or realized PnL.
    last = exits[-1]
    expected_record = number(last, "commission") or number(last, "realizedPnl")
    booked = any(
        r.get("symbol") == card.symbol and r.get("incomeType") in {"COMMISSION", "REALIZED_PNL"}
        and (str(r.get("tradeId")) == str(last["id"])
             or (not r.get("tradeId") and int(r["time"]) == closed))
        for r in income
    )
    if expected_record and not booked:
        return result
    if any(r.get("incomeType") in {"FUNDING_FEE", "INSURANCE_CLEAR"} and not r.get("symbol")
           for r in income):
        return result
    adjustments = _unique([r for r in income if r["incomeType"] in {"FUNDING_FEE", "INSURANCE_CLEAR"}
                           and opened <= int(r["time"]) <= closed], card.symbol, "tranId")
    funding = clearing = ZERO
    funding_times = []
    for row in adjustments:
        if row["asset"] != "USDT":
            return result
        if row["incomeType"] == "FUNDING_FEE":
            funding += number(row, "income")
            funding_times.append(int(row["time"]))
        elif row.get("tradeId") and str(row["tradeId"]) in {str(r["id"]) for r in exits}:
            clearing += number(row, "income")
        else:
            return result  # No proof this liquidation belongs to our trade.
    if funding_times and card.position_side != "BOTH":
        if await _other_leg_at_funding(client, card, trades, end, funding_times):
            return result
    ledger = replace(ledger, funding=funding, clearing=clearing)
    return replace(result, ledger=ledger, realized_pnl=ledger.net)
