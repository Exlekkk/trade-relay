"""Card rendering: compact Chinese text and status labels."""

from __future__ import annotations

from decimal import Decimal

from trade_relay.card import (
    CLOSE_NOTICE_TAG,
    MAIN_CARD_TAG,
    TAG_GAP,
    display_realized_pnl,
    fallback_realized_pnl,
    format_hold_duration,
    format_open_qty,
    format_realized_pnl,
    base_asset,
    render_card,
    title_with_tag,
)
from trade_relay.models import CardStatus, TradeCardState


# 2026-11-27 13:25 Asia/Shanghai
TS_1325 = 1795757100000
# 2026-11-27 13:28 Asia/Shanghai
TS_1328 = 1795757280000
# 2026-11-27 13:40 Asia/Shanghai
TS_1340 = 1795758000000


def _card(**overrides: object) -> TradeCardState:
    values: dict = dict(
        key="BTCUSDT:BOTH",
        symbol="BTCUSDT",
        position_side="BOTH",
        side="LONG",
        status=CardStatus.PLANNED,
        planned_entry=Decimal("61696.1"),
        previous_planned_entry=None,
        filled_entry=None,
        quantity=Decimal("0.01"),
        notional=Decimal("616.961"),
        stop_loss=None,
        take_profit=None,
        working_close=None,
        previous_close=None,
        filled_close=None,
        close_kind=None,
        realized_pnl=None,
        updated_event_time=TS_1325,
    )
    values.update(overrides)
    return TradeCardState(**values)


def _title(text: str, *, notice: bool = False) -> str:
    tag = CLOSE_NOTICE_TAG if notice else MAIN_CARD_TAG
    return title_with_tag(text, tag)


def render(card: TradeCardState, **kwargs: object) -> str:
    return render_card(card, **kwargs)  # type: ignore[arg-type]


def test_new_limit_entry_card() -> None:
    text = render(_card())
    assert text == (
        f"{_title('📌 BTCUSDT  做多 · 开单')}\n"
        "\n"
        "挂单开仓  61696.1\n"
        "开仓量    0.01 BTC\n"
        "update 11-27 13:25"
    )


def test_entry_amend_shows_previous_price() -> None:
    text = render(
        _card(
            status=CardStatus.AMENDED,
            planned_entry=Decimal("61500"),
            previous_planned_entry=Decimal("61696.1"),
            updated_event_time=TS_1328,
        )
    )
    assert text == (
        f"{_title('📌 BTCUSDT  做多 · 已改价')}\n"
        "\n"
        "挂单开仓  61500\n"
        "改前      61696.1\n"
        "开仓量    0.01 BTC\n"
        "update 11-27 13:28"
    )


def test_filled_card_shows_average_entry() -> None:
    text = render(
        _card(
            status=CardStatus.FILLED,
            planned_entry=None,
            filled_entry=Decimal("61696.1"),
            updated_event_time=TS_1340,
        )
    )
    assert text == (
        f"{_title('✅ BTCUSDT  做多 · 已开仓')}\n"
        "\n"
        "开仓均价  61696.10\n"
        "开仓量    0.01 BTC\n"
        "update 11-27 13:40"
    )
    assert "（成交均价）" not in text
    assert "挂单开仓" not in text
    assert "涨跌" not in text


