"""Render a compact Chinese Telegram trade card (HTML parse mode)."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from html import escape
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from trade_relay.models import ZERO, CardStatus, TradeCardState, format_decimal

STATUS_LABELS = {
    CardStatus.PLANNED: "开单",
    CardStatus.FILLED: "已开仓",
    CardStatus.AMENDED: "已改价",
    CardStatus.CLOSE_WORKING: "已挂平仓",
    CardStatus.CLOSE_AMENDED: "已改平仓",
    CardStatus.REDUCED: "已减仓",
    CardStatus.ADDED: "已加仓",
    CardStatus.CLOSED: "已平仓",
    CardStatus.CANCELED: "已撤单",
}

STATUS_EMOJI = {
    CardStatus.PLANNED: "📌",
    CardStatus.AMENDED: "📌",
    CardStatus.CANCELED: "❌",
    CardStatus.FILLED: "✅",
    CardStatus.CLOSE_WORKING: "🎯",
    CardStatus.CLOSE_AMENDED: "🎯",
    CardStatus.REDUCED: "✂️",
    CardStatus.ADDED: "➕",
}

SIDE_LABELS = {
    "LONG": "做多",
    "SHORT": "做空",
    "BUY": "做多",
    "SELL": "做空",
}

CLOSE_KIND_LABELS = {
    "limit": "限价",
    "market": "市价",
}

_USDT_QUANTUM = Decimal("0.01")


def _tz(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        return ZoneInfo("Asia/Shanghai")


def _when(timestamp: int, tz_name: str) -> str:
    tz = _tz(tz_name)
    if timestamp > 0:
        # Binance event times are milliseconds since epoch.
        ts = timestamp / 1000
        dt = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(tz)
    else:
        dt = datetime.now(tz)
    return dt.strftime("%m-%d %H:%M")


def _pad_label(label: str) -> str:
    """Pad so prices line up, counting CJK characters as width 2."""
    width = sum(2 if ord(ch) > 127 else 1 for ch in label)
    return label + " " * max(1, 10 - width)


def _line(label: str, value: str) -> str:
    return f"{_pad_label(label)}{value}"


def fallback_realized_pnl(
    side: str,
    entry: Decimal | None,
    close: Decimal | None,
    quantity: Decimal | None,
) -> Decimal | None:
    """USD-M linear PnL when the stream did not provide realized profit."""
    if entry is None or close is None or quantity is None or quantity == ZERO:
        return None
    if side in {"SHORT", "SELL"}:
        return (entry - close) * quantity
    return (close - entry) * quantity


def display_realized_pnl(card: TradeCardState) -> Decimal | None:
    """A live close must never fall back to partial stream PnL or a price estimate."""
    if card.status != CardStatus.CLOSED:
        return None
    if card.ledger is not None:
        return card.ledger.net
    if card.realized_pnl is not None:
        return card.realized_pnl
    return fallback_realized_pnl(card.side, card.filled_entry, card.filled_close, card.quantity)


def format_realized_pnl(amount: Decimal) -> str:
    quantized = amount.quantize(_USDT_QUANTUM, rounding=ROUND_HALF_UP)
    sign = "+" if quantized >= 0 else ""
    return f"{sign}{format(quantized, 'f')} USDT"


def format_hold_duration(opened_ms: int, closed_ms: int) -> str | None:
    """Format first-fill to full-close duration; None if timestamps are missing."""
    if opened_ms <= 0 or closed_ms <= 0 or closed_ms < opened_ms:
        return None
    total_minutes = (closed_ms - opened_ms) // 60_000
    if total_minutes < 1:
        return "不足1分"
    days, rem = divmod(total_minutes, 24 * 60)
    hours, minutes = divmod(rem, 60)
    parts: list[str] = []
    if days:
        parts.append(f"{days}天")
    if hours:
        parts.append(f"{hours}小时")
    if minutes:
        parts.append(f"{minutes}分")
    return "".join(parts) or None


_QUOTE_SUFFIXES = ("USDT", "USDC", "BUSD", "BFUSD", "TUSD", "USD")

# Typical USD-M quantity decimals. Unknown bases are capped at 8, then trailing zeros are stripped.
_QTY_DECIMALS = {
    "BTC": 3,
    "ETH": 3,
    "BNB": 2,
    "SOL": 2,
    "XRP": 1,
    "DOGE": 0,
}


def base_asset(symbol: str) -> str:
    """Quote-suffixed USD-M symbol -> base asset (BTCUSDT -> BTC)."""
    raw = (symbol or "").upper()
    for quote in _QUOTE_SUFFIXES:
        if raw.endswith(quote) and len(raw) > len(quote):
            return raw[: -len(quote)]
    return raw


def _entry_price(card: TradeCardState) -> str:
    if base_asset(card.symbol) == "BTC" and card.filled_entry is not None:
        return format(card.filled_entry.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "f")
    return format_decimal(card.filled_entry)


def format_open_qty(quantity: Decimal | None, symbol: str) -> str | None:
    """Format coin quantity with a base-asset unit; None if quantity is missing."""
    if quantity is None:
        return None
    base = base_asset(symbol)
    decimals = _QTY_DECIMALS.get(base)
    quantum = Decimal("1e-8") if decimals is None else Decimal("1").scaleb(-decimals)
    value = quantity.quantize(quantum, rounding=ROUND_HALF_UP)
    return f"{format_decimal(value)} {base}"


def _closed_emoji(amount: Decimal | None) -> str:
    if amount is None or amount == ZERO:
        return "➖"
    return "📈" if amount > 0 else "📉"


def _status_emoji(card: TradeCardState, closed_pnl: Decimal | None) -> str:
    if card.status == CardStatus.CLOSED:
        return _closed_emoji(closed_pnl)
    return STATUS_EMOJI.get(card.status, "")


def _closed_notice_emoji(amount: Decimal | None) -> str:
    """Brighter close-notice marks: green / red / white circle."""
    if amount is None or amount == ZERO:
        return "⚪"
    return "🟢" if amount > 0 else "🔴"


# Fixed type tags, not per-trade numbers. Main card is always alpha;
# the close-notice message is always beta.
MAIN_CARD_TAG = "α"
CLOSE_NOTICE_TAG = "β"

# Telegram HTML has no text-align, and padding out to the bubble edge
# wraps the tag onto the next line (left-aligned) on typical phones.
# Three ideographic spaces keep a clear gap from the title without wrapping.
TAG_GAP = "　" * 3


def title_with_tag(title: str, tag: str) -> str:
    """Put the type tag on the same line as the title, after a moderate gap."""
    return f"{title}{TAG_GAP}{escape(tag)}"


def render_card(
    card: TradeCardState,
    *,
    show_size: bool = False,
    show_notional: bool = False,
    display_tz: str = "Asia/Shanghai",
    closed_notice: bool = False,
) -> str:
    """Return Telegram HTML for one live trade card."""
    side = SIDE_LABELS.get(card.side, card.side)
    status = STATUS_LABELS.get(card.status, card.status.value)
    symbol = escape(card.symbol)
    closed_pnl = display_realized_pnl(card)
    if closed_notice:
        emoji = _closed_notice_emoji(closed_pnl)
        tag = CLOSE_NOTICE_TAG
    else:
        emoji = _status_emoji(card, closed_pnl)
        tag = MAIN_CARD_TAG
    title = f"{symbol}  {escape(side)} · {escape(status)}"
    if emoji:
        title = f"{emoji} {title}"
    lines = [
        title_with_tag(title, tag),
        "",
    ]

    open_statuses = {
        CardStatus.FILLED,
        CardStatus.ADDED,
        CardStatus.REDUCED,
        CardStatus.CLOSE_WORKING,
        CardStatus.CLOSE_AMENDED,
        CardStatus.CLOSED,
    }
    if card.status in open_statuses:
        if card.filled_entry is not None:
            lines.append(escape(_line("开仓均价", _entry_price(card))))
        elif card.planned_entry is not None:
            lines.append(escape(_line("挂单开仓", format_decimal(card.planned_entry))))
    else:
        if card.planned_entry is not None:
            lines.append(escape(_line("挂单开仓", format_decimal(card.planned_entry))))
        elif card.filled_entry is not None:
            lines.append(escape(_line("开仓均价", _entry_price(card))))
        if card.status == CardStatus.AMENDED and card.previous_planned_entry is not None:
            lines.append(escape(_line("改前", format_decimal(card.previous_planned_entry))))

    if card.status in {CardStatus.CLOSE_WORKING, CardStatus.CLOSE_AMENDED, CardStatus.REDUCED, CardStatus.ADDED}:
        if card.working_close is not None:
            price = format_decimal(card.working_close)
            lines.append(escape(_line("平仓挂单", price)))
        if card.status == CardStatus.CLOSE_AMENDED and card.previous_close is not None:
            lines.append(escape(_line("改前", format_decimal(card.previous_close))))

    trades_pending = card.ledger is not None and card.ledger.gross is None
    if card.status == CardStatus.CLOSED and card.filled_close is not None and not trades_pending:
        price = format_decimal(card.filled_close)
        kind = CLOSE_KIND_LABELS.get(card.close_kind or "", "")
        value = f"{price}（{kind}）" if kind else price
        lines.append(escape(_line("平仓均价" if card.ledger else "平仓价", value)))

    # After price lines, before 收益 / 持仓时间 / update. Coin qty, not USDT notional.
    qty_text = format_open_qty(card.quantity, card.symbol)
    history = card.additions
    if qty_text and not trades_pending:
        label = "当前持仓" if history.count or card.status == CardStatus.ADDED else "开仓量"
        lines.append(escape(_line("累计平仓" if card.ledger else label, qty_text)))

    # α keeps the history even when the status changes. β stays a close summary.
    if history.count and not closed_notice:
        if history.count > 1:
            total = format_open_qty(history.total, card.symbol)
            suffix = f"（{history.count}次）"
            if history.count > len(history.recent):
                suffix = f"（{history.count}次，仅列最近{len(history.recent)}次）"
            lines.append(escape(_line("累计加仓", f"+{total}{suffix}")))
        for timestamp, amount in history.recent:
            when = _when(timestamp, display_tz) if timestamp else ""
            label = "加仓  " if history.count == 1 else ""
            lines.append(escape(f"{label}{when}  +{format_open_qty(amount, card.symbol)}"))

    if card.ledger is not None:
        if closed_pnl is None and card.ledger.gross is not None:
            lines.append(escape(_line("毛盈亏", format_realized_pnl(card.ledger.gross))))
        lines.append(escape(_line("净盈亏", format_realized_pnl(closed_pnl) if closed_pnl is not None else "待核对")))
    elif card.status == CardStatus.CLOSED and closed_pnl is not None:
        lines.append(escape(_line("收益", format_realized_pnl(closed_pnl))))

    if card.stop_loss is not None:
        lines.append(escape(_line("止损", format_decimal(card.stop_loss))))

    if show_size and card.quantity is not None and not trades_pending:
        lines.append(escape(_line("数量", format_decimal(card.quantity))))
    if show_notional and card.notional is not None and not trades_pending:
        lines.append(escape(f"{_pad_label('名义价值')}{format_decimal(card.notional)} USDT"))

    # Holding time is only on the close-notice (β), between 收益 and update.
    if closed_notice:
        hold = format_hold_duration(card.opened_event_time, card.updated_event_time)
        if hold:
            lines.append(escape(_line("持仓时间", hold)))

    # Drop a trailing blank line when the body has no price rows.
    if lines[-1] == "":
        lines.pop()
    lines.append(escape(f"update {_when(card.updated_event_time, display_tz)}"))
    return "\n".join(lines)
