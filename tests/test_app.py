"""Trade relay publish routing (no live Binance or Telegram calls)."""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from pathlib import Path

import httpx

from trade_relay.app import TradeRelayApp
from trade_relay.config import Config
from trade_relay.models import CardChange, CardStatus, ChangeReason, TradeCardState
from trade_relay.telegram_out import TelegramCardSink


class FakeSink:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, CardStatus | None]] = []
        self.new_publishes: list[tuple[str, str, CardStatus | None]] = []
        self.notices: list[tuple[str, str]] = []
        self.replies: list[tuple[int | str, str]] = []
        self._notice_sent: set[str] = set()
        self._opened_at: dict[str, int] = {}
        self._paused = False

    def close_notice_sent(self, key: str) -> bool:
        return key in self._notice_sent

    def is_paused(self) -> bool:
        return self._paused

    def set_paused(self, paused: bool) -> bool:
        value = bool(paused)
        if self._paused is value:
            return False
        self._paused = value
        return True

    async def send_plain_text(self, chat_id: int | str, text: str) -> None:
        self.replies.append((chat_id, text))

    def opened_at_for(self, key: str) -> int | None:
        value = self._opened_at.get(key)
        return value if value else None

    def remember_opened_at(self, key: str, event_time: int) -> None:
        if event_time <= 0 or key in self._opened_at:
            return
        self._opened_at[key] = event_time

    async def publish(self, key: str, html: str, status: CardStatus | None = None) -> int:
        self.calls.append((key, html, status))
        return len(self.calls)

    async def publish_new(self, key: str, html: str, status: CardStatus | None = None) -> int:
        self.calls.append((key, html, status))
        self.new_publishes.append((key, html, status))
        return 800 + len(self.new_publishes)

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
        telegram_control_user_id="424242424",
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
        quantity=Decimal("0.01"),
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
    from trade_relay.card import (
        CLOSE_NOTICE_TAG,
        MAIN_CARD_TAG,
        TAG_GAP,
        title_with_tag,
    )

    main = sink.calls[0][1]
    notice = sink.notices[0][1]
    main_first = main.split("\n", 1)[0]
    notice_first = notice.split("\n", 1)[0]
    assert main_first == title_with_tag("📈 BTCUSDT  做多 · 已平仓", MAIN_CARD_TAG)
    assert main_first.endswith(TAG_GAP + MAIN_CARD_TAG)
    assert "β" not in main
    assert "开仓量    0.01 BTC" in main
    assert "收益      +67.16 USDT" in main
    assert "持仓时间" not in main
    assert main.index("开仓量    0.01 BTC") < main.index("收益      +67.16 USDT")
    assert len(sink.notices) == 1
    assert notice_first == title_with_tag("🟢 BTCUSDT  做多 · 已平仓", CLOSE_NOTICE_TAG)
    assert notice_first.endswith(TAG_GAP + CLOSE_NOTICE_TAG)
    assert "α" not in notice
    assert "📈" not in notice
    assert "开仓量    0.01 BTC" in notice
    assert "收益      +67.16 USDT" in notice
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



def test_close_notice_includes_hold_time_from_persisted_open(tmp_path: Path) -> None:
    asyncio.run(_notice_hold_time(tmp_path))


async def _notice_hold_time(tmp_path: Path) -> None:
    app = TradeRelayApp(_config(tmp_path))
    sink = FakeSink()
    app.telegram = sink
    opened = 1795757100000  # 2026-11-27 13:25 Asia/Shanghai
    closed = opened + 84 * 60 * 1000
    card = TradeCardState(
        key="BTCUSDT:LONG",
        symbol="BTCUSDT",
        position_side="LONG",
        side="LONG",
        status=CardStatus.CLOSED,
        filled_entry=Decimal("61696.1"),
        filled_close=Decimal("62367.7"),
        close_kind="limit",
        realized_pnl=Decimal("67.16"),
        quantity=Decimal("0.01"),
        updated_event_time=closed,
    )
    sink.remember_opened_at(card.key, opened)
    await app._route(CardChange(key=card.key, reason=ChangeReason.CLOSED, card=card))
    main = sink.calls[0][1]
    notice = sink.notices[0][1]
    assert "持仓时间" not in main
    assert "开仓量    0.01 BTC" in main
    assert "收益      +67.16 USDT" in main
    assert main.index("开仓量    0.01 BTC") < main.index("收益      +67.16 USDT")
    assert "开仓量    0.01 BTC" in notice
    assert "持仓时间  1小时24分" in notice
    assert notice.index("开仓量    0.01 BTC") < notice.index("收益      +67.16 USDT") < notice.index("持仓时间  1小时24分") < notice.index("update")
    await app.client.aclose()


