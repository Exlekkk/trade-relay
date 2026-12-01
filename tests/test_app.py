"""Trade relay publish routing (no live Binance or Telegram calls)."""

from __future__ import annotations

import asyncio
from decimal import Decimal
from pathlib import Path

from trade_relay.app import TradeRelayApp
from trade_relay.config import Config
from trade_relay.models import CardChange, CardStatus, ChangeReason, TradeCardState


class FakeSink:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, CardStatus | None]] = []
        self.notices: list[tuple[str, str]] = []
        self._tags: dict[str, str] = {}
        self._next_tag = 1
        self._notice_sent: set[str] = set()

    def tag_for(self, key: str, status: CardStatus | None = None) -> str:
        if key not in self._tags:
            self._tags[key] = f"#{self._next_tag:02d}"
            self._next_tag += 1
        return self._tags[key]

    def close_notice_sent(self, key: str) -> bool:
        return key in self._notice_sent

    async def publish(self, key: str, html: str, status: CardStatus | None = None) -> int:
        self.calls.append((key, html, status))
        return len(self.calls)

    async def publish_close_notice(self, key: str, html: str) -> int:
        self.notices.append((key, html))
        self._notice_sent.add(key)
        return 900 + len(self.notices)

    async def aclose(self) -> None:
        return None


def _config(tmp_path: Path) -> Config:
    return Config(
        binance_api_key="demo-key",
        binance_api_secret="demo-secret",
        telegram_bot_token="demo-token",
        telegram_chat_id="-100",
        debounce_seconds=20,
        state_file=tmp_path / "state.json",
        show_size=False,
        show_notional=False,
    )


def _card(*, status: CardStatus, reason_price: str = "61696.1") -> TradeCardState:
    return TradeCardState(
        key="BTCUSDT:SHORT",
        symbol="BTCUSDT",
        position_side="SHORT",
        side="SHORT",
        status=status,
        planned_entry=Decimal(reason_price),
    )


def test_entry_amend_publishes_immediately(tmp_path: Path) -> None:
    asyncio.run(_amend_immediate(tmp_path, ChangeReason.ENTRY_AMENDED, CardStatus.AMENDED))


def test_close_amend_publishes_immediately(tmp_path: Path) -> None:
    asyncio.run(_amend_immediate(tmp_path, ChangeReason.CLOSE_AMENDED, CardStatus.CLOSE_AMENDED))


async def _amend_immediate(tmp_path: Path, reason: ChangeReason, status: CardStatus) -> None:
    app = TradeRelayApp(_config(tmp_path))
    sink = FakeSink()
    app.telegram = sink
    card = _card(status=status)
    change = CardChange(key=card.key, reason=reason, card=card)
    await app._route(change)
    assert len(sink.calls) == 1
    assert sink.calls[0][0] == card.key
    assert sink.calls[0][2] == status
    await app.client.aclose()


def _closed_card() -> TradeCardState:
    return TradeCardState(
        key="BTCUSDT:LONG",
        symbol="BTCUSDT",
        position_side="LONG",
        side="LONG",
        status=CardStatus.CLOSED,
        filled_entry=Decimal("61696.1"),
        filled_close=Decimal("62367.7"),
        close_kind="limit",
        realized_pnl=Decimal("67.16"),
        updated_event_time=1795757100000,
    )


def test_full_close_edits_main_and_sends_notice_once(tmp_path: Path) -> None:
    asyncio.run(_close_notice_once(tmp_path))


async def _close_notice_once(tmp_path: Path) -> None:
    app = TradeRelayApp(_config(tmp_path))
    sink = FakeSink()
    app.telegram = sink
    card = _closed_card()
    await app._route(CardChange(key=card.key, reason=ChangeReason.CLOSE_FILL, card=card))
    await app._route(CardChange(key=card.key, reason=ChangeReason.CLOSED, card=card))
    assert len(sink.calls) == 2
    assert all(call[2] == CardStatus.CLOSED for call in sink.calls)
    assert "📈 BTCUSDT  做多 · 已平仓  #01" in sink.calls[0][1]
    assert "收益      +67.16 USDT" in sink.calls[0][1]
    assert len(sink.notices) == 1
    assert "🟢 BTCUSDT  做多 · 已平仓  #01" in sink.notices[0][1]
    assert "📈" not in sink.notices[0][1]
    assert "收益      +67.16 USDT" in sink.notices[0][1]
    await app.client.aclose()


def test_reduced_and_canceled_do_not_send_close_notice(tmp_path: Path) -> None:
    asyncio.run(_no_notice(tmp_path))


async def _no_notice(tmp_path: Path) -> None:
    app = TradeRelayApp(_config(tmp_path))
    sink = FakeSink()
    app.telegram = sink
    reduced = TradeCardState(
        key="BTCUSDT:LONG",
        symbol="BTCUSDT",
        position_side="LONG",
        side="LONG",
        status=CardStatus.REDUCED,
        filled_entry=Decimal("61696.1"),
        working_close=Decimal("62367.7"),
    )
    canceled = _card(status=CardStatus.CANCELED)
    await app._route(CardChange(key=reduced.key, reason=ChangeReason.FILL, card=reduced))
    await app._route(CardChange(key=canceled.key, reason=ChangeReason.ENTRY_CANCELED, card=canceled))
    assert len(sink.calls) == 2
    assert sink.notices == []
    assert "收益" not in sink.calls[0][1]
    await app.client.aclose()

