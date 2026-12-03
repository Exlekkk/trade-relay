"""Wire config, user-data watch, and Telegram card updates."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from dataclasses import replace
from pathlib import Path

from trade_relay.binance_watch import BinanceReadClient, UserDataWatch
from trade_relay.book import AccountBook, CardChange
from trade_relay.card import render_card
from trade_relay.config import Config, ConfigError, load_config
from trade_relay.models import CardStatus, TradeCardState
from trade_relay.telegram_out import TelegramCardSink

logger = logging.getLogger(__name__)

_TERMINAL_CARD_STATUSES = frozenset({CardStatus.CLOSED, CardStatus.CANCELED})


def _is_live_card(card: TradeCardState) -> bool:
    """True when the card is an open position or a working entry/close order."""
    return card.status not in _TERMINAL_CARD_STATUSES


class TradeRelayApp:
    def __init__(self, config: Config) -> None:
        self.config = config
        self.book = AccountBook()
        self.client = BinanceReadClient(
            config.binance_api_key,
            config.binance_api_secret,
            fapi_base=config.fapi_base,
        )
        self.telegram = TelegramCardSink(
            config.telegram_bot_token,
            config.telegram_chat_id,
            config.state_file,
            control_user_id=config.telegram_control_user_id,
        )
        self.watch = UserDataWatch(
            self.client,
            self.book,
            ws_base=config.ws_base,
            on_changes=self.handle_changes,
            on_snapshot=self.handle_snapshot,
        )

    async def run(self) -> None:
        watch_task = asyncio.create_task(self.watch.run(), name="user-data-watch")
        poll_task = asyncio.create_task(
            self.telegram.poll_control_commands(self.handle_control_command),
            name="telegram-control-poll",
        )
        try:
            await asyncio.gather(watch_task, poll_task)
        finally:
            for task in (watch_task, poll_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(watch_task, poll_task, return_exceptions=True)
            await self.telegram.aclose()
            await self.client.aclose()

    async def handle_control_command(self, command: str, chat_id: int) -> None:
        if command == "stop":
            if not self.telegram.set_paused(True):
                await self.telegram.send_plain_text(chat_id, "已经是暂停状态")
                return
            await self.telegram.send_plain_text(chat_id, "已暂停追踪")
            logger.info("Tracking paused")
            return
        if command == "update":
            await self._handle_update(chat_id)

    async def _handle_update(self, chat_id: int) -> None:
        """Unpause, refresh from REST, and resend the latest live card as a new message.

        A fresh snapshot updates the in-memory book without publishing every
        card (and without replaying the pause window). Only a live operation
        (not CLOSED or CANCELED) is sent with sendMessage, even if a leftover
        non-terminal card already exists for that key. Finished trades still
        in memory are not resent. If already unpaused, the resend still happens.
        """
        was_paused = self.telegram.is_paused()
        prior = self.book.latest_card()
        snapshot_ok = True
        try:
            await self.watch.refresh_snapshot(notify=False)
        except Exception:
            snapshot_ok = False
            logger.exception("Fresh snapshot failed during /update")
        card = None
        if prior is not None:
            refreshed = self.book.get_card(prior.key)
            if refreshed is not None and _is_live_card(refreshed):
                card = refreshed
        if card is None:
            card = self.book.latest_card()
        if was_paused:
            self.telegram.set_paused(False)
            logger.info("Tracking resumed; took a fresh snapshot")
        if card is None or not _is_live_card(card):
            if not snapshot_ok:
                text = "已恢复追踪，但刷新账户快照失败" if was_paused else "刷新账户快照失败"
            else:
                text = "已恢复追踪，没有可重发的操作" if was_paused else "已经在追踪，没有可重发的操作"
            await self.telegram.send_plain_text(chat_id, text)
            return
        try:
            await self._publish_new(card)
        except Exception:
            logger.exception("Failed to resend card %s", card.key)
            text = "已恢复追踪，但重发最近一次操作失败" if was_paused else "重发最近一次操作失败"
            await self.telegram.send_plain_text(chat_id, text)
            return
        text = "已恢复追踪，已重发最近一次操作" if was_paused else "已经在追踪，已重发最近一次操作"
        await self.telegram.send_plain_text(chat_id, text)

    async def handle_snapshot(self, changes: list[CardChange]) -> None:
        if self.telegram.is_paused():
            return
        for change in changes:
            await self._publish(change.card)

    async def handle_changes(self, changes: list[CardChange]) -> None:
        if self.telegram.is_paused():
            return
        for change in changes:
            await self._route(change)

    async def _route(self, change: CardChange) -> None:
        # Every card change, including entry-price and close-limit
        # amendments, publishes immediately. Debounce is not used.
        await self._publish(change.card)

    async def _publish(self, card: TradeCardState) -> None:
        opened = card.opened_event_time or self.telegram.opened_at_for(card.key) or 0
        if opened and opened != card.opened_event_time:
            card = replace(card, opened_event_time=opened)
        if card.opened_event_time:
            self.telegram.remember_opened_at(card.key, card.opened_event_time)
        html = render_card(
            card,
            show_size=self.config.show_size,
            show_notional=self.config.show_notional,
            display_tz=self.config.display_tz,
        )
        try:
            message_id = await self.telegram.publish(card.key, html, status=card.status)
            logger.info(
                "Updated card %s status=%s message_id=%s",
                card.key,
                card.status.value,
                message_id,
            )
        except Exception:
            logger.exception("Failed to publish card %s", card.key)
            return
        if card.status != CardStatus.CLOSED or self.telegram.close_notice_sent(card.key):
            return
        notice_html = render_card(
            card,
            show_size=self.config.show_size,
            show_notional=self.config.show_notional,
            display_tz=self.config.display_tz,
            closed_notice=True,
        )
        try:
            notice_id = await self.telegram.publish_close_notice(card.key, notice_html)
            logger.info(
                "Sent close notice %s message_id=%s",
                card.key,
                notice_id,
            )
        except Exception:
            logger.exception("Failed to send close notice %s", card.key)

    async def _publish_new(self, card: TradeCardState) -> None:
        """Send ``card`` as a new visible group message and remember its id."""
        opened = card.opened_event_time or self.telegram.opened_at_for(card.key) or 0
        if opened and opened != card.opened_event_time:
            card = replace(card, opened_event_time=opened)
        if card.opened_event_time:
            self.telegram.remember_opened_at(card.key, card.opened_event_time)
        html = render_card(
            card,
            show_size=self.config.show_size,
            show_notional=self.config.show_notional,
            display_tz=self.config.display_tz,
        )
        message_id = await self.telegram.publish_new(card.key, html, status=card.status)
        logger.info(
            "Resent card %s status=%s message_id=%s",
            card.key,
            card.status.value,
            message_id,
        )


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Broadcast Binance USD-M futures updates to a Telegram trade card.",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=None,
        help="Optional path to a .env file (default: search the current directory).",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    try:
        config = load_config(args.env_file)
    except ConfigError as exc:
        print(f"trade-relay: {exc}", file=sys.stderr)
        print(
            "Copy .env.example to .env and fill in a read-only Binance API key "
            "plus TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID.",
            file=sys.stderr,
        )
        raise SystemExit(1) from exc

    try:
        asyncio.run(TradeRelayApp(config).run())
    except KeyboardInterrupt:
        logger.info("Stopped")


if __name__ == "__main__":
    main()