class FakeWatch:
    def __init__(self, app: TradeRelayApp | None = None) -> None:
        self.snapshots = 0
        self.notify_flags: list[bool] = []
        self.app = app
        self.fail = False

    async def refresh_snapshot(self, *, notify: bool = True) -> None:
        if self.fail:
            raise RuntimeError("snapshot failed")
        self.snapshots += 1
        self.notify_flags.append(notify)
        if notify and self.app is not None:
            await self.app.handle_snapshot([])


def _filled_change() -> CardChange:
    card = TradeCardState(
        key="BTCUSDT:LONG",
        symbol="BTCUSDT",
        position_side="LONG",
        side="LONG",
        status=CardStatus.FILLED,
        filled_entry=Decimal("61696.1"),
        quantity=Decimal("0.01"),
    )
    return CardChange(key=card.key, reason=ChangeReason.FILL, card=card)


def _plant(app: TradeRelayApp, card: TradeCardState) -> None:
    app.book._cards[card.key] = card


def _short_card(*, status: CardStatus, updated: int, opened: int = 0, key: str = "BTCUSDT:SHORT") -> TradeCardState:
    return TradeCardState(
        key=key,
        symbol=key.split(":")[0],
        position_side=key.split(":")[1],
        side=key.split(":")[1] if key.split(":")[1] in {"LONG", "SHORT"} else "SHORT",
        status=status,
        filled_entry=Decimal("90000"),
        quantity=Decimal("0.01"),
        updated_event_time=updated,
        opened_event_time=opened,
    )


def test_stop_mutes_cards_and_update_resumes_from_snapshot(tmp_path: Path) -> None:
    asyncio.run(_stop_and_update(tmp_path))


async def _stop_and_update(tmp_path: Path) -> None:
    app = TradeRelayApp(_config(tmp_path))
    sink = FakeSink()
    watch = FakeWatch(app)
    app.telegram = sink
    app.watch = watch
    private_chat = 424242424
    latest = _short_card(status=CardStatus.REDUCED, updated=2000, opened=1000)
    older = _short_card(status=CardStatus.FILLED, updated=1000, opened=900, key="ETHUSDT:LONG")
    _plant(app, older)
    _plant(app, latest)

    await app._route(_filled_change())
    assert len(sink.calls) == 1

    await app.handle_control_command("stop", private_chat)
    assert sink.replies == [(private_chat, "已暂停追踪")]
    assert sink.is_paused() is True

    await app.handle_changes([_filled_change()])
    await app.handle_snapshot([_filled_change()])
    assert len(sink.calls) == 1
    assert sink.new_publishes == []

    await app.handle_control_command("stop", private_chat)
    assert sink.replies == [(private_chat, "已暂停追踪"), (private_chat, "已经是暂停状态")]
    assert watch.snapshots == 0

    await app.handle_control_command("update", private_chat)
    assert sink.replies[-1] == (private_chat, "已恢复追踪，已重发最近一次操作")
    assert sink.is_paused() is False
    assert watch.snapshots == 1
    assert watch.notify_flags == [False]
    assert len(sink.new_publishes) == 1
    assert sink.new_publishes[0][0] == latest.key
    assert sink.new_publishes[0][2] == CardStatus.REDUCED
    # Pause-window events are not replayed; only the latest card is resent.
    assert len(sink.calls) == 2
    assert all(chat_id == private_chat for chat_id, _ in sink.replies)
    await app.client.aclose()


def test_update_while_already_running_still_resends(tmp_path: Path) -> None:
    asyncio.run(_update_already_running(tmp_path))


async def _update_already_running(tmp_path: Path) -> None:
    app = TradeRelayApp(_config(tmp_path))
    sink = FakeSink()
    watch = FakeWatch(app)
    app.telegram = sink
    app.watch = watch
    private_chat = 424242424
    latest = _short_card(status=CardStatus.FILLED, updated=3000, opened=2500)
    _plant(app, latest)
    assert sink.is_paused() is False

    await app.handle_control_command("update", private_chat)
    assert sink.replies[-1] == (private_chat, "已经在追踪，已重发最近一次操作")
    assert sink.is_paused() is False
    assert watch.snapshots == 1
    assert watch.notify_flags == [False]
    assert len(sink.new_publishes) == 1
    assert sink.new_publishes[0][0] == latest.key
    await app.client.aclose()