def test_close_working_and_amended_and_closed_labels() -> None:
    hanging = render(
        _card(
            status=CardStatus.CLOSE_WORKING,
            planned_entry=None,
            filled_entry=Decimal("61696.1"),
            working_close=Decimal("62367.7"),
        )
    )
    assert hanging == (
        f"{_title('🎯 BTCUSDT  做多 · 已挂平仓')}\n"
        "\n"
        "开仓均价  61696.10\n"
        "平仓挂单  62367.7\n"
        "开仓量    0.01 BTC\n"
        "update 11-27 13:25"
    )

    amended = render(
        _card(
            status=CardStatus.CLOSE_AMENDED,
            planned_entry=None,
            filled_entry=Decimal("61696.1"),
            working_close=Decimal("62500"),
            previous_close=Decimal("62367.7"),
        )
    )
    assert amended == (
        f"{_title('🎯 BTCUSDT  做多 · 已改平仓')}\n"
        "\n"
        "开仓均价  61696.10\n"
        "平仓挂单  62500\n"
        "改前      62367.7\n"
        "开仓量    0.01 BTC\n"
        "update 11-27 13:25"
    )

    reduced = render(
        _card(
            status=CardStatus.REDUCED,
            planned_entry=None,
            filled_entry=Decimal("61696.1"),
            working_close=Decimal("62367.7"),
        )
    )
    assert reduced == (
        f"{_title('✂️ BTCUSDT  做多 · 已减仓')}\n"
        "\n"
        "开仓均价  61696.10\n"
        "平仓挂单  62367.7\n"
        "开仓量    0.01 BTC\n"
        "update 11-27 13:25"
    )
    assert "涨跌" not in reduced
    assert "收益" not in reduced

    canceled = render(_card(status=CardStatus.CANCELED))
    assert canceled == (
        f"{_title('❌ BTCUSDT  做多 · 已撤单')}\n"
        "\n"
        "挂单开仓  61696.1\n"
        "开仓量    0.01 BTC\n"
        "update 11-27 13:25"
    )


def test_closed_prefers_exchange_realized_pnl() -> None:
    text = render(
        _card(
            status=CardStatus.CLOSED,
            planned_entry=None,
            filled_entry=Decimal("61696.1"),
            filled_close=Decimal("62367.7"),
            close_kind="limit",
            realized_pnl=Decimal("67.16"),
        )
    )
    assert text == (
        f"{_title('📈 BTCUSDT  做多 · 已平仓')}\n"
        "\n"
        "开仓均价  61696.10\n"
        "平仓价    62367.7（限价）\n"
        "开仓量    0.01 BTC\n"
        "收益      +67.16 USDT\n"
        "update 11-27 13:25"
    )
    assert "涨跌" not in text
    assert "数量" not in text


def test_closed_fallback_formula_when_rp_missing() -> None:
    long_loss = render(
        _card(
            status=CardStatus.CLOSED,
            planned_entry=None,
            filled_entry=Decimal("61696.1"),
            filled_close=Decimal("61280"),
            close_kind="market",
        )
    )
    assert long_loss == (
        f"{_title('📉 BTCUSDT  做多 · 已平仓')}\n"
        "\n"
        "开仓均价  61696.10\n"
        "平仓价    61280（市价）\n"
        "开仓量    0.01 BTC\n"
        "收益      -4.16 USDT\n"
        "update 11-27 13:25"
    )
    assert "涨跌" not in long_loss
    assert "数量" not in long_loss

    short_loss = render(
        _card(
            side="SHORT",
            status=CardStatus.CLOSED,
            planned_entry=None,
            filled_entry=Decimal("61696.1"),
            filled_close=Decimal("62367.7"),
            close_kind="market",
        )
    )
    assert short_loss == (
        f"{_title('📉 BTCUSDT  做空 · 已平仓')}\n"
        "\n"
        "开仓均价  61696.10\n"
        "平仓价    62367.7（市价）\n"
        "开仓量    0.01 BTC\n"
        "收益      -6.72 USDT\n"
        "update 11-27 13:25"
    )


def test_closed_flat_uses_neutral_emoji() -> None:
    text = render(
        _card(
            status=CardStatus.CLOSED,
            planned_entry=None,
            filled_entry=Decimal("61696.1"),
            filled_close=Decimal("61696.1"),
            close_kind="limit",
        )
    )
    assert text == (
        f"{_title('➖ BTCUSDT  做多 · 已平仓')}\n"
        "\n"
        "开仓均价  61696.10\n"
        "平仓价    61696.1（限价）\n"
        "开仓量    0.01 BTC\n"
        "收益      +0.00 USDT\n"
        "update 11-27 13:25"
    )


