"""All accounting checks use synthetic fills and offline transports."""
import asyncio
from dataclasses import replace
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from tests.test_live_events import account, fill, make_app, messages, trade
from trade_relay.binance_watch import BinanceReadClient, BinanceReadError
from trade_relay.card import render_card
from trade_relay.models import CardStatus, CloseLedger, Position, TradeCardState
from trade_relay.settlement import IncompleteClose, reconcile_close


def closing(ps="BOTH", side="LONG", quantity="2"):
    return TradeCardState(
        "BTCUSDT:" + ps, "BTCUSDT", ps, side, CardStatus.CLOSED,
        opened_event_time=10000, updated_event_time=20000, quantity=D(quantity),
        realized_pnl=D("12345"), ledger=CloseLedger(),
    )


def flow(value, ident=1, typ="FUNDING_FEE", **kw):
    return dict(symbol="BTCUSDT", time=15000, asset="USDT", tranId=ident,
                incomeType=typ, income=value, **kw)


def client(rows, income=()):
    receipt = [dict(symbol="BTCUSDT", time=r["time"], incomeType="REALIZED_PNL", tradeId=str(r["id"]))
               for r in rows if r["realizedPnl"] != "0"]
    return SimpleNamespace(account_trades=AsyncMock(return_value=rows),
                           income_history=AsyncMock(return_value=list(income) + receipt),
                           position_risk=AsyncMock(return_value=[]))


def test_complete_cycle_deduplicates_trades_and_uses_only_signed_adjustments():
    rows = [
        trade(10, 10000, "BUY", "2", "100", fee=".15"),
        trade(11, 12000, "SELL", "1", "110", "10", ".05"),
        trade(12, 14000, "BUY", "1", "104", fee=".05"),
        trade(13, 19999, "SELL", ".5", "115", "6.5", ".02", oid=42),
        trade(14, 20000, "SELL", "1.5", "115", "19.5", ".08", oid=42),
    ]
    other = [trade(9, 9990, "SELL", ".5", "101", "12"),
             trade(15, 20001, "BUY", ".3", "115"),
             trade(16, 20002, "SELL", ".3", "117", ".6"),
             dict(rows[0], symbol="ETHUSDT", qty="9")]
    flows = [flow("-.25"), flow("-.25"), flow(".10", 2),
             flow("-1", 3, "INSURANCE_CLEAR", tradeId="13"),
             flow("36", 4, "REALIZED_PNL"), flow("-.35", 5, "COMMISSION"),
             dict(flow("-120", 6), symbol="ETHUSDT"), dict(flow("50", 7), time=9999)]
    reader = client(list(reversed(rows + rows + other)), flows)
    card = asyncio.run(reconcile_close(reader, closing()))
    assert card.ledger == CloseLedger(D("36"), D(".35"), D("-.15"), D("-1"))
    assert card.realized_pnl == D("34.50")
    assert (card.quantity, card.filled_close) == (3, D("113.33333333"))
    assert card.filled_entry == D("101.33333333")
    assert card.opened_event_time == 10000 and card.updated_event_time == 20000
    reader.income_history.assert_awaited_once_with("BTCUSDT", 10000, 22000)
    for is_notice in (False, True):
        text = render_card(card, closed_notice=is_notice)
        assert "累计平仓  3 BTC" in text and "净盈亏    +34.50 USDT" in text
        assert "12345" not in text and "平仓均价  113.33333333" in text


@pytest.mark.parametrize("ps", ["SHORT", "BOTH"])
def test_short_position_with_positive_funding_and_net_loss(ps):
    trades = [trade(1, 10000, "SELL", "2", "100", fee=".4", ps=ps),
              trade(2, 20000, "BUY", "2", "99.9", ".20", ".4", ps)]
    reader = client(trades, [flow(".1")])
    result = asyncio.run(reconcile_close(reader, closing(ps, "SHORT")))
    assert result.ledger.net == D("-.50")
    assert "🔴" in render_card(result, closed_notice=True)


def test_no_opening_timestamp_recovers_known_trade_after_restart():
    rows = [trade(1, 10000, "BUY", "2", "100"),
            trade(2, 19998, "SELL", "1.8", "101", "1.8"),
            trade(3, 19999, "SELL", ".2", "101", ".2")]
    card = replace(closing(quantity=".2"), opened_event_time=0)
    result = asyncio.run(reconcile_close(client(rows), card))
    assert result.realized_pnl == 2 and result.quantity == 2
    assert result.opened_event_time == 10000


