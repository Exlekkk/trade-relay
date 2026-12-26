"""End-to-end stream, snapshot and Telegram regressions (no network)."""
import asyncio
from dataclasses import replace
from decimal import Decimal
from unittest.mock import AsyncMock

import httpx
import pytest

from tests.test_app import _config, _telegram_store_handler
from tests.test_book import _entry, _sl, _tp, _position, _close_limit
from trade_relay.app import TradeRelayApp
from trade_relay.binance_watch import apply_user_event
from trade_relay.book import AccountBook
from trade_relay.models import CardStatus, ChangeReason
from trade_relay.telegram_out import TelegramCardSink, TelegramError


def account(qty, price, t, side="BOTH", reason="ORDER"):
    return {"e": "ACCOUNT_UPDATE", "T": t, "E": t + 2, "a": {"m": reason, "P": [
        {"s": "BTCUSDT", "pa": qty, "ps": side, "ep": price}
    ]}}


def fill(qty, price, t, oid, side="BUY", ps="BOTH", reduce=False, pnl="0"):
    return {"e": "ORDER_TRADE_UPDATE", "T": t, "E": t + 1, "o": {
        "s": "BTCUSDT", "S": side, "ps": ps, "o": "MARKET", "i": oid, "x": "TRADE",
        "X": "FILLED", "q": qty, "z": qty, "l": qty, "ap": price,
        "L": price, "R": reduce, "rp": pnl,
    }}


def make_app(tmp_path):
    store = {}
    app = TradeRelayApp(_config(tmp_path))
    transport = httpx.MockTransport(_telegram_store_handler(store))
    app.telegram = TelegramCardSink("fake", "-100", tmp_path / "state.json",
                                    client=httpx.AsyncClient(transport=transport))
    app.client.snapshot = AsyncMock(return_value=([], []))
    app.client.position_risk = AsyncMock(return_value=[])
    app.client.account_trades = AsyncMock(return_value=[])
    app.client.income_history = AsyncMock(return_value=[])
    return app, store


def trade(ident, t, side, qty, price, pnl="0", fee="0", ps="BOTH", oid=None):
    return {
        "symbol": "BTCUSDT", "time": t, "id": ident, "side": side, "positionSide": ps,
        "orderId": oid or ident, "qty": qty, "price": price, "realizedPnl": pnl,
        "commissionAsset": "USDT", "commission": fee,
    }


def messages(store):
    import json
    return [(url.split("/")[-1], json.loads(data)) for url, data in store.get("calls", [])]


def test_flat_snapshot_protection_and_orphan_events_cannot_publish():
    book = AccountBook()
    assert not book.apply_snapshot([_sl("55"), _tp("80"), _close_limit("75")], [], 10)
    assert not book.apply_position(_position("0"), event_time=11)
    assert not book.apply_algo_update(_sl("54"), event_time=12)
    assert not book.apply_order_update(_close_limit("77"), execution_type="NEW", event_time=13)
    assert not book.apply_order_update(_entry("60", status="EXPIRED"), execution_type="EXPIRED", event_time=14)
    assert not apply_user_event(book, fill(".01", "65", 15, 42, "SELL", reduce=True))
    assert not apply_user_event(book, account(".01", "60", 16, reason="FUNDING_FEE"))
    assert not book.known_keys()
    assert book.latest_card() is None


def test_cleanup_after_cancellation_and_close_is_silent():
    book = AccountBook()
    new = _entry("60")
    assert book.apply_order_update(new, execution_type="NEW", event_time=1)
    canceled = replace(new, status="CANCELED")
    assert book.apply_order_update(canceled, execution_type="CANCELED", event_time=2)
    assert not book.apply_order_update(canceled, execution_type="CANCELED", event_time=3)
    assert not book.apply_order_update(new, execution_type="NEW", event_time=4)
    assert book.latest_card() is None
    assert not book.apply_snapshot([], [], 5)
    assert not book.known_keys()
    apply_user_event(book, account(".02", "60", 6))
    apply_user_event(book, fill(".01", "63", 7, 2))
    apply_user_event(book, account(".03", "61", 7))
    closed = apply_user_event(book, account("0", "0", 8))[0].card
    assert (closed.status, closed.quantity, closed.filled_entry) == (CardStatus.CLOSED, Decimal(".03"), 61)
    details = apply_user_event(book, fill(".03", "64", 8, 3, side="SELL"))
    assert details[0].reason == ChangeReason.CLOSE_DETAILS
    assert details[0].card.filled_close == 64
    assert not apply_user_event(book, account(".03", "61", 7))
    assert not book.apply_algo_update(_sl("50"), event_time=9)
    assert not book.apply_snapshot([], [], 10)
    assert not book.apply_snapshot([], [], 11)
    assert not book.known_keys()