def test_closed_omits_price_and_pnl_when_unknown() -> None:
    text = render(
        _card(
            status=CardStatus.CLOSED,
            planned_entry=None,
            filled_entry=Decimal("61696.1"),
            quantity=None,
            filled_close=None,
            close_kind=None,
        )
    )
    assert text == (
        f"{_title('➖ BTCUSDT  做多 · 已平仓')}\n"
        "\n"
        "开仓均价  61696.10\n"
        "update 11-27 13:25"
    )
    assert "平仓价" not in text
    assert "收益" not in text
    assert "涨跌" not in text


def test_working_close_omits_unrealized_pnl() -> None:
    hanging = render(
        _card(
            status=CardStatus.CLOSE_WORKING,
            planned_entry=None,
            filled_entry=Decimal("61696.1"),
            working_close=Decimal("62367.7"),
            realized_pnl=Decimal("67.16"),
        )
    )
    assert "平仓挂单  62367.7\n" in hanging
    assert "涨跌" not in hanging
    assert "收益" not in hanging


def test_close_pnl_omitted_without_enough_data() -> None:
    hanging = render(
        _card(
            status=CardStatus.CLOSE_WORKING,
            planned_entry=None,
            filled_entry=None,
            working_close=Decimal("62367.7"),
        )
    )
    assert "🎯 BTCUSDT  做多 · 已挂平仓" in hanging
    assert "平仓挂单  62367.7\n" in hanging
    assert "收益" not in hanging

    closed = render(
        _card(
            status=CardStatus.CLOSED,
            planned_entry=None,
            filled_entry=None,
            quantity=None,
            filled_close=Decimal("62367.7"),
            close_kind="limit",
        )
    )
    assert closed.startswith(_title("➖ BTCUSDT  做多 · 已平仓") + "\n")
    assert "➖ BTCUSDT  做多 · 已平仓" in closed
    assert "平仓价    62367.7（限价）\n" in closed
    assert "收益" not in closed
    assert "涨跌" not in closed


def test_short_working_close_omits_pnl() -> None:
    hanging = render(
        _card(
            side="SHORT",
            status=CardStatus.CLOSE_WORKING,
            planned_entry=None,
            filled_entry=Decimal("61696.1"),
            working_close=Decimal("61280"),
        )
    )
    assert hanging == (
        f"{_title('🎯 BTCUSDT  做空 · 已挂平仓')}\n"
        "\n"
        "开仓均价  61696.10\n"
        "平仓挂单  61280\n"
        "开仓量    0.01 BTC\n"
        "update 11-27 13:25"
    )
    assert "收益" not in hanging


def test_realized_pnl_helpers() -> None:
    entry = Decimal("61696.1")
    qty = Decimal("0.01")
    assert fallback_realized_pnl("LONG", entry, Decimal("62367.7"), qty) == Decimal("6.716")
    assert fallback_realized_pnl("SHORT", entry, Decimal("62367.7"), qty) == Decimal("-6.716")
    assert fallback_realized_pnl("LONG", entry, Decimal("61280"), None) is None
    assert fallback_realized_pnl("LONG", None, Decimal("62367.7"), qty) is None
    assert format_realized_pnl(Decimal("67.16")) == "+67.16 USDT"
    assert format_realized_pnl(Decimal("-4.161")) == "-4.16 USDT"
    assert format_realized_pnl(Decimal("0")) == "+0.00 USDT"
    prefer = _card(
        status=CardStatus.CLOSED,
        planned_entry=None,
        filled_entry=entry,
        filled_close=Decimal("62367.7"),
        realized_pnl=Decimal("67.16"),
    )
    assert display_realized_pnl(prefer) == Decimal("67.16")
    working = _card(
        status=CardStatus.CLOSE_WORKING,
        filled_entry=entry,
        working_close=Decimal("62367.7"),
        realized_pnl=Decimal("67.16"),
    )
    assert display_realized_pnl(working) is None


def test_no_stop_line_when_none_and_no_placeholder_dashes() -> None:
    text = render(_card())
    assert "止损" not in text
    assert "止盈" not in text
    assert "—" not in text
    assert "状态：" not in text


def test_stop_loss_shown_only_when_present() -> None:
    text = render(_card(stop_loss=Decimal("89200")))
    assert "止损      89200" in text
    assert "止盈" not in text
    assert "涨跌" not in text
    assert "收益" not in text


