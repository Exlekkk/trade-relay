"""Addition history stays on the original Telegram card. All transports are fake."""

import asyncio
from decimal import Decimal

import pytest

from tests.test_live_events import account, make_app, messages, trade
from trade_relay.binance_watch import parse_rest_position
from trade_relay.card import render_card
from trade_relay.models import CardStatus, TradeCardState
from trade_relay.telegram_out import TelegramError


def test_add_reduce_add_close_and_reopen_keep_one_main_card(tmp_path):
    async def run():
        app, store = make_app(tmp_path)
        send = app.watch._dispatch
        await send(account("-1", "30000", 60000, "SHORT"))
        await send(account("-1.4", "30001.66666667", 120000, "SHORT"))
        await send(account("-1.4", "30001.66666667", 120000, "SHORT"))
        await send(account("-1.2", "30001.66666667", 180000, "SHORT"))
        await send(account("-1.3", "29999.9", 240000, "SHORT"))
        calls = messages(store)
        assert [method for method, _ in calls] == ["sendMessage"] + ["editMessageText"] * 3
        assert all(body["message_id"] == 100 for _, body in calls[1:])
        assert "30001.67" in calls[1][1]["text"] and "30001.666" not in calls[1][1]["text"]
        assert "+0.4 BTC" in calls[2][1]["text"]
        text = calls[-1][1]["text"]
        assert "01-01 08:02  +0.4 BTC" in text and "01-01 08:04  +0.1 BTC" in text
        assert "累计加仓  +0.5 BTC（2次）" in text and "当前持仓  1.3 BTC" in text
        assert "开仓均价  29999.90" in text
        app.client.account_trades.return_value = [
            trade(i, i * 60000, side, qty, "30000", ps="SHORT")
            for i, (side, qty) in enumerate([
                ("SELL", "1"), ("SELL", ".4"), ("BUY", ".2"), ("SELL", ".1"), ("BUY", "1.3")
            ], 1)
        ]
        await send(account("0", "0", 300000, "SHORT"))
        main, notice = messages(store)[-2:]
        assert main[0] == "editMessageText" and main[1]["message_id"] == 100
        assert "累计加仓" in main[1]["text"] and "累计平仓  1.5 BTC" in main[1]["text"]
        assert notice[0] == "sendMessage" and "β" in notice[1]["text"]
        assert "加仓" not in notice[1]["text"] and "累计平仓  1.5 BTC" in notice[1]["text"]
        await send(account("-.7", "29000", 360000, "SHORT"))
        await send(account("-.8", "29000", 420000, "SHORT"))
        assert messages(store)[-1][1]["message_id"] == 102
        assert "+0.4 BTC" not in messages(store)[-1][1]["text"]
        await app.telegram._client.aclose()
    asyncio.run(run())


@pytest.mark.parametrize("same_position", [True, False])
def test_cold_start_only_restores_matching_open_position(tmp_path, same_position):
    async def run():
        app, _ = make_app(tmp_path)
        await app.watch._dispatch(account("1", "10", 1))
        await app.watch._dispatch(account("1.4", "11", 2))
        await app.telegram._client.aclose()

        app, store = make_app(tmp_path)
        snapshot = parse_rest_position(dict(
            symbol="BTCUSDT", positionSide="BOTH", positionAmt="1.400", entryPrice="11",
            updateTime=2 if same_position else 3,
        ))
        app.client.snapshot.return_value = ([], [snapshot])
        await app.watch.refresh_snapshot()
        assert not messages(store)
        await app.watch._dispatch(account("1.5", "12", app.watch._snapshot_floor + 1))
        [(method, body)] = messages(store)
        assert method == "editMessageText" and body["message_id"] == 100
        assert ("+0.4 BTC" in body["text"]) == same_position
        assert "+0.1 BTC" in body["text"]
        await app.telegram._client.aclose()
    asyncio.run(run())


def test_retry_does_not_send_another_message_or_overwrite_newer_size(tmp_path, monkeypatch):
    monkeypatch.setattr("trade_relay.app.ADD_EDIT_RETRIES", (0,))
    async def run():
        app, store = make_app(tmp_path)
        send = app.watch._dispatch
        await send(account("1", "10", 1))
        original_edit = app.telegram._edit

        async def fail_once(*args):
            app.telegram._edit = original_edit
            raise TelegramError("temporary failure")

        app.telegram._edit = fail_once
        await send(account("1.4", "11", 2))
        await asyncio.gather(*app._add_edits)
        app.telegram._edit = fail_once
        await send(account("1.5", "12", 3))
        await send(account("1.7", "13", 4))
        await asyncio.gather(*app._add_edits)
        assert [m for m, _ in messages(store)] == ["sendMessage", "editMessageText", "editMessageText"]
        text = messages(store)[-1][1]["text"]
        assert "当前持仓  1.7 BTC" in text and "累计加仓  +0.7 BTC（3次）" in text
        await app.telegram._client.aclose()
    asyncio.run(run())


def test_history_is_bounded_and_not_replayed_from_pause(tmp_path):
    async def run():
        app, store = make_app(tmp_path)
        send = app.watch._dispatch
        await send(account("1", "10", 1))
        await app.handle_control_command("stop", 42)
        await send(account("1.5", "10", 2))
        app.client.snapshot.return_value = ([], list(app.book.positions.values()))
        await app.handle_control_command("update", 42)
        for i in range(1, 14):
            await send(account(str(Decimal("1.5") + i), "10", app.watch._snapshot_floor + i))
        body = messages(store)[-1][1]
        assert body["message_id"] == 102  # /update explicitly requested a new main card
        assert "累计加仓  +13 BTC（13次，仅列最近10次）" in body["text"]
        assert body["text"].count("+1 BTC") == 10
        assert "+0.5 BTC" not in body["text"]
        await app.telegram._client.aclose()
    asyncio.run(run())


@pytest.mark.parametrize("symbol,price,expected", [
    ("BTCUSDT", "45000.125", "45000.13"),
    ("BTCUSDC", "45000", "45000.00"),
    ("XRPUSDT", "0.00123456", "0.00123456"),
])
def test_average_rounding_only_affects_btc_display(symbol, price, expected):
    card = TradeCardState(symbol + ":BOTH", symbol, "BOTH", "LONG", CardStatus.FILLED,
                          filled_entry=Decimal(price))
    assert "开仓均价  " + expected + "\n" in render_card(card)
    assert card.filled_entry == Decimal(price)