@pytest.mark.parametrize("account_first", [True, False])
@pytest.mark.parametrize("ps,side,sign", [("LONG", "BUY", ""), ("SHORT", "SELL", "-"), ("BOTH", "SELL", "-")])
def test_add_only_edits_anchor_then_sends_one_close(tmp_path, account_first, ps, side, sign):
    async def run():
        app, store = make_app(tmp_path)
        dispatch = app.watch._dispatch
        await dispatch(account(sign + ".02", "60000", 10, ps))
        order = fill(".01", "63000", 20, 2, side, ps)
        change = account(sign + ".03", "61000", 20, ps)
        for event in ([change, order] if account_first else [order, change]):
            await dispatch(event)
        await dispatch(order)
        await dispatch(change)
        await dispatch(account(sign + ".03", "61000", 22, ps, "FUNDING_FEE"))
        key = "BTCUSDT:" + ps
        calls = messages(store)
        assert [m for m, _ in calls] == ["sendMessage", "editMessageText"]
        assert app.telegram.message_id_for(key) == 100
        for _, body in calls[1:]:
            assert all(v in body["text"] for v in ["已加仓", "当前持仓  0.03 BTC", "61000.00"])
            assert "+0.01 BTC" not in body["text"]
        assert not app.telegram.close_notice_sent(key)
        assert app.telegram.opened_at_for(key) == 10
        app.client.account_trades.return_value = [
            trade(1, 10, side, ".02", "60000", ps=ps),
            trade(2, 20, side, ".01", "63000", ps=ps),
            trade(3, 30, "BUY" if sign else "SELL", ".03", "61000", ps=ps),
        ]
        await dispatch(account("0", "0", 30, ps))
        await dispatch(account("0", "0", 31, ps))
        assert len(messages(store)) == 4
        assert messages(store)[-2][1]["message_id"] == 100
        assert "已平仓" in messages(store)[-1][1]["text"]
        assert "0.03 BTC" in messages(store)[-1][1]["text"]
        assert app.telegram.close_notice_sent(key)
        await app.watch.refresh_snapshot()
        await app.watch.refresh_snapshot()
        assert len(messages(store)) == 4
        await app.handle_control_command("update", 42)
        assert messages(store)[-1][1]["chat_id"] == 42
        assert len(messages(store)) == 5
        await app.telegram._client.aclose()

    asyncio.run(run())


def test_existing_close_limit_and_reduction_do_not_hide_add():
    book = AccountBook()
    book.apply_snapshot([_close_limit("72"), _sl("58")], [_position(".03", "62")])
    book.apply_position(_position(".01", "62"), event_time=10)
    apply_user_event(book, fill(".01", "60", 20, 42))
    change = book.apply_position(_position(".02", "61"), event_time=20)[0]
    assert change.reason == ChangeReason.ADDED
    assert change.card.added_quantity == Decimal(".01")
    assert change.card.working_close == 72 and change.card.stop_loss == 58
    assert not book.apply_position(_position(".02", "61"), event_time=30)
    assert not book.apply_position(_position(".01", "62"), event_time=15)
    assert book.apply_position(_position("-.05", "61"), event_time=40)[0].reason != ChangeReason.ADDED


def test_reduce_account_first_does_not_close_remainder_or_count_profit_twice():
    book = AccountBook()
    apply_user_event(book, account(".03", "60", 1))
    apply_user_event(book, account(".01", "60", 2))
    reduce = fill(".02", "65", 2, 100, "SELL", reduce=True, pnl="0.1")
    assert not apply_user_event(book, reduce)
    assert not apply_user_event(book, reduce)
    close = apply_user_event(book, fill(".01", "66", 3, 101, "SELL", reduce=True, pnl=".06"))
    assert close[0].card.status == CardStatus.CLOSED
    assert close[0].card.realized_pnl == Decimal(".16")


def test_partial_fill_order_quantity_is_not_added_to_total_twice():
    book = AccountBook()
    book.apply_snapshot([], [_position(".01", "60")])
    event = fill(".01", "60", 2, 200)
    event["o"].update(X="PARTIALLY_FILLED", q=".02")
    assert not apply_user_event(book, event)
    change = apply_user_event(book, account(".02", "60", 2))[0]
    assert change.card.added_quantity == Decimal(".01")
    assert not apply_user_event(book, event)
    event["o"].update(X="FILLED", z=".02")
    event["T"] = 3
    assert not apply_user_event(book, event)
    final = apply_user_event(book, account(".03", "60", 3))[0]
    assert final.card.quantity == Decimal(".03")
    assert final.card.added_quantity == Decimal(".01")