def test_quantity_hidden_by_default() -> None:
    text = render(_card())
    assert "开仓量    0.01 BTC" in text
    assert "数量" not in text
    assert "名义价值" not in text
    text_on = render(_card(), show_size=True, show_notional=True)
    assert "开仓量    0.01 BTC" in text_on
    assert "数量      0.01" in text_on
    assert "名义价值  616.961 USDT" in text_on


def test_html_special_characters_in_symbol_are_escaped() -> None:
    text = render(_card(symbol="BTC<USDT>"))
    assert text.startswith(_title("📌 BTC&lt;USDT&gt;  做多 · 开单") + "\n")
    assert "📌 BTC&lt;USDT&gt;  做多 · 开单" in text
    assert "<USDT>" not in text
    assert "做多" in text


def test_closed_notice_uses_brighter_emoji_and_same_tag() -> None:
    profit = render(
        _card(
            status=CardStatus.CLOSED,
            planned_entry=None,
            filled_entry=Decimal("61696.1"),
            filled_close=Decimal("62367.7"),
            close_kind="limit",
            realized_pnl=Decimal("67.16"),
        ),
        closed_notice=True,
    )
    assert profit == (
        f"{_title('🟢 BTCUSDT  做多 · 已平仓', notice=True)}\n"
        "\n"
        "开仓均价  61696.10\n"
        "平仓价    62367.7（限价）\n"
        "开仓量    0.01 BTC\n"
        "收益      +67.16 USDT\n"
        "update 11-27 13:25"
    )

    loss = render(
        _card(
            status=CardStatus.CLOSED,
            planned_entry=None,
            filled_entry=Decimal("61696.1"),
            filled_close=Decimal("61280"),
            close_kind="market",
        ),
        closed_notice=True,
    )
    assert loss == (
        f"{_title('🔴 BTCUSDT  做多 · 已平仓', notice=True)}\n"
        "\n"
        "开仓均价  61696.10\n"
        "平仓价    61280（市价）\n"
        "开仓量    0.01 BTC\n"
        "收益      -4.16 USDT\n"
        "update 11-27 13:25"
    )

    flat = render(
        _card(
            status=CardStatus.CLOSED,
            planned_entry=None,
            filled_entry=Decimal("61696.1"),
            filled_close=Decimal("61696.1"),
            close_kind="limit",
        ),
        closed_notice=True,
    )
    assert flat.startswith(_title("⚪ BTCUSDT  做多 · 已平仓", notice=True) + "\n")
    assert "⚪ BTCUSDT  做多 · 已平仓" in flat
    assert "收益      +0.00 USDT" in flat



# 2026-11-27 14:49 Asia/Shanghai (13:25 + 1 hour 24 min)
TS_1449 = TS_1325 + 84 * 60 * 1000


def test_format_hold_duration() -> None:
    assert format_hold_duration(0, TS_1325) is None
    assert format_hold_duration(TS_1325, 0) is None
    assert format_hold_duration(TS_1449, TS_1325) is None
    assert format_hold_duration(TS_1325, TS_1325) == "不足1分"
    assert format_hold_duration(TS_1325, TS_1325 + 59_999) == "不足1分"
    assert format_hold_duration(TS_1325, TS_1325 + 24 * 60 * 1000) == "24分"
    assert format_hold_duration(TS_1325, TS_1449) == "1小时24分"
    assert format_hold_duration(TS_1325, TS_1325 + 60 * 60 * 1000) == "1小时"
    assert format_hold_duration(TS_1325, TS_1325 + 26 * 60 * 60 * 1000 + 15 * 60 * 1000) == "1天2小时15分"
    assert format_hold_duration(TS_1325, TS_1325 + 24 * 60 * 60 * 1000) == "1天"