@pytest.mark.parametrize("condition", [
    "exit missing", "entry missing", "less than observed", "wrong time", "wrong order", "conflicting id",
    "wrong leg", "wrong opening", "wrong side", "missing trade commission", "non-finite"
])
def test_unverifiable_history_cannot_publish_a_number(condition):
    rows = [trade(1, 10000, "BUY", "2", "100"),
            trade(2, 20000, "SELL", "2", "101", "2")]
    card = closing()
    if condition == "exit missing":
        rows[1]["qty"] = "1.8"
    if condition == "entry missing":
        rows.pop(0)
    if condition == "less than observed":
        card.quantity = D(3)
    if condition == "wrong time":
        rows[1]["time"] = 17000
    if condition == "wrong order":
        card.close_order_id = 78
    if condition == "conflicting id":
        rows.append(dict(rows[1], qty="2.1"))
    if condition == "wrong leg":
        rows[0]["positionSide"] = "SHORT"
    if condition == "wrong opening":
        rows[0]["time"] = 6000
    if condition == "wrong side":
        rows[0]["side"] = "SELL"
    if condition == "missing trade commission":
        del rows[0]["commission"]
    if condition == "non-finite":
        rows[1]["realizedPnl"] = "NaN"
    with pytest.raises((IncompleteClose, KeyError)):
        asyncio.run(reconcile_close(client(rows), card))
    text = render_card(card)
    assert "待核对" in text and "12345" not in text


def test_non_usdt_fee_never_subtracted_as_usdt():
    reader = client([dict(trade(1, 10000, "BUY", "2", "100", fee=".03"), commissionAsset="BNB"),
                     trade(2, 20000, "SELL", "2", "101", "2")])
    card = asyncio.run(reconcile_close(reader, closing()))
    assert card.ledger.gross == 2 and card.ledger.net is None
    assert "毛盈亏" in render_card(card) and "净盈亏    待核对" in render_card(card)


@pytest.mark.parametrize("state", ["concurrent", "later", "still open"])
def test_symbol_funding_is_not_borrowed_from_other_hedge_leg(state):
    rows = [trade(1, 10000, "BUY", "2", "100", ps="LONG"),
            trade(2, 20000, "SELL", "2", "101", "2", ps="LONG")]
    if state != "still open":
        opened = 16000 if state == "later" else 14000
        rows += [trade(3, opened, "SELL", "3", "90", ps="SHORT"),
                 trade(4, 19000, "BUY", "3", "90", ps="SHORT")]
    reader = client(rows, [flow(".5")])
    if state == "still open":
        reader.position_risk.return_value = [Position("BTCUSDT", "SHORT", D(-3), D(90))]
    result = asyncio.run(reconcile_close(reader, closing("LONG")))
    assert result.ledger.net == (D("2.5") if state == "later" else None)


@pytest.mark.parametrize("flat_first", [True, False])
def test_split_close_same_order_even_if_final_fill_is_late(tmp_path, flat_first):
    async def run():
        app, store = make_app(tmp_path)
        send = app.watch._dispatch
        app.client.account_trades.return_value = [
            trade(1, 10000, "BUY", "2", "100", fee=".1"),
            trade(2, 19998, "SELL", "1.8", "111", "19.8", ".09", oid=22),
            trade(3, 19999, "SELL", ".2", "111", "2.2", ".01", oid=22),
        ]
        app.client.income_history.return_value = [flow("-.5"), flow("2.2", 2, "REALIZED_PNL", tradeId="3")]
        await send(account("2", "100", 10000))
        first = fill("1.8", "111", 19998, 22, "SELL", reduce=True, pnl="19.8")
        first["o"].update(q="2", X="PARTIALLY_FILLED")
        await send(first)
        await send(account(".2", "100", 19998))
        last = fill(".2", "111", 19999, 22, "SELL", reduce=True, pnl="2.2")
        last["o"].update(q="2", z="2")
        flat = account("0", "0", 20000)
        for event in ([flat, last] if flat_first else [last, flat]):
            await send(event)
        await send(last)
        await send(flat)
        closes = [(m, b["text"]) for m, b in messages(store) if "已平仓" in b["text"]]
        assert [m for m, _ in closes] == ["editMessageText", "sendMessage"]
        for _, text in closes:
            assert "累计平仓  2 BTC" in text and "平仓均价  111" in text
            assert "+21.30 USDT" in text and "19.80" not in text
        assert app.book.get_card("BTCUSDT:BOTH").quantity == 2
        assert app.book.get_card("BTCUSDT:BOTH").realized_pnl == D("21.30")
        await app.telegram._client.aclose()
    asyncio.run(run())


