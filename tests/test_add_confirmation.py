"""Match entry fills to position changes without counting executions as orders."""

import asyncio
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from tests.test_live_events import account, fill, make_app, messages
from trade_relay.binance_watch import apply_user_event, parse_rest_position
from trade_relay.book import AccountBook
from trade_relay.models import CardStatus, ChangeReason
from trade_relay.telegram_out import TelegramError


def execution(qty, cumulative, total, t, oid=101):
    event = fill(qty, "100", t, oid, "SELL", "SHORT")
    event["o"].update(o="LIMIT", q=total, z=cumulative,
                      X="FILLED" if Decimal(cumulative) == Decimal(total) else "PARTIALLY_FILLED")
    return event


def unfilled(t, status="NEW"):
    event = fill("0", "0", t, 102, "SELL", "SHORT")
    event["o"].update(o="LIMIT", x=status, X="CANCELED" if status == "CANCELED" else "NEW",
                      q=".5", p="110" if status == "NEW" else "115")
    return event


@pytest.mark.parametrize("account_first", [False, True])
@pytest.mark.parametrize("same_ms", [False, True])
def test_split_open_then_unfilled_limit_never_reports_an_add(tmp_path, monkeypatch, account_first, same_ms):
    monkeypatch.setattr("trade_relay.app.POSITION_EDIT_DELAY", 0)

    async def run():
        app, store = make_app(tmp_path)
        send = app.watch._dispatch
        total = Decimal(0)
        for i, qty in enumerate([".1", ".2", ".05", ".05", ".3", ".3"]):
            total += Decimal(qty)
            t = 10 if same_ms else 10 + i
            order = execution(qty, str(total), "1", t)
            position = account(str(-total), "100", t, "SHORT")
            for event in ([position, order] if account_first else [order, position]):
                await send(event)
                assert app.book.latest_card().status == CardStatus.FILLED
        await asyncio.gather(*app._add_edits)
        before = messages(store)
        assert "1 BTC" in before[-1][1]["text"] and "100.00" in before[-1][1]["text"]
        assert all("加仓" not in body["text"] for _, body in before)
        assert [method for method, _ in before].count("sendMessage") == 1
        for i, status in enumerate(["NEW", "AMENDMENT", "CANCELED"]):
            await send(unfilled(20 + i, status))
        await asyncio.gather(*app._add_edits)
        assert messages(store) == before
        app.client.position_risk.assert_not_awaited()
        await app.telegram._client.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("account_first", [False, True])
def test_open_and_add_partial_fills_use_order_identity(account_first):
    book = AccountBook()

    def pair(order, amount):
        position = account(amount, "100", order["T"], "SHORT")
        return [c for event in ([position, order] if account_first else [order, position])
                for c in apply_user_event(book, event)]

    pair(execution(".2", ".2", ".6", 10), "-.2")
    assert not apply_user_event(book, unfilled(11))
    for order, amount in [
        (execution(".1", ".1", ".5", 12, 102), "-.3"),
        (execution(".4", ".5", ".5", 13, 102), "-.7"),
    ]:
        changes = pair(order, amount)
        assert changes[-1].reason == ChangeReason.ADDED
        assert book.latest_card().status == CardStatus.ADDED
        assert book.latest_card().quantity == abs(Decimal(amount))
        assert not apply_user_event(book, order)
    # Even after a real add, the balance of the original entry is still the opener.
    changes = pair(execution(".4", ".6", ".6", 14), "-1.1")
    assert not any(c.reason == ChangeReason.ADDED for c in changes)
    assert book.latest_card().quantity == Decimal("1.1")