def test_hold_duration_only_on_close_notice() -> None:
    card = _card(
        status=CardStatus.CLOSED,
        planned_entry=None,
        filled_entry=Decimal("61696.1"),
        filled_close=Decimal("62367.7"),
        close_kind="limit",
        realized_pnl=Decimal("67.16"),
        opened_event_time=TS_1325,
        updated_event_time=TS_1449,
    )
    main = render(card)
    assert main == (
        f"{_title('📈 BTCUSDT  做多 · 已平仓')}\n"
        "\n"
        "开仓均价  61696.10\n"
        "平仓价    62367.7（限价）\n"
        "开仓量    0.01 BTC\n"
        "收益      +67.16 USDT\n"
        "update 11-27 14:49"
    )
    assert "持仓时间" not in main

    notice = render(card, closed_notice=True)
    assert notice == (
        f"{_title('🟢 BTCUSDT  做多 · 已平仓', notice=True)}\n"
        "\n"
        "开仓均价  61696.10\n"
        "平仓价    62367.7（限价）\n"
        "开仓量    0.01 BTC\n"
        "收益      +67.16 USDT\n"
        "持仓时间  1小时24分\n"
        "update 11-27 14:49"
    )


def test_close_notice_omits_hold_duration_without_open_time() -> None:
    text = render(
        _card(
            status=CardStatus.CLOSED,
            planned_entry=None,
            filled_entry=Decimal("61696.1"),
            filled_close=Decimal("62367.7"),
            close_kind="limit",
            realized_pnl=Decimal("67.16"),
        ),
        closed_notice=True,
    )
    assert "持仓时间" not in text


def test_close_notice_minutes_only_under_one_hour() -> None:
    text = render(
        _card(
            status=CardStatus.CLOSED,
            planned_entry=None,
            filled_entry=Decimal("61696.1"),
            filled_close=Decimal("62367.7"),
            close_kind="limit",
            realized_pnl=Decimal("67.16"),
            opened_event_time=TS_1325,
            updated_event_time=TS_1325 + 24 * 60 * 1000,
        ),
        closed_notice=True,
    )
    assert "持仓时间  24分" in text
    assert "小时" not in text.split("持仓时间", 1)[1].split("\n", 1)[0]


def test_open_statuses_never_show_hold_duration() -> None:
    filled = render(_card(status=CardStatus.FILLED, planned_entry=None, filled_entry=Decimal("61696.1"), opened_event_time=TS_1325))
    assert "持仓时间" not in filled


def test_tag_sits_on_the_title_line_after_a_gap() -> None:
    text = render(_card())
    first = text.split("\n", 1)[0]
    assert first == _title("📌 BTCUSDT  做多 · 开单")
    assert first.endswith(TAG_GAP + MAIN_CARD_TAG)
    assert "\u202b" not in text and "\u202c" not in text
    assert not text.startswith(MAIN_CARD_TAG + "\n")
    assert CLOSE_NOTICE_TAG not in text


def test_canceled_short_title_keeps_gap_before_tag() -> None:
    text = render(
        _card(
            status=CardStatus.CANCELED,
            side="SHORT",
            planned_entry=Decimal("61400"),
            quantity=Decimal("0.002"),
        )
    )
    assert text == (
        f"{_title('❌ BTCUSDT  做空 · 已撤单')}\n"
        "\n"
        "挂单开仓  61400\n"
        "开仓量    0.002 BTC\n"
        "update 11-27 13:25"
    )
    first = text.split("\n", 1)[0]
    assert "已撤单" in first
    assert first.endswith(TAG_GAP + MAIN_CARD_TAG)
    assert first.count("\n") == 0


def test_open_qty_formatting_and_base_asset() -> None:
    assert base_asset("BTCUSDT") == "BTC"
    assert base_asset("ETHUSDT") == "ETH"
    assert base_asset("1000PEPEUSDT") == "1000PEPE"
    assert format_open_qty(Decimal("0.002"), "BTCUSDT") == "0.002 BTC"
    assert format_open_qty(Decimal("0.010"), "BTCUSDT") == "0.01 BTC"
    assert format_open_qty(Decimal("0.002000"), "BTCUSDT") == "0.002 BTC"
    assert format_open_qty(Decimal("1.50"), "ETHUSDT") == "1.5 ETH"
    assert format_open_qty(None, "BTCUSDT") is None


def test_open_qty_omitted_when_missing() -> None:
    text = render(_card(quantity=None))
    assert "开仓量" not in text
    assert "挂单开仓  61696.1" in text