def test_retry_edits_only_original_pair_after_reopen(tmp_path, monkeypatch):
    monkeypatch.setattr("trade_relay.app.SETTLEMENT_RETRIES", (0,))
    async def run():
        app, store = make_app(tmp_path)
        send = app.watch._dispatch
        gate = asyncio.Event()

        async def history(*args):
            if app.client.account_trades.await_count == 1:
                raise BinanceReadError("temporarily unavailable")
            await gate.wait()
            return [trade(1, 10000, "BUY", "2", "100"), trade(2, 20000, "SELL", "2", "104", "8")]

        app.client.account_trades.side_effect = history
        app.client.income_history.return_value = [flow("8", 2, "REALIZED_PNL", tradeId="2")]
        await send(account("2", "100", 10000))
        await send(account("0", "0", 20000))
        assert "待核对" in messages(store)[-1][1]["text"]
        await send(account("3", "101", 21000))
        gate.set()
        await asyncio.gather(*app._settlements)
        assert app.telegram.message_id_for("BTCUSDT:BOTH") == 102
        assert app.book.get_card("BTCUSDT:BOTH").status == CardStatus.FILLED
        updated = messages(store)[-2:]
        assert all(m == "editMessageText" and "+8.00 USDT" in b["text"] for m, b in updated)
        assert [b["message_id"] for _, b in updated] == [100, 101]
        await app.telegram._client.aclose()
    asyncio.run(run())


def test_history_paths_signed_get_pagination_and_ambiguous_single_timestamp():
    async def run():
        calls = []
        def handler(request):
            q = request.url.params
            assert request.method == "GET"
            assert request.headers["X-MBX-APIKEY"] == "demo"
            assert "signature" in q and "timestamp" in q and q["symbol"] == "BTCUSDT"
            calls.append((request.url.path, int(q["startTime"]), int(q["endTime"])))
            return httpx.Response(200, json=[{}] * (1000 if len(calls) in (1, 5) else 1))

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            api = BinanceReadClient("demo", "secret", client=http)
            assert len(await api.account_trades("BTCUSDT", 10, 19)) == 2
            await api.income_history("BTCUSDT", 10, 19)
            assert set(calls[:3]) == {("/fapi/v1/userTrades", 10, 19),
                                      ("/fapi/v1/userTrades", 10, 14), ("/fapi/v1/userTrades", 15, 19)}
            assert calls[3] == ("/fapi/v1/income", 10, 19)
            with pytest.raises(BinanceReadError):
                await api.account_trades("BTCUSDT", 10, 10)
    asyncio.run(run())


def test_income_lag_does_not_turn_missing_funding_into_zero(tmp_path, monkeypatch):
    monkeypatch.setattr("trade_relay.app.SETTLEMENT_RETRIES", (0,))
    async def run():
        app, store = make_app(tmp_path)
        app.client.account_trades.return_value = [
            trade(1, 10000, "BUY", "2", "100", fee=".10"),
            trade(2, 20000, "SELL", "2", "101", "2", ".10"),
        ]
        app.client.income_history.side_effect = [
            [flow("-.10", 2, "COMMISSION", tradeId="1")],
            [flow("-.50"), flow("2", 3, "REALIZED_PNL", tradeId="2")],
        ]
        await app.watch._dispatch(account("2", "100", 10000))
        await app.watch._dispatch(account("0", "0", 20000))
        notice = messages(store)[-1][1]["text"]
        assert "待核对" in notice and "+1.80" not in notice
        await asyncio.gather(*app._settlements)
        assert "+1.30 USDT" in messages(store)[-1][1]["text"]
        assert [m for m, _ in messages(store)].count("sendMessage") == 2
        await app.telegram._client.aclose()
    asyncio.run(run())


def test_audit_reads_existing_config_without_group_or_state_access(monkeypatch, tmp_path, capsys):
    from trade_relay import check_close
    from tests.test_app import _config
    reader = client([trade(1, 10000, "BUY", "2", "100", fee=".25"),
                     trade(2, 20000, "SELL", "2", "102", "4", ".25")], [flow(".20")])
    reader.aclose = AsyncMock()
    monkeypatch.setattr(check_close, "load_config", lambda _: _config(tmp_path))
    monkeypatch.setattr(check_close, "BinanceReadClient", lambda *a, **k: reader)
    args = SimpleNamespace(env_file=None, timezone="Asia/Shanghai", symbol="BTCUSDT", side="LONG",
                           opened="1970-01-01 08:00:10", closed="1970-01-01 08:00:20")
    assert asyncio.run(check_close.check(args)) == 0
    output = capsys.readouterr().out
    assert "毛盈亏 +4.00" in output and "净盈亏 +3.70" in output
    assert "demo" not in output and not list(tmp_path.iterdir())
    reader.aclose.assert_awaited_once()
