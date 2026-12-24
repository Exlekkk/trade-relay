"""Read-only local check for a single closed position. No Telegram or state writes."""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from trade_relay.binance_watch import BinanceReadClient, BinanceReadError
from trade_relay.card import format_realized_pnl
from trade_relay.config import load_config
from trade_relay.models import CardStatus, TradeCardState, format_decimal
from trade_relay.settlement import IncompleteClose, reconcile_close


def _amount(value: Decimal | None) -> str:
    return "待核对" if value is None else format_realized_pnl(value)


async def check(args: argparse.Namespace) -> int:
    config = load_config(args.env_file)
    zone = ZoneInfo(args.timezone or config.display_tz)

    def millis(value: str) -> int:
        date = datetime.fromisoformat(value)
        if date.tzinfo is None:
            date = date.replace(tzinfo=zone)
        return int(date.timestamp() * 1000)

    opened, closed = millis(args.opened), millis(args.closed)
    if closed < opened:
        raise ValueError("Invalid time interval")
    client = BinanceReadClient(config.binance_api_key, config.binance_api_secret, fapi_base=config.fapi_base)
    card = TradeCardState(
        key="audit", symbol=args.symbol.upper(), position_side="AUTO", side=args.side,
        status=CardStatus.CLOSED, opened_event_time=opened, updated_event_time=closed,
    )
    try:
        result = await reconcile_close(client, card)
    finally:
        await client.aclose()
    ledger = result.ledger
    print(f"{result.symbol} {result.side}  累计平仓 {format_decimal(result.quantity)}")
    print(f"开仓均价 {format_decimal(result.filled_entry)}  平仓均价 {format_decimal(result.filled_close)}")
    print(f"毛盈亏 {_amount(ledger.gross)}")
    print(f"手续费 {_amount(-ledger.commission if ledger.commission is not None else None)}")
    print(f"资金费 {_amount(ledger.funding)}  清算调整 {_amount(ledger.clearing)}")
    print(f"净盈亏 {_amount(ledger.net)}")
    return 0 if ledger.net is not None else 2


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("symbol")
    parser.add_argument("side", choices=["LONG", "SHORT"])
    parser.add_argument("opened", help="YYYY-MM-DD HH:MM:SS")
    parser.add_argument("closed", help="YYYY-MM-DD HH:MM:SS")
    parser.add_argument("--timezone", help="Defaults to DISPLAY_TZ")
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    try:
        return asyncio.run(check(parser.parse_args()))
    except IncompleteClose as exc:
        print(f"未能唯一匹配完整仓位，请核对方向、时间和时区 ({exc})")
    except BinanceReadError as exc:
        # Show Binance's numeric error code but never request URLs or credentials.
        import re
        match = re.search(r"code=(-?\d+)", str(exc))
        code = f" ({match.group(1)})" if match else ""
        print(f"币安只读流水查询失败{code}，请检查读取权限和时间范围")
    except Exception as exc:
        print(f"暂时无法核对 ({type(exc).__name__})")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
