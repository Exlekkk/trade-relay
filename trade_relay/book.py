"""In-memory account book: snapshots + stream events -> trade cards.

State transitions (per symbol + position side):

* working entry, no position -> 开单 (or 已改价 after an entry-price change)
* unfilled entry canceled -> 已撤单
* position opened / entry filled -> 已开仓
* another same-side order trades and increases the position -> 已加仓
* reduce-only / close-position LIMIT (or algo TP) working -> 已挂平仓
* that close-limit price amended -> 已改平仓
* position size decreased but still open, no close limit -> 已减仓
* position back to flat -> 已平仓
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import Iterable, Optional

from trade_relay.models import (
    TERMINAL_ALGO_STATUSES,
    TERMINAL_ORDER_STATUSES,
    ZERO,
    CardChange,
    CardStatus,
    ChangeReason,
    CloseLedger,
    Position,
    TradeCardState,
    WorkingOrder,
    card_key,
    derive_trade_side,
)


OPEN_POSITION_STATUSES = frozenset(
    {
        CardStatus.FILLED,
        CardStatus.ADDED,
        CardStatus.REDUCED,
        CardStatus.CLOSE_WORKING,
        CardStatus.CLOSE_AMENDED,
    }
)


def _order_store_key(order: WorkingOrder) -> tuple[str, int, bool]:
    return (order.symbol, order.order_id, order.is_algo)


def _belongs(order: WorkingOrder, symbol: str, position_side: str) -> bool:
    return order.symbol == symbol and order.position_side == position_side


def _has_entry_execution(order: WorkingOrder) -> bool:
    return (order.is_entry() and order.order_id > 0
            and order.status in {"PARTIALLY_FILLED", "FILLED"}
            and ZERO < order.last_fill_qty <= order.filled_qty)


@dataclass
class _EntryMatch:
    """Join a trade and a size increase by transaction time, in either arrival order."""

    opener: int | None = None
    partial_adds: set[int] = field(default_factory=set)
    trades: dict[int, WorkingOrder] = field(default_factory=dict)
    growth: tuple[int, Decimal] | None = None

    def trade(self, order: WorkingOrder, timestamp: int) -> Decimal | None:
        if order.order_id == self.opener:
            return None
        if self.growth and self.growth[0] == timestamp:
            return self._match(order, self.growth[1])
        self.trades[timestamp] = order
        if len(self.trades) > 32:
            self.trades.pop(next(iter(self.trades)))
        return None

    def position(self, timestamp: int, delta: Decimal) -> Decimal | None:
        order = self.trades.get(timestamp)
        self.trades = {t: o for t, o in self.trades.items() if t > timestamp}
        self.growth = (timestamp, delta) if timestamp and delta > ZERO else None
        if order is not None and self.growth:
            return self._match(order, delta)
        return None

    def _match(self, order: WorkingOrder, delta: Decimal) -> Decimal | None:
        if order.order_id == self.opener or order.last_fill_qty > delta:
            return None
        # After a snapshot or a missed opening trade, a cumulative execution
        # larger than this increase could be the rest of the original entry.
        if (self.opener is None and order.filled_qty > delta
                and order.order_id not in self.partial_adds):
            return None
        self.growth = None
        if order.status == "PARTIALLY_FILLED":
            self.partial_adds.add(order.order_id)
        else:
            self.partial_adds.discard(order.order_id)
        return delta


class AccountBook:
    """Applies official USD-M snapshots and user-data events to card state."""

    def __init__(self) -> None:
        self.track_additions = True
        self.orders: dict[tuple[str, int, bool], WorkingOrder] = {}
        self.positions: dict[tuple[str, str], Position] = {}
        self._cards: dict[str, TradeCardState] = {}
        self._entry_fills: dict[str, WorkingOrder] = {}
        self._entry_matches: dict[str, _EntryMatch] = {}
        self._close_fills: dict[str, WorkingOrder] = {}
        self._realized_pnl: dict[str, Decimal] = {}
        # Total observed entries (including adds after reductions). This is a
        # lower bound after a restart, never the final accounting source.
        self._entry_volume: dict[str, Decimal] = {}
        self._opened_at: dict[str, int] = {}
        self._position_times: dict[str, int] = {}
        self._ended_at: dict[str, int] = {}
        # A bounded replay guard, including terminal orders that have left the book.
        self._order_events: OrderedDict[tuple[str, int, bool], tuple[int, Decimal, bool]] = OrderedDict()

    def known_keys(self) -> list[str]:
        return list(self._cards)

    def get_card(self, key: str) -> Optional[TradeCardState]:
        return self._cards.get(key)

    def record_settlement(self, original: TradeCardState, settled: TradeCardState) -> None:
        """Do not let a delayed reconciliation replace a reopened position."""
        if settled.ledger is None or settled.ledger.net is None:
            return
        current = self._cards.get(original.key)
        if (current and current.status == CardStatus.CLOSED and current.side == original.side
                and current.updated_event_time == original.updated_event_time):
            self._cards[original.key] = settled

    def latest_card(self) -> Optional[TradeCardState]:
        """Only live operations may be resent by /update."""
        return max(
            (c for c in self._cards.values() if c.status not in {CardStatus.CLOSED, CardStatus.CANCELED}),
            key=lambda c: (c.updated_event_time, c.opened_event_time, c.key),
            default=None,
        )

    def _fresh_order(self, order: WorkingOrder, event_time: int, terminal: bool, *, trade: bool = False) -> bool:
        ident = _order_store_key(order)
        old = self._order_events.get(ident)
        if old is not None:
            last_time, filled, done = old
            if done or (event_time and event_time < last_time):
                return False
            if order.filled_qty < filled and not terminal:
                return False
            if trade and filled and order.filled_qty == filled:
                return False
        self._order_events[ident] = (event_time, order.filled_qty, terminal)
        self._order_events.move_to_end(ident)
        if len(self._order_events) > 4096:
            self._order_events.popitem(last=False)
        return True

    def _clear_cycle(self, key: str) -> None:
        self._entry_volume.pop(key, None)
        self._entry_matches.pop(key, None)
        self._entry_fills.pop(key, None)
        self._close_fills.pop(key, None)
        self._realized_pnl.pop(key, None)
        self._opened_at.pop(key, None)
        self._cards.pop(key, None)

    def apply_snapshot(
        self,
        orders: Iterable[WorkingOrder],
        positions: Iterable[Position],
        event_time: int = 0,
    ) -> list[CardChange]:
        self.orders = {
            _order_store_key(o): o for o in orders
            if o.status not in TERMINAL_ORDER_STATUSES | TERMINAL_ALGO_STATUSES
        }
        self.positions = {(p.symbol, p.position_side): p for p in positions if p.is_open()}
        # REST is a baseline, never a list of pending close/cancel notifications.
        # Only keep fill time and partial PnL for a position that is still live.
        old_cards = self._cards
        self._cards = {}
        self._entry_fills.clear()
        self._entry_matches.clear()
        self._close_fills.clear()
        live_positions = {card_key(*k): p for k, p in self.positions.items()}
        keys = set(live_positions)
        keys.update(card_key(o.symbol, o.position_side) for o in self.orders.values()
                    if o.is_entry() and o.order_type != "MARKET")
        self.orders = {
            k: o for k, o in self.orders.items() if card_key(o.symbol, o.position_side) in keys
        }
        for key, previous in old_cards.items():
            pos = live_positions.get(key)
            if pos and previous.status in OPEN_POSITION_STATUSES and (
                previous.side == derive_trade_side(pos.amount, pos.position_side, None)
            ):
                self._cards[key] = previous
            elif key in keys and pos is None and previous.status in {CardStatus.PLANNED, CardStatus.AMENDED}:
                self._cards[key] = previous
            elif key not in keys and previous.updated_event_time:
                self._ended_at[key] = max(self._ended_at.get(key, 0), previous.updated_event_time)
        self._opened_at = {k: t for k, t in self._opened_at.items() if k in self._cards and k in live_positions}
        self._realized_pnl = {k: v for k, v in self._realized_pnl.items() if k in self._cards and k in live_positions}
        self._entry_volume = {
            k: max(abs(pos.amount), self._entry_volume.get(k, ZERO) if k in self._cards else ZERO)
            for k, pos in live_positions.items()
        }
        changes: list[CardChange] = []
        for key in sorted(keys):
            changes.extend(self._publish(key, ChangeReason.SNAPSHOT, event_time))
        return changes

    def apply_order_update(
        self,
        order: WorkingOrder,
        *,
        execution_type: str,
        event_time: int = 0,
    ) -> list[CardChange]:
        store_key = _order_store_key(order)
        previous_order = self.orders.get(store_key)
        key = card_key(order.symbol, order.position_side)
        terminal = order.status in TERMINAL_ORDER_STATUSES
        if event_time and event_time < self._ended_at.get(key, 0):
            return []
        exec_type = (execution_type or order.execution_type).upper()
        if not self._fresh_order(order, event_time, terminal, trade=exec_type == "TRADE"):
            return []
        is_fill = exec_type == "TRADE" or (order.status == "FILLED" and order.filled_qty > ZERO)
        if terminal and previous_order is None and not is_fill:
            return []
        # A market order is not a working entry. Wait for the fill.
        if not is_fill and order.order_type == "MARKET":
            return []
        previous = self._cards.get(key)
        active = previous is not None and previous.status in OPEN_POSITION_STATUSES
        if (is_fill and previous and previous.status == CardStatus.CLOSED
                and event_time and event_time == previous.updated_event_time
                and previous.filled_close is None and order.fill_price() > ZERO
                and (previous.side, order.side) in {("LONG", "SELL"), ("SHORT", "BUY")}):
            # The zero position arrived first. Only enrich this exact transaction
            # in place. It can never start a new trade or another close notice.
            pnl = previous.realized_pnl
            if order.realized_pnl is not None:
                pnl = (pnl or ZERO) + order.realized_pnl
            card = replace(previous, filled_close=order.fill_price(),
                           close_kind=order.exit_kind(), realized_pnl=pnl)
            self._cards[key] = card
            return [CardChange(key, ChangeReason.CLOSE_DETAILS, card, previous)]
        if is_fill and not active and (
            (event_time and event_time <= self._position_times.get(key, 0))
            or order.realized_pnl
            or (previous and previous.status == CardStatus.CLOSED and previous_order is None
                and (previous.side, order.side) in {("LONG", "SELL"), ("SHORT", "BUY")})
        ):
            # An opposite-side one-way close need not have reduceOnly set.
            # If it could also be a new trade, wait for the position event.
            self.orders.pop(store_key, None)
            return []
        reducing = is_fill and self._is_reducing_fill(order, exec_type)
        if reducing and not active:
            self.orders.pop(store_key, None)
            return []
        if not active and not order.is_entry() and (previous is None or previous.status in {
            CardStatus.CLOSED, CardStatus.CANCELED
        }):
            return []
        if order.is_entry() and previous and previous.status in {CardStatus.CLOSED, CardStatus.CANCELED}:
            self._clear_cycle(key)
        if reducing:
            self._accumulate_realized(key, order)
            # If the account was updated first, the current quantity is the
            # remainder. Comparing a fill to that remainder can invent a close.
            if not event_time or event_time > self._position_times.get(key, 0):
                self._close_fills[key] = order
        elif is_fill and order.is_entry() and (order.symbol, order.position_side) not in self.positions:
            # Bridge an initial order-first fill only. Never replace the total
            # position with a later add order's cumulative executed quantity.
            self._entry_fills[key] = order
            self._remember_opened_at(key, event_time)
        if terminal:
            self.orders.pop(store_key, None)
        else:
            self.orders[store_key] = order

        match = self._entry_matches.get(key)
        if match and terminal and not is_fill:
            match.partial_adds.discard(order.order_id)
        if not reducing and exec_type == "TRADE" and event_time > 0 and _has_entry_execution(order):
            match = self._entry_matches.setdefault(key, _EntryMatch())
            pos = self.positions.get((order.symbol, order.position_side))
            if pos is None or event_time == self._opened_at.get(key):
                if match.opener is None:
                    match.opener = order.order_id
            elif (self.track_additions and event_time >= self._position_times.get(key, 0)
                  and (pos.amount > ZERO) == (order.side == "BUY")):
                delta = match.trade(order, event_time)
                if delta is not None:
                    return self._publish(key, ChangeReason.ADDED, event_time, delta)

        reason = self._reason_for_order(order, execution_type, previous_order)
        return self._publish(key, reason, event_time)

    def awaiting_add(self, order: WorkingOrder, event_time: int) -> Position | None:
        """Only a same-direction fill newer than the last position may need REST."""
        key = card_key(order.symbol, order.position_side)
        if not _has_entry_execution(order) or event_time <= self._position_times.get(key, 0):
            return None
        pos = self.positions.get((order.symbol, order.position_side))
        if pos is not None and (pos.amount > ZERO) == (order.side == "BUY"):
            return pos
        return None

    def apply_algo_update(
        self,
        order: WorkingOrder,
        *,
        event_time: int = 0,
    ) -> list[CardChange]:
        store_key = _order_store_key(order)
        previous_order = self.orders.get(store_key)
        terminal = order.status in TERMINAL_ALGO_STATUSES
        key = card_key(order.symbol, order.position_side)
        if event_time and event_time < self._ended_at.get(key, 0):
            return []
        if not self._fresh_order(order, event_time, terminal):
            return []
        if terminal and previous_order is None:
            return []
        if key not in self._cards or self._cards[key].status in {CardStatus.CLOSED, CardStatus.CANCELED}:
            self.orders.pop(store_key, None)
            return []
        if terminal:
            self.orders.pop(store_key, None)
        else:
            self.orders[store_key] = order
        if order.is_close_exit() or order.is_take_profit():
            reason = self._reason_for_close(order, previous_order, execution_type=order.execution_type)
        else:
            reason = ChangeReason.TP_SL
        return self._publish(key, reason, event_time)

    def apply_position(
        self,
        position: Position,
        *,
        event_time: int = 0,
    ) -> list[CardChange]:
        key_tuple = (position.symbol, position.position_side)
        previous = self.positions.get(key_tuple)
        key = card_key(position.symbol, position.position_side)
        prev_card = self._cards.get(key)
        if event_time:
            if event_time < self._position_times.get(key, 0) or event_time < self._ended_at.get(key, 0):
                return []
            if (position.is_open() and event_time == self._ended_at.get(key)
                    and prev_card and prev_card.status == CardStatus.CLOSED
                    and prev_card.side == derive_trade_side(position.amount, position.position_side, None)):
                return []
            self._position_times[key] = event_time

        if not position.is_open():
            if previous is None and key not in self._entry_fills:
                return []
            self.positions.pop(key_tuple, None)
            self._entry_fills.pop(key, None)
            return self._publish(key, ChangeReason.CLOSED, event_time)

        if previous and (position.amount, position.entry_price) == (previous.amount, previous.entry_price):
            return []
        reversal = previous is not None and previous.amount * position.amount < ZERO
        if reversal or (prev_card and prev_card.status in {CardStatus.CLOSED, CardStatus.CANCELED}):
            self._clear_cycle(key)
            previous = None
        self.positions[key_tuple] = position
        delta = abs(position.amount) - abs(previous.amount) if previous else ZERO
        if previous is None:
            self._entry_volume[key] = abs(position.amount)
        else:
            self._entry_volume[key] = self._entry_volume.get(key, abs(previous.amount)) + max(ZERO, delta)
        self._entry_fills.pop(key, None)
        self._close_fills.pop(key, None)
        match = self._entry_matches.setdefault(key, _EntryMatch())
        added = match.position(event_time, delta if self.track_additions else ZERO)
        if previous is None:
            self._remember_opened_at(key, event_time)
            reason = ChangeReason.FILL
        elif added is not None:
            return self._publish(key, ChangeReason.ADDED, event_time, added)
        elif delta < ZERO:
            reason = ChangeReason.FILL
        else:
            reason = ChangeReason.POSITION
        return self._publish(key, reason, event_time)

    def _remember_opened_at(self, key: str, event_time: int) -> None:
        """Record the first entry-fill time of the current cycle."""
        if event_time <= 0 or key in self._opened_at:
            return
        self._opened_at[key] = event_time

    def _accumulate_realized(self, key: str, order: WorkingOrder) -> None:
        if order.realized_pnl is None:
            return
        self._realized_pnl[key] = self._realized_pnl.get(key, ZERO) + order.realized_pnl

    def _is_reducing_fill(self, order: WorkingOrder, execution_type: str) -> bool:
        exec_type = (execution_type or order.execution_type or "").upper()
        has_fill = exec_type == "TRADE" or order.filled_qty > ZERO or order.fill_price() > ZERO
        if not has_fill:
            return False
        if order.is_exit_fill():
            return True
        position = self.positions.get((order.symbol, order.position_side))
        if position is None or not position.is_open():
            return False
        if position.amount > 0 and order.side == "SELL":
            return True
        if position.amount < 0 and order.side == "BUY":
            return True
        return False

    def _reason_for_close(
        self,
        order: WorkingOrder,
        previous: Optional[WorkingOrder],
        *,
        execution_type: str = "",
    ) -> ChangeReason:
        exec_type = (execution_type or order.execution_type or "").upper()
        if exec_type == "TRADE" or order.filled_qty > ZERO or order.fill_price() > ZERO:
            if order.status in {"FILLED", "PARTIALLY_FILLED"} or exec_type == "TRADE":
                return ChangeReason.CLOSE_FILL
        if exec_type in {"CANCELED", "CANCELLED", "EXPIRED", "EXPIRED_IN_MATCH"}:
            return ChangeReason.CLOSE_CANCELED
        if exec_type == "AMENDMENT":
            return ChangeReason.CLOSE_AMENDED
        if previous is not None and previous.close_display_price() != order.close_display_price():
            return ChangeReason.CLOSE_AMENDED
        if exec_type in {"NEW", "", "NEW_ALGO"} or previous is None:
            return ChangeReason.CLOSE_NEW
        return ChangeReason.CLOSE_NEW

    def _reason_for_order(
        self,
        order: WorkingOrder,
        execution_type: str,
        previous: Optional[WorkingOrder],
    ) -> ChangeReason:
        exec_type = (execution_type or order.execution_type or "").upper()
        if order.is_stop_loss() and not (
            exec_type == "TRADE" or order.filled_qty > ZERO or order.fill_price() > ZERO
        ):
            return ChangeReason.TP_SL
        if order.is_close_exit() or (
            (order.reduce_only or order.close_position or order.is_take_profit() or order.is_stop_loss())
            and not order.is_entry()
        ):
            return self._reason_for_close(order, previous, execution_type=exec_type)
        if exec_type == "TRADE" or order.filled_qty > ZERO:
            return ChangeReason.FILL
        if exec_type in {"CANCELED", "CANCELLED", "EXPIRED", "EXPIRED_IN_MATCH"}:
            return ChangeReason.ENTRY_CANCELED
        if exec_type == "AMENDMENT":
            return ChangeReason.ENTRY_AMENDED
        if (
            previous is not None
            and previous.is_entry()
            and order.is_entry()
            and previous.price != order.price
        ):
            return ChangeReason.ENTRY_AMENDED
        if exec_type in {"NEW", ""} and order.is_entry():
            return ChangeReason.ENTRY_NEW
        if order.is_entry():
            return ChangeReason.ENTRY_NEW
        return ChangeReason.POSITION

    def _publish(
        self, key: str, reason: ChangeReason, event_time: int, added: Decimal | None = None,
    ) -> list[CardChange]:
        previous = self._cards.get(key)
        card = self._build_card(key, event_time=event_time)
        if card is None:
            return []
        if reason == ChangeReason.ADDED and added is not None and card.status in OPEN_POSITION_STATUSES:
            card = replace(card, status=CardStatus.ADDED, added_quantity=added)
        if previous and replace(card, updated_event_time=previous.updated_event_time) == previous:
            return []
        if card.status in {CardStatus.CLOSED, CardStatus.CANCELED}:
            if not previous or previous.status in {CardStatus.CLOSED, CardStatus.CANCELED}:
                return []
            self._ended_at[key] = event_time
            self.positions.pop((card.symbol, card.position_side), None)
            self._clear_cycle(key)
            self.orders = {k: o for k, o in self.orders.items() if not _belongs(o, card.symbol, card.position_side)}
        self._cards[key] = card
        return [CardChange(key=key, reason=reason, card=card, previous=previous)]

    def _select_close(self, orders: list[WorkingOrder]) -> Optional[WorkingOrder]:
        closes = [o for o in orders if o.is_close_exit()]
        if not closes:
            return None

        def _rank(order: WorkingOrder) -> tuple[int, int]:
            is_limit = order.order_type in {"LIMIT", "LIMIT_MAKER"} and not order.is_algo
            return (0 if is_limit else 1, -order.order_id)

        closes.sort(key=_rank)
        return closes[0]

    def _build_card(self, key: str, event_time: int = 0) -> Optional[TradeCardState]:
        symbol, _, position_side = key.partition(":")
        if not symbol or not position_side:
            return None

        position = self.positions.get((symbol, position_side))
        orders = [o for o in self.orders.values() if _belongs(o, symbol, position_side)]
        entries = [o for o in orders if o.is_entry()]
        close_order = self._select_close(orders)
        sls = [o for o in orders if o.is_stop_loss()]

        previous = self._cards.get(key)
        entry_side = entries[0].side if entries else None
        amount = position.amount if position is not None else ZERO
        side = derive_trade_side(
            amount if amount != 0 else None,
            position_side,
            entry_side or (previous.side if previous and previous.side in {"LONG", "SHORT"} else None),
        )

        has_position = position is not None and position.is_open()
        if not has_position and not entries and previous is not None:
            side = previous.side

        planned_entry = entries[0].display_price if entries else None
        if planned_entry == ZERO:
            planned_entry = None
        if planned_entry is None and previous is not None and previous.status in {
            CardStatus.PLANNED,
            CardStatus.AMENDED,
            CardStatus.CANCELED,
        }:
            planned_entry = previous.planned_entry

        previous_planned_entry = None
        if previous is not None and planned_entry is not None and previous.planned_entry is not None:
            if previous.planned_entry != planned_entry:
                if previous.status == CardStatus.AMENDED and previous.previous_planned_entry is not None:
                    previous_planned_entry = previous.previous_planned_entry
                else:
                    previous_planned_entry = previous.planned_entry
            elif previous.status == CardStatus.AMENDED:
                previous_planned_entry = previous.previous_planned_entry

        fill = self._entry_fills.get(key)
        close_fill = self._close_fills.get(key)
        filled_entry = None
        quantity: Optional[Decimal] = None
        notional: Optional[Decimal] = None
        if position is not None and position.is_open():
            filled_entry = position.entry_price if position.entry_price else None
            quantity = abs(position.amount)
            notional = abs(position.notional) if position.notional else None
            if (notional is None or notional == 0) and filled_entry and quantity:
                notional = filled_entry * quantity
        elif fill is not None and (fill.average_price > ZERO or fill.filled_qty > ZERO):
            filled_entry = fill.average_price if fill.average_price > ZERO else fill.price
            quantity = fill.filled_qty if fill.filled_qty > ZERO else fill.quantity
            if filled_entry and quantity:
                notional = filled_entry * quantity
        elif previous is not None and previous.filled_entry is not None:
            filled_entry = previous.filled_entry
            quantity = previous.quantity
            notional = previous.notional
        elif entries:
            quantity = abs(entries[0].quantity - entries[0].filled_qty) or entries[0].quantity
            if planned_entry and quantity:
                notional = planned_entry * quantity

        stop_loss = sls[0].protective_price if sls and sls[0].protective_price != 0 else None
        working_close = None
        if close_order is not None:
            price = close_order.close_display_price()
            if price != 0:
                working_close = price
        take_profit = working_close

        previous_close = None
        if previous is not None and working_close is not None and previous.working_close is not None:
            if previous.working_close != working_close:
                if previous.status == CardStatus.CLOSE_AMENDED and previous.previous_close is not None:
                    previous_close = previous.previous_close
                else:
                    previous_close = previous.working_close
            elif previous.status == CardStatus.CLOSE_AMENDED:
                previous_close = previous.previous_close

        filled_close = None
        close_kind = None
        if close_fill is not None:
            price = close_fill.fill_price()
            if price > 0:
                filled_close = price
            close_kind = close_fill.exit_kind()
        elif previous is not None and previous.filled_close is not None:
            filled_close = previous.filled_close
            close_kind = previous.close_kind

        if key in self._realized_pnl:
            realized_pnl = self._realized_pnl[key]
        elif previous is not None and previous.realized_pnl is not None:
            realized_pnl = previous.realized_pnl
        else:
            realized_pnl = None

        pending_fill = fill is not None and (fill.average_price > ZERO or fill.filled_qty > ZERO)
        pending_full_close = False
        if close_fill is not None:
            qty_covers_position = (
                (close_fill.last_fill_qty or close_fill.filled_qty) >= abs(amount) if has_position else False
            )
            pending_full_close = close_fill.status == "FILLED" and (
                close_fill.close_position or qty_covers_position or not has_position
            )
        status = self._resolve_status(
            previous=previous,
            has_position=has_position,
            current_amount=abs(amount),
            has_entry=bool(entries),
            planned_entry=planned_entry,
            pending_fill=pending_fill,
            has_close=working_close is not None,
            working_close=working_close,
            pending_full_close=pending_full_close,
        )

        if not has_position and not pending_fill and previous and previous.status in OPEN_POSITION_STATUSES:
            status = CardStatus.CLOSED
        if status == CardStatus.CLOSED and previous:
            filled_entry = previous.filled_entry
            quantity = self._entry_volume.get(key, previous.quantity)
            notional = filled_entry * quantity if filled_entry and quantity else None
            side = previous.side
            stop_loss = take_profit = None

        has_anything = (
            has_position
            or bool(orders)
            or pending_fill
            or (close_fill is not None)
            or (previous is not None and status in {CardStatus.CLOSED, CardStatus.CANCELED})
        )
        if not has_anything:
            return previous

        pre_fill = status in {CardStatus.PLANNED, CardStatus.AMENDED, CardStatus.CANCELED}
        return TradeCardState(
            key=key,
            symbol=symbol,
            position_side=position_side,
            side=side,
            status=status,
            planned_entry=planned_entry if status in {CardStatus.PLANNED, CardStatus.AMENDED, CardStatus.CANCELED} else None,
            previous_planned_entry=previous_planned_entry if status == CardStatus.AMENDED else None,
            filled_entry=None if pre_fill else filled_entry,
            quantity=quantity,
            notional=notional,
            stop_loss=None if pre_fill else stop_loss,
            take_profit=None if pre_fill else take_profit,
            working_close=None if pre_fill or status == CardStatus.CLOSED else working_close,
            previous_close=previous_close if status == CardStatus.CLOSE_AMENDED else None,
            filled_close=filled_close if status == CardStatus.CLOSED else None,
            close_kind=close_kind if status == CardStatus.CLOSED else None,
            realized_pnl=realized_pnl if status == CardStatus.CLOSED else None,
            updated_event_time=event_time or (previous.updated_event_time if previous else 0),
            opened_event_time=self._opened_at.get(key, 0),
            added_quantity=previous.added_quantity if previous and status == CardStatus.ADDED else None,
            ledger=CloseLedger() if status == CardStatus.CLOSED else None,
            close_order_id=close_fill.order_id if pending_full_close and close_fill else None,
        )

    def _resolve_status(
        self,
        *,
        previous: Optional[TradeCardState],
        has_position: bool,
        current_amount: Decimal,
        has_entry: bool,
        planned_entry: Optional[Decimal],
        pending_fill: bool = False,
        has_close: bool = False,
        working_close: Optional[Decimal] = None,
        pending_full_close: bool = False,
    ) -> CardStatus:
        prev_qty = previous.quantity if previous and previous.quantity is not None else ZERO
        prev_status = previous.status if previous else None

        if pending_full_close:
            return CardStatus.CLOSED

        if has_position or pending_fill:
            if (prev_status == CardStatus.ADDED and current_amount == prev_qty
                    and previous is not None and previous.working_close == working_close):
                return CardStatus.ADDED
            if has_close:
                if prev_status == CardStatus.CLOSE_AMENDED:
                    return CardStatus.CLOSE_AMENDED
                if (
                    previous is not None
                    and previous.working_close is not None
                    and working_close is not None
                    and previous.working_close != working_close
                ):
                    return CardStatus.CLOSE_AMENDED
                return CardStatus.CLOSE_WORKING
            if (
                prev_status in OPEN_POSITION_STATUSES
                and prev_qty > 0
                and current_amount < prev_qty
                and has_position
            ):
                return CardStatus.REDUCED
            if prev_status == CardStatus.REDUCED and has_position and current_amount == prev_qty:
                return CardStatus.REDUCED
            return CardStatus.FILLED

        if has_entry:
            if prev_status in {CardStatus.AMENDED, CardStatus.PLANNED} and (
                previous is not None
                and previous.planned_entry is not None
                and planned_entry is not None
                and previous.planned_entry != planned_entry
            ):
                return CardStatus.AMENDED
            if prev_status == CardStatus.AMENDED:
                return CardStatus.AMENDED
            return CardStatus.PLANNED

        if prev_status in {CardStatus.PLANNED, CardStatus.AMENDED, CardStatus.CANCELED}:
            return CardStatus.CANCELED
        return CardStatus.CLOSED
