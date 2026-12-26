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
from trade_relay.models import CardStatus, ChangeReason, TradeCardState
from trade_relay.settlement import reconcile_close
from trade_relay.telegram_out import TelegramCardSink

logger = logging.getLogger(__name__)
SETTLEMENT_RETRIES = (1, 3, 8, 20, 45)
ADD_EDIT_RETRIES = (1, 3, 8)
POSITION_EDIT_DELAY = 0.25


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
        self.book.track_additions = not self.telegram.is_paused()
        self._stream_lock = asyncio.Lock()
        self._settlements: set[asyncio.Task] = set()
        self._add_edits: set[asyncio.Task] = set()
        self.watch = UserDataWatch(
            self.client,
            self.book,
            ws_base=config.ws_base,
            on_changes=self.handle_changes,
            on_snapshot=self.handle_snapshot,
            stream_lock=self._stream_lock,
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
            pending = self._settlements | self._add_edits
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            await self.telegram.aclose()
            await self.client.aclose()

    async def handle_control_command(self, command: str, chat_id: int) -> None:
        # Do not interleave /update's REST replacement and a stream publication.
        async with self._stream_lock:
            await self._control(command, chat_id)

    async def _control(self, command: str, chat_id: int) -> None:
        if command == "stop":
            self.book.track_additions = False
            if not self.telegram.set_paused(True):
                await self.telegram.send_plain_text(chat_id, "已经是暂停状态")
                return
            await self.telegram.send_plain_text(chat_id, "已暂停追踪")
            logger.info("Tracking paused")
            return
        if command == "update":
            await self._handle_update(chat_id)

    async def _handle_update(self, chat_id: int) -> None:
        """Only a successful, fresh snapshot can authorize a manual resend."""
        was_paused = self.telegram.is_paused()
        snapshot_ok = True
        card = None
        try:
            await self.watch.refresh_snapshot(notify=False)
            self.telegram.reconcile_snapshot(self.book.known_keys())
            card = self.book.latest_card()
        except Exception:
            snapshot_ok = False
            logger.exception("Fresh snapshot failed during /update")
        if was_paused:
            self.telegram.set_paused(False)
            self.book.track_additions = True
            logger.info("Tracking resumed, snapshot_ok=%s", snapshot_ok)
        if card is None:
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
        # Snapshot recovery is silent. A manual /update can publish a live
        # position; reconnecting on its own must never generate a new alert.
        self.telegram.reconcile_snapshot(self.book.known_keys())

    async def handle_changes(self, changes: list[CardChange]) -> None:
        if self.telegram.is_paused():
            return
        for change in changes:
            await self._route(change)

    async def _route(self, change: CardChange) -> None:
        if change.reason == ChangeReason.CLOSE_DETAILS:
            # A late stream fill cannot override a REST settlement. Pending
            # closes already have an edit-only retry for their original ids.
            return
        if change.card.ledger is not None:
            card = self._with_open_time(change.card)
            settled = await self._read_close(card, timeout=1.5)
            self.book.record_settlement(card, settled)
            await self._publish(settled)
            if settled.ledger.net is None:
                ids = (self.telegram.message_id_for(card.key), self.telegram.close_notice_id_for(card.key))
                if any(ids):
                    task = asyncio.create_task(self._retry_close(card, ids), name="settle-close")
                    self._settlements.add(task)
                    task.add_done_callback(self._settlements.discard)
            return
        if (change.reason == ChangeReason.POSITION and change.previous and change.previous.quantity
                and change.card.quantity and change.card.quantity > change.previous.quantity):
            # ACCOUNT_UPDATE can precede its trade. Give it a chance to join
            # before editing α. A size update alone must never create a new alert.
            anchor = self.telegram.message_id_for(change.key)
            if anchor is not None:
                self._schedule_edit(change.card, anchor, (POSITION_EDIT_DELAY, *ADD_EDIT_RETRIES))
            return
        message_id = await self._publish(change.card)
        if change.reason == ChangeReason.ADDED and message_id is None:
            anchor = self.telegram.message_id_for(change.key)
            if anchor is not None:
                self._schedule_edit(change.card, anchor, ADD_EDIT_RETRIES)

    def _schedule_edit(self, card: TradeCardState, anchor: int, delays: tuple[float, ...]) -> None:
        task = asyncio.create_task(self._edit_position(card, anchor, delays), name="edit-position")
        self._add_edits.add(task)
        task.add_done_callback(self._add_edits.discard)

    async def _edit_position(self, card: TradeCardState, anchor: int, delays: tuple[float, ...]) -> None:
        for delay in delays:
            await asyncio.sleep(delay)
            async with self._stream_lock:
                if (self.telegram.is_paused() or self.book.get_card(card.key) is not card
                        or self.telegram.message_id_for(card.key) != anchor):
                    return  # Newer changes already include this increase.
                if await self._publish(card, edit_only=card.status != CardStatus.ADDED) is not None:
                    return

    async def _read_close(self, card: TradeCardState, *, timeout: float) -> TradeCardState:
        try:
            return await asyncio.wait_for(reconcile_close(self.client, card), timeout=timeout)
        except Exception as exc:
            # No signed URLs, account data or credentials in log messages.
            logger.warning("Close pending %s (%s)", card.key, type(exc).__name__)
            return card

    async def _retry_close(
        self, card: TradeCardState, ids: tuple[int | None, int | None],
    ) -> None:
        confirmed = None
        for delay in SETTLEMENT_RETRIES:
            await asyncio.sleep(delay)
            if self.telegram.is_paused():
                return
            if confirmed is None:
                candidate = await self._read_close(card, timeout=10)
                if candidate.ledger.net is None:
                    continue
                confirmed = candidate
            async with self._stream_lock:
                if self.telegram.is_paused():
                    return
                self.book.record_settlement(card, confirmed)
                if await self.telegram.edit_close_details(
                    ids, self._render(confirmed), self._render(confirmed, closed_notice=True)
                ):
                    logger.info("Close reconciled %s", card.key)
                    return
        logger.warning("Unresolved close %s at %d", card.key, card.updated_event_time)

    def _with_open_time(self, card: TradeCardState) -> TradeCardState:
        opened = card.opened_event_time
        if not opened and card.status not in {CardStatus.PLANNED, CardStatus.AMENDED, CardStatus.CANCELED}:
            opened = self.telegram.opened_at_for(card.key) or 0
        if opened and opened != card.opened_event_time:
            card = replace(card, opened_event_time=opened)
        return card

    def _render(self, card: TradeCardState, *, closed_notice: bool = False) -> str:
        return render_card(
            card,
            show_size=self.config.show_size,
            show_notional=self.config.show_notional,
            display_tz=self.config.display_tz,
            closed_notice=closed_notice,
        )

    def _remember_card(self, card: TradeCardState) -> None:
        if card.opened_event_time:
            self.telegram.remember_opened_at(card.key, card.opened_event_time)

    async def _publish(self, card: TradeCardState, *, edit_only: bool = False) -> int | None:
        card = self._with_open_time(card)
        message_id = None
        # A trade discovered silently at startup may not have a group card.
        # For such a trade, send just the real close notice, never two cards.
        if card.status not in {CardStatus.CLOSED, CardStatus.CANCELED} or self.telegram.message_id_for(card.key):
            try:
                message_id = await self.telegram.publish(
                    card.key, self._render(card), status=card.status, edit_only=edit_only,
                )
                if message_id is None:
                    return None
                logger.info("Updated card %s status=%s message_id=%s", card.key, card.status.value, message_id)
                self._remember_card(card)
            except Exception:
                logger.exception("Failed to publish card %s", card.key)
        if card.status != CardStatus.CLOSED or self.telegram.close_notice_sent(card.key):
            return message_id
        notice_html = self._render(card, closed_notice=True)
        try:
            notice_id = await self.telegram.publish_close_notice(card.key, notice_html)
            logger.info(
                "Sent close notice %s message_id=%s",
                card.key,
                notice_id,
            )
        except Exception:
            logger.exception("Failed to send close notice %s", card.key)
        return message_id

    async def _publish_new(self, card: TradeCardState) -> None:
        """Send ``card`` as a new visible group message and remember its id."""
        card = self._with_open_time(card)
        html = self._render(card)
        message_id = await self.telegram.publish_new(card.key, html, status=card.status)
        self._remember_card(card)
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
    logging.getLogger("httpx").setLevel(logging.WARNING)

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