@pytest.mark.parametrize("kind", ["no_trade", "zero_last", "wrong_time", "no_id", "amend", "too_large"])
def test_growth_needs_matching_positive_trade(kind):
    book = AccountBook()
    apply_user_event(book, account("1", "100", 1))
    order = fill(".2", "100", 2, 2)
    if kind == "zero_last":
        order["o"]["l"] = "0"
    elif kind == "wrong_time":
        order["T"] = 3
    elif kind == "no_id":
        order["o"]["i"] = 0
    elif kind == "amend":
        order["o"].update(x="AMENDMENT", X="PARTIALLY_FILLED")
    elif kind == "too_large":
        order["o"].update(q=".5", z=".5", l=".5")
    if kind != "no_trade":
        apply_user_event(book, order)
    change, = apply_user_event(book, account("1.2", "100", 2))
    assert change.reason != ChangeReason.ADDED
    assert change.card.status == CardStatus.FILLED and change.card.quantity == Decimal("1.2")


def test_snapshot_mid_open_blocks_continuation_but_accepts_new_order():
    book = AccountBook()
    pos = parse_rest_position(dict(symbol="BTCUSDT", positionSide="SHORT", positionAmt="-.3",
                                   entryPrice="100", updateTime=10))
    book.apply_snapshot([], [pos])
    apply_user_event(book, execution(".7", "1", "1", 11))
    apply_user_event(book, account("-1", "100", 11, "SHORT"))
    assert book.latest_card().status == CardStatus.FILLED
    apply_user_event(book, execution(".5", ".5", ".5", 12, 102))
    apply_user_event(book, account("-1.5", "100", 12, "SHORT"))
    assert book.latest_card().status == CardStatus.ADDED


def test_silent_snapshot_no_anchor_waits_for_trade_to_send(tmp_path):
    async def run():
        app, store = make_app(tmp_path)
        pos = parse_rest_position(dict(symbol="BTCUSDT", positionSide="SHORT", positionAmt="-1",
                                       entryPrice="100", updateTime=10))
        app.book.apply_snapshot([], [pos])
        await app.watch._dispatch(account("-1.2", "100", 12, "SHORT"))
        assert not messages(store)
        await app.watch._dispatch(execution(".2", ".2", ".2", 12, 102))
        (method, body), = messages(store)
        assert method == "sendMessage" and "已加仓" in body["text"] and "1.2 BTC" in body["text"]
        assert "次" not in body["text"] and "+" not in body["text"]
        await app.telegram._client.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("rest_time,expected_qty", [(19, "1"), (21, "1.2")])
def test_rest_check_cannot_attribute_another_update_to_this_fill(tmp_path, monkeypatch, rest_time, expected_qty):
    monkeypatch.setattr("trade_relay.app.POSITION_EDIT_DELAY", 0)

    async def run():
        app, store = make_app(tmp_path)
        await app.watch._dispatch(account("-1", "100", 10, "SHORT"))
        app.client.position_risk.return_value = [parse_rest_position(dict(
            symbol="BTCUSDT", positionSide="SHORT", positionAmt="-1.2", entryPrice="100", updateTime=rest_time,
        ))]
        await app.watch._dispatch(execution(".2", ".2", ".2", 20, 102))
        await asyncio.gather(*app.watch._add_checks.values())
        await asyncio.gather(*app._add_edits)
        assert app.book.latest_card().quantity == Decimal(expected_qty)
        assert all("已加仓" not in body["text"] for _, body in messages(store))
        await app.telegram._client.aclose()

    asyncio.run(run())


def test_unconfirmed_size_cannot_replace_deleted_message(tmp_path, monkeypatch):
    monkeypatch.setattr("trade_relay.app.POSITION_EDIT_DELAY", 0)
    monkeypatch.setattr("trade_relay.app.ADD_EDIT_RETRIES", ())

    async def run():
        app, store = make_app(tmp_path)
        await app.watch._dispatch(account("1", "100", 10))
        app.telegram._edit = AsyncMock(side_effect=TelegramError("message to edit not found"))
        await app.watch._dispatch(account("1.2", "100", 20))
        await asyncio.gather(*app._add_edits)
        app.telegram._edit.assert_awaited_once()
        assert len(messages(store)) == 1
        await app.telegram._client.aclose()

    asyncio.run(run())