def test_update_with_no_last_operation_acks_nothing_to_resend(tmp_path: Path) -> None:
    asyncio.run(_update_nothing_to_resend(tmp_path))


async def _update_nothing_to_resend(tmp_path: Path) -> None:
    app = TradeRelayApp(_config(tmp_path))
    sink = FakeSink()
    watch = FakeWatch(app)
    app.telegram = sink
    app.watch = watch
    private_chat = 424242424

    await app.handle_control_command("update", private_chat)
    assert sink.replies == [(private_chat, "已经在追踪，没有可重发的操作")]
    assert sink.new_publishes == []
    assert watch.snapshots == 1

    await app.handle_control_command("stop", private_chat)
    await app.handle_control_command("update", private_chat)
    assert sink.replies[-1] == (private_chat, "已恢复追踪，没有可重发的操作")
    assert sink.is_paused() is False
    assert sink.new_publishes == []
    await app.client.aclose()


def test_update_does_not_resend_closed_card(tmp_path: Path) -> None:
    asyncio.run(_update_skips_terminal(tmp_path, CardStatus.CLOSED))


def test_update_does_not_resend_canceled_card(tmp_path: Path) -> None:
    asyncio.run(_update_skips_terminal(tmp_path, CardStatus.CANCELED))


async def _update_skips_terminal(tmp_path: Path, status: CardStatus) -> None:
    app = TradeRelayApp(_config(tmp_path))
    sink = FakeSink()
    watch = FakeWatch(app)
    app.telegram = sink
    app.watch = watch
    private_chat = 424242424
    _plant(app, _short_card(status=status, updated=9000, opened=1000))

    await app.handle_control_command("update", private_chat)
    assert sink.replies == [(private_chat, "已经在追踪，没有可重发的操作")]
    assert sink.new_publishes == []
    assert len(sink.calls) == 0
    assert watch.snapshots == 1
    assert watch.notify_flags == [False]

    await app.handle_control_command("stop", private_chat)
    await app.handle_control_command("update", private_chat)
    assert sink.replies[-1] == (private_chat, "已恢复追踪，没有可重发的操作")
    assert sink.is_paused() is False
    assert sink.new_publishes == []
    assert len(sink.calls) == 0
    await app.client.aclose()


def test_update_resends_live_card_not_a_newer_closed_one(tmp_path: Path) -> None:
    asyncio.run(_update_prefers_live_over_newer_closed(tmp_path))


async def _update_prefers_live_over_newer_closed(tmp_path: Path) -> None:
    app = TradeRelayApp(_config(tmp_path))
    sink = FakeSink()
    watch = FakeWatch(app)
    app.telegram = sink
    app.watch = watch
    private_chat = 424242424
    live = _short_card(status=CardStatus.CLOSE_WORKING, updated=1000, opened=800)
    closed = _short_card(status=CardStatus.CLOSED, updated=5000, opened=200, key="ETHUSDT:LONG")
    _plant(app, live)
    _plant(app, closed)

    await app.handle_control_command("update", private_chat)
    assert sink.replies[-1] == (private_chat, "已经在追踪，已重发最近一次操作")
    assert len(sink.new_publishes) == 1
    assert sink.new_publishes[0][0] == live.key
    assert sink.new_publishes[0][2] == CardStatus.CLOSE_WORKING
    await app.client.aclose()


def test_update_snapshot_failure_without_card_is_acked(tmp_path: Path) -> None:
    asyncio.run(_update_snapshot_fail(tmp_path))


async def _update_snapshot_fail(tmp_path: Path) -> None:
    app = TradeRelayApp(_config(tmp_path))
    sink = FakeSink()
    watch = FakeWatch(app)
    watch.fail = True
    app.telegram = sink
    app.watch = watch
    private_chat = 424242424
    await app.handle_control_command("stop", private_chat)
    await app.handle_control_command("update", private_chat)
    assert sink.is_paused() is False
    assert sink.replies[-1] == (private_chat, "已恢复追踪，但刷新账户快照失败")
    assert sink.new_publishes == []
    await app.client.aclose()


def _telegram_store_handler(store: dict):
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        store.setdefault("calls", []).append((path, request.read().decode("utf-8")))
        if path.endswith("/sendMessage"):
            message_id = store.get("next_id", 100)
            store["next_id"] = message_id + 1
            return httpx.Response(200, json={"ok": True, "result": {"message_id": message_id}})
        if path.endswith("/editMessageText"):
            return httpx.Response(200, json={"ok": True, "result": {"message_id": store.get("edit_id", 0)}})
        return httpx.Response(404, json={"ok": False, "description": "unknown"})

    return handler


