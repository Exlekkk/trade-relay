"""Only confirmed additions are labeled on the original Telegram card. All transports are fake."""

import asyncio
import json
from decimal import Decimal

import pytest

from tests.test_live_events import account, fill, make_app, messages, trade
from trade_relay.binance_watch import parse_rest_position
from trade_relay.card import render_card
from trade_relay.models import CardStatus, TradeCardState
from trade_relay.telegram_out import TelegramError


def test_add_reduce_add_close_and_reopen_keep_one_main_card(tmp_path):
    async def run():
        app, store = make_app(tmp_path)
        send = app.watch._dispatch
        await send(account("-1", "30000", 60000, "SHORT"))
        await send(fill(".4", "30006", 120000, 2, "SELL", "SHORT"))
        await send(account("-1.4", "30001.66666667", 120000, "SHORT"))
        await send(account("-1.4", "30001.66666667", 120000, "SHORT"))
        await send(account("-1.2", "30001.66666667", 180000, "SHORT"))
        await send(fill(".1", "29980", 240000, 4, "SELL", "SHORT"))
        await send(account("-1.3", "29999.9", 240000, "SHORT"))
        calls = messages(store)
        assert [method for method, _ in calls] == ["sendMessage"] + ["editMessageText"] * 3
        assert all(body["message_id"] == 100 for _, body in calls[1:])
        assert "30001.67" in calls[1][1]["text"] and "30001.666" not in calls[1][1]["text"]
        assert "已减仓" in calls[2][1]["text"]
        text = calls[-1][1]["text"]
        for _, body in calls:
            assert all(v not in body["text"] for v in ("次）", "累计加仓", "本次加仓", "+0.", "笔"))
        assert "已加仓" in text and "当前持仓  1.3 BTC" in text
        assert len(text.splitlines()) == 5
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
        assert "加仓" not in main[1]["text"] and "累计平仓  1.5 BTC" in main[1]["text"]
        assert notice[0] == "sendMessage" and "β" in notice[1]["text"]
        assert "加仓" not in notice[1]["text"] and "累计平仓  1.5 BTC" in notice[1]["text"]
        await send(account("-.7", "29000", 360000, "SHORT"))
        await send(fill(".1", "29000", 420000, 7, "SELL", "SHORT"))
        await send(account("-.8", "29000", 420000, "SHORT"))
        assert messages(store)[-1][1]["message_id"] == 102
        assert "+0.4 BTC" not in messages(store)[-1][1]["text"]
        await app.telegram._client.aclose()
    asyncio.run(run())


@pytest.mark.parametrize("same_position", [True, False])
def test_cold_start_discards_legacy_breakdown_and_keeps_anchor(tmp_path, same_position):
    async def run():
        app, _ = make_app(tmp_path)
        await app.watch._dispatch(account("1", "10", 1))
        await app.telegram._client.aclose()
        path = tmp_path / "state.json"
        state = json.loads(path.read_text())
        state["additions"] = {"BTCUSDT:BOTH": {
            "count": 1, "total": ".4", "at": 2, "amount": "1.4", "recent": [[2, ".4"]],
        }}
        path.write_text(json.dumps(state))

        app, store = make_app(tmp_path)
        snapshot = parse_rest_position(dict(
            symbol="BTCUSDT", positionSide="BOTH", positionAmt="1.400", entryPrice="11",
            updateTime=2 if same_position else 3,
        ))
        app.client.snapshot.return_value = ([], [snapshot])
        await app.watch.refresh_snapshot()
        assert not messages(store)
        t = app.watch._snapshot_floor + 1
        await app.watch._dispatch(fill(".1", "26", t, 5))
        await app.watch._dispatch(account("1.5", "12", t))
        [(method, body)] = messages(store)
        assert method == "editMessageText" and body["message_id"] == 100
        assert "已加仓" in body["text"] and "当前持仓  1.5 BTC" in body["text"]
        assert "+0." not in body["text"] and "累计加仓" not in body["text"]
        assert "additions" not in json.loads(path.read_text())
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
        await send(fill(".4", "11", 2, 2))
        await send(account("1.4", "11", 2))
        await asyncio.gather(*app._add_edits)
        app.telegram._edit = fail_once
        await send(fill(".1", "12", 3, 3))
        await send(account("1.5", "12", 3))
        await send(fill(".2", "13", 4, 4))
        await send(account("1.7", "13", 4))
        await asyncio.gather(*app._add_edits)
        assert [m for m, _ in messages(store)] == ["sendMessage", "editMessageText", "editMessageText"]
        text = messages(store)[-1][1]["text"]
        assert "当前持仓  1.7 BTC" in text and "已加仓" in text
        await app.telegram._client.aclose()
    asyncio.run(run())


def test_many_adds_after_pause_stay_compact(tmp_path):
    async def run():
        app, store = make_app(tmp_path)
        send = app.watch._dispatch
        await send(account("1", "10", 1))
        await app.handle_control_command("stop", 42)
        await send(fill(".5", "10", 2, 2))
        await send(account("1.5", "10", 2))
        app.client.snapshot.return_value = ([], list(app.book.positions.values()))
        await app.handle_control_command("update", 42)
        for i in range(1, 14):
            await send(fill("1", "10", app.watch._snapshot_floor + i, i + 10))
            await send(account(str(Decimal("1.5") + i), "10", app.watch._snapshot_floor + i))
        body = messages(store)[-1][1]
        assert body["message_id"] == 102  # /update explicitly requested a new main card
        assert "当前持仓  14.5 BTC" in body["text"] and "已加仓" in body["text"]
        assert len(body["text"].splitlines()) == 5
        assert "+" not in body["text"] and "次" not in body["text"]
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