def test_snapshot_failure_does_not_resend_stale_live_card(tmp_path):
    async def run():
        app, store = make_app(tmp_path)
        app.book.apply_snapshot([], [_position(".02")])
        app.client.snapshot.side_effect = RuntimeError("offline")
        await app.handle_control_command("update", 42)
        assert len(messages(store)) == 1
        assert messages(store)[0][1]["chat_id"] == 42
        assert "失败" in messages(store)[0][1]["text"]
        await app.telegram._client.aclose()
    asyncio.run(run())


def test_rest_recovers_only_confirmed_add_when_position_event_missing(tmp_path):
    async def run():
        app, store = make_app(tmp_path)
        await app.watch._dispatch(account(".01", "60", 10))
        app.client.position_risk.return_value = [_position(".02", "61")]
        await app.watch._dispatch(fill(".01", "62", 20, 1))
        await asyncio.gather(*app.watch._add_checks.values())
        assert len(messages(store)) == 2
        assert messages(store)[1][0] == "editMessageText"
        assert "已加仓" in messages(store)[1][1]["text"]
        assert "当前持仓  0.02 BTC" in messages(store)[1][1]["text"]
        await app.watch._dispatch(account(".02", "61", 20))
        assert len(messages(store)) == 2
        await app.telegram._client.aclose()
    asyncio.run(run())


def test_temporary_edit_failure_never_falls_back_to_another_broadcast(tmp_path):
    async def run():
        app, store = make_app(tmp_path)
        await app.watch._dispatch(account(".01", "60", 10))
        app.telegram._edit = AsyncMock(side_effect=TelegramError("Too Many Requests"))
        with pytest.raises(TelegramError):
            await app.telegram.publish("BTCUSDT:BOTH", "new", status=CardStatus.FILLED)
        assert len(messages(store)) == 1
        await app.telegram._client.aclose()
    asyncio.run(run())


def test_flat_first_only_edits_close_details_then_reopens_fresh(tmp_path, monkeypatch):
    monkeypatch.setattr("trade_relay.app.SETTLEMENT_RETRIES", (0,))
    async def run():
        app, store = make_app(tmp_path)
        dispatch = app.watch._dispatch
        await dispatch(account(".01", "60000", 10))
        await dispatch(account("0", "0", 20))
        assert "待核对" in messages(store)[-1][1]["text"]
        app.client.account_trades.return_value = [
            trade(100, 10, "BUY", ".01", "60000"),
            trade(101, 20, "SELL", ".01", "61000", "10"),
        ]
        app.client.income_history.return_value = [
            dict(symbol="BTCUSDT", time=20, incomeType="REALIZED_PNL", tradeId="101")
        ]
        await dispatch(account(".01", "60000", 20))  # stale same-transaction replay
        late = fill(".01", "61000", 20, 101, "SELL", pnl="10")
        await dispatch(late)
        await dispatch(late)
        await asyncio.gather(*app._settlements)
        calls = messages(store)
        assert [m for m, _ in calls] == [
            "sendMessage", "editMessageText", "sendMessage", "editMessageText", "editMessageText"
        ]
        assert [b["message_id"] for _, b in calls[-2:]] == [100, 101]
        assert all("61000" in b["text"] and "+10.00 USDT" in b["text"] for _, b in calls[-2:])
        await dispatch(account(".02", "62000", 21))
        await dispatch(late)
        assert len(messages(store)) == 6
        assert messages(store)[-1][0] == "sendMessage"
        assert "已开仓" in messages(store)[-1][1]["text"]
        assert not app.telegram.close_notice_sent("BTCUSDT:BOTH")
        assert app.telegram.opened_at_for("BTCUSDT:BOTH") == 21
        await app.telegram._client.aclose()
    asyncio.run(run())


def test_restart_with_live_position_is_silent_then_single_close(tmp_path):
    async def run():
        app, store = make_app(tmp_path)
        app.client.snapshot.return_value = ([], [_position(".01", "60")])
        await app.watch.refresh_snapshot()
        await app.watch.refresh_snapshot()
        assert not messages(store)
        t = app.watch._snapshot_floor
        await app.watch._dispatch(account(".04", "70", t - 1))
        assert not messages(store)
        await app.watch._dispatch(account("0", "0", t + 1))
        assert len(messages(store)) == 1
        assert "已平仓" in messages(store)[0][1]["text"]
        await app.watch._dispatch(account(".03", "62", t + 2))
        assert len(messages(store)) == 2
        assert not app.telegram.close_notice_sent("BTCUSDT:BOTH")
        await app.telegram._client.aclose()
    asyncio.run(run())