def test_update_resends_leftover_reduced_card_as_new_message(tmp_path: Path) -> None:
    asyncio.run(_update_leftover_reduced(tmp_path))


async def _update_leftover_reduced(tmp_path: Path) -> None:
    """A leftover 已减仓 card must be resent with sendMessage, not editMessageText."""
    store: dict = {"next_id": 6631, "calls": []}
    transport = httpx.MockTransport(_telegram_store_handler(store))
    client = httpx.AsyncClient(transport=transport)
    state_file = tmp_path / "state.json"
    app = TradeRelayApp(_config(tmp_path))
    sink = TelegramCardSink("demo-token", "-100", state_file, client=client)
    watch = FakeWatch(app)
    app.telegram = sink
    app.watch = watch
    key = "BTCUSDT:SHORT"
    first = await sink.publish(key, "<b>old reduced</b>", status=CardStatus.REDUCED)
    assert first == 6631
    assert sink.last_status_for(key) == CardStatus.REDUCED.value

    latest = _short_card(status=CardStatus.FILLED, updated=5000, opened=4000)
    _plant(app, latest)
    private_chat = 424242424
    await app.handle_control_command("update", private_chat)
    assert sink.message_id_for(key) == 6632
    assert sink.last_status_for(key) == CardStatus.FILLED.value
    methods = [path.rsplit("/", 1)[-1] for path, _ in store["calls"]]
    # Initial leftover card, /update resend, then the private ack.
    assert methods == ["sendMessage", "sendMessage", "sendMessage"]
    sends = [json.loads(body) for path, body in store["calls"] if path.endswith("/sendMessage")]
    assert sends[0]["chat_id"] == "-100"
    assert sends[0]["parse_mode"] == "HTML"
    assert sends[1]["chat_id"] == "-100"
    assert sends[1]["parse_mode"] == "HTML"
    assert sends[2]["chat_id"] == private_chat
    assert sends[2]["text"] == "已经在追踪，已重发最近一次操作"
    assert "parse_mode" not in sends[2]
    raw = json.loads(state_file.read_text(encoding="utf-8"))
    assert raw["message_ids"][key] == 6632
    assert raw["last_statuses"][key] == CardStatus.FILLED.value
    assert sink.is_paused() is False

    # Later stream updates must edit the new message, not 6631.
    store["edit_id"] = 6632
    await app._publish(latest.with_status(CardStatus.CLOSE_WORKING))
    methods = [path.rsplit("/", 1)[-1] for path, _ in store["calls"]]
    assert methods[-1] == "editMessageText"
    assert sink.message_id_for(key) == 6632
    edit_body = json.loads(store["calls"][-1][1])
    assert edit_body["message_id"] == 6632
    await client.aclose()
    await app.client.aclose()


def test_run_does_not_use_taskgroup() -> None:
    import inspect

    source = inspect.getsource(TradeRelayApp.run)
    assert "TaskGroup" not in source
    assert "asyncio.gather" in source
    assert "create_task" in source


def test_run_starts_watch_and_poll_then_closes(tmp_path: Path) -> None:
    asyncio.run(_run_starts_and_closes(tmp_path))


async def _run_starts_and_closes(tmp_path: Path) -> None:
    app = TradeRelayApp(_config(tmp_path))
    started = {"watch": False, "poll": False}
    cancelled = {"watch": False, "poll": False}
    closed: list[str] = []

    class Watch:
        async def run(self) -> None:
            started["watch"] = True
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled["watch"] = True
                raise

    class Sink(FakeSink):
        async def poll_control_commands(self, handler) -> None:
            started["poll"] = True
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled["poll"] = True
                raise

        async def aclose(self) -> None:
            closed.append("telegram")

    class Client:
        async def aclose(self) -> None:
            closed.append("client")

    app.watch = Watch()
    app.telegram = Sink()
    await app.client.aclose()
    app.client = Client()
    task = asyncio.create_task(app.run())
    for _ in range(100):
        if started["watch"] and started["poll"]:
            break
        await asyncio.sleep(0.01)
    assert started == {"watch": True, "poll": True}
    task.cancel()
    try:
        await asyncio.wait_for(task, timeout=2)
    except asyncio.CancelledError:
        pass
    assert cancelled == {"watch": True, "poll": True}
    assert closed == ["telegram", "client"]