def test_failed_edit_never_sends_a_separate_add_notice(tmp_path):
    async def run():
        app, store = make_app(tmp_path)
        await app.watch._dispatch(account(".01", "60", 1))
        app.telegram._edit = AsyncMock(side_effect=TelegramError("temporary failure"))
        await app.watch._dispatch(fill(".02", "61", 2, 12))
        await app.watch._dispatch(account(".03", "61", 2))
        await app.watch._dispatch(account(".03", "61", 2))
        assert len(messages(store)) == 1
        assert app.telegram.message_id_for("BTCUSDT:BOTH") == 100
        assert app.telegram._edit.call_args.args[0] == 100
        assert "当前持仓  0.03 BTC" in app.telegram._edit.call_args.args[1]
        await app.telegram._client.aclose()
    asyncio.run(run())


def test_deleted_main_card_replaced_only_once_by_add(tmp_path):
    async def run():
        app, store = make_app(tmp_path)
        await app.watch._dispatch(account(".01", "60", 1))
        app.telegram._edit = AsyncMock(side_effect=TelegramError("message to edit not found"))
        await app.watch._dispatch(fill(".02", "61", 2, 12))
        await app.watch._dispatch(account(".03", "61", 2))
        assert len(messages(store)) == 2
        assert "当前持仓  0.03 BTC" in messages(store)[1][1]["text"]
        assert app.telegram.message_id_for("BTCUSDT:BOTH") == 101
        await app.telegram._client.aclose()
    asyncio.run(run())


def test_silent_reconnect_to_flat_drops_old_anchor_and_stops(tmp_path):
    async def run():
        app, store = make_app(tmp_path)
        await app.watch._dispatch(account(".01", "60", 1))
        app.client.snapshot.return_value = ([_sl("55"), _tp("70")], [])
        await app.watch.refresh_snapshot()
        assert len(messages(store)) == 1
        assert not app.telegram.message_id_for("BTCUSDT:BOTH")
        t = app.watch._snapshot_floor
        await app.watch._dispatch(account(".02", "62", t + 1))
        body = messages(store)[-1][1]
        assert messages(store)[-1][0] == "sendMessage"
        assert "已开仓" in body["text"] and "止损" not in body["text"] and "平仓挂单" not in body["text"]
        await app.telegram._client.aclose()
    asyncio.run(run())


def test_delayed_break_even_exit_cannot_open_a_phantom_short():
    book = AccountBook()
    apply_user_event(book, account(".02", "60", 1))
    apply_user_event(book, account("0", "0", 2))
    assert not apply_user_event(book, fill(".02", "60", 3, 3, side="SELL"))
    assert book.latest_card() is None
    assert not apply_user_event(book, fill(".01", "61", 4, 4, side="SELL"))
    reopened = apply_user_event(book, account("-.01", "61", 4))[0].card
    assert reopened.status == CardStatus.FILLED and reopened.side == "SHORT"


def test_real_limit_still_announced_but_pending_add_is_silent(tmp_path):
    async def run():
        app, store = make_app(tmp_path)
        book = app.book
        await app.handle_changes(book.apply_order_update(_entry("60"), execution_type="NEW", event_time=10))
        assert "开单" in messages(store)[0][1]["text"]
        await app.watch._dispatch(account(".01", "60", 11))
        await app.handle_changes(book.apply_order_update(
            _entry("59", order_id=190), execution_type="NEW", event_time=12
        ))
        assert [m for m, _ in messages(store)] == ["sendMessage", "editMessageText"]
        assert "已开仓" in messages(store)[-1][1]["text"]
        await app.telegram._client.aclose()
    asyncio.run(run())


def test_no_position_increase_is_not_an_add_even_after_rest_check(tmp_path):
    async def run():
        app, store = make_app(tmp_path)
        await app.watch._dispatch(account(".01", "60", 10))
        app.client.position_risk.return_value = [_position(".01", "60")]
        await app.watch._dispatch(fill(".01", "62", 20, 1))
        await asyncio.gather(*app.watch._add_checks.values())
        app.client.position_risk.assert_awaited_once()
        assert len(messages(store)) == 1
        await app.telegram._client.aclose()
    asyncio.run(run())


def test_position_event_during_rest_read_wins(tmp_path):
    async def run():
        app, store = make_app(tmp_path)
        await app.watch._dispatch(account(".01", "60", 10))

        async def race():
            await app.watch._dispatch(account("0", "0", 30))
            return [_position(".02", "61")]

        app.client.position_risk.side_effect = race
        await app.watch._dispatch(fill(".01", "62", 20, 1))
        await asyncio.gather(*app.watch._add_checks.values())
        assert app.book.latest_card() is None
        assert len(messages(store)) == 3 and "已平仓" in messages(store)[-1][1]["text"]
        await app.telegram._client.aclose()
    asyncio.run(run())
