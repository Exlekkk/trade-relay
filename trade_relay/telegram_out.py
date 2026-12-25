"""Send or edit the live Telegram trade card; persist message ids locally."""

from __future__ import annotations

import json
import logging
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Optional, Union

import asyncio

import httpx

from trade_relay.models import MAX_ADD_ROWS, AddHistory, CardStatus, LocalRelayState, Position
from trade_relay.telegram_commands import extract_control_command

logger = logging.getLogger(__name__)

TELEGRAM_API = "https://api.telegram.org"

TERMINAL_CARD_STATUSES = frozenset({CardStatus.CANCELED.value, CardStatus.CLOSED.value})


class TelegramError(RuntimeError):
    """Telegram API rejected a request."""


class TelegramCardSink:
    """Create one message per trade key, then edit that same message.

    After a card is published as canceled or closed, the next new trade on
    the same key starts a fresh Telegram message instead of editing the
    finished card. Last status and whether a close notice was already
    sent are persisted so this survives a restart.
    """

    def __init__(
        self,
        token: str,
        chat_id: str,
        state_file: Path,
        *,
        control_user_id: str = "",
        client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        self._token = token
        self._chat_id = chat_id
        self._control_user_id = control_user_id
        self._state_file = state_file
        self._client = client
        self._owns_client = client is None
        self._state = self._load_state()
        self._prepared_new_cycles: set[str] = set()

    async def aclose(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    def message_id_for(self, key: str) -> Optional[int]:
        return self._state.message_ids.get(key)

    def last_status_for(self, key: str) -> Optional[str]:
        return self._state.last_statuses.get(key)

    def close_notice_sent(self, key: str) -> bool:
        return key in self._state.close_notice_ids

    def close_notice_id_for(self, key: str) -> Optional[int]:
        return self._state.close_notice_ids.get(key)

    def opened_at_for(self, key: str) -> Optional[int]:
        value = self._state.opened_at.get(key)
        return value if isinstance(value, int) and value > 0 else None

    def remember_opened_at(self, key: str, event_time: int) -> None:
        """Persist the first entry-fill time of the current cycle."""
        if event_time <= 0:
            return
        existing = self._state.opened_at.get(key)
        if isinstance(existing, int) and existing > 0:
            return
        self._state.opened_at[key] = event_time
        self._save_state()

    def is_paused(self) -> bool:
        return bool(self._state.paused)

    def remember_additions(self, key: str, position: Position, history: AddHistory) -> None:
        if not position.update_time:
            return
        record = {
            "at": position.update_time, "amount": str(position.amount),
            "count": history.count, "total": str(history.total),
            "recent": [[ts, str(qty)] for ts, qty in history.recent],
        }
        if self._state.additions.get(key) != record:
            self._state.additions[key] = record
            self._save_state()

    def additions_for(self, key: str, position: Position) -> AddHistory:
        """A key alone cannot distinguish a reopened position after downtime."""
        record = self._state.additions.get(key)
        if not isinstance(record, dict) or not position.update_time or record.get("at") != position.update_time:
            return AddHistory()
        try:
            if Decimal(record["amount"]) != position.amount:
                return AddHistory()
            rows = tuple((int(ts), Decimal(qty)) for ts, qty in record["recent"])
            total, count = Decimal(record["total"]), int(record["count"])
            if (0 < len(rows) <= MAX_ADD_ROWS and count >= len(rows)
                    and all(0 < ts <= position.update_time and q.is_finite() and q > 0 for ts, q in rows)
                    and total.is_finite() and total >= sum(q for _, q in rows)):
                return AddHistory(count, total, rows)
        except (KeyError, TypeError, ValueError, InvalidOperation):
            pass
        return AddHistory()

    def reconcile_snapshot(self, live_keys: list[str]) -> None:
        """Detach stale message ids without editing or deleting group history."""
        keep = set(live_keys)
        known = (set(self._state.message_ids) | set(self._state.opened_at)
                 | set(self._state.close_notice_ids) | set(self._state.last_statuses) | set(self._state.additions))
        stale = {key for key in known if key not in keep or self.last_status_for(key) in TERMINAL_CARD_STATUSES}
        for key in stale:
            self._begin_new_cycle(key)
            self._state.last_statuses.pop(key, None)
            self._prepared_new_cycles.discard(key)
        if stale:
            self._save_state()

    def set_paused(self, paused: bool) -> bool:
        """Set the paused flag. Return True if the value changed."""
        value = bool(paused)
        if self._state.paused is value:
            return False
        self._state.paused = value
        self._save_state()
        return True

    async def send_plain_text(self, chat_id: Union[int, str], text: str) -> None:
        """Send a plain-text reply to ``chat_id`` (not the group card chat)."""
        await self._call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": text,
                "disable_web_page_preview": True,
            },
        )

    async def poll_control_commands(self, handler) -> None:
        """Long-poll getUpdates and dispatch authorized private control commands.

        This process does not expose a webhook. A failed deleteWebhook at
        start is logged and ignored so getUpdates can still be attempted.
        """
        try:
            await self._call("deleteWebhook", {})
        except TelegramError as exc:
            logger.warning("deleteWebhook failed: %s", exc)
        offset = 0
        while True:
            try:
                updates = await self._get_updates(offset)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("getUpdates failed")
                await asyncio.sleep(3)
                continue
            for update in updates:
                if not isinstance(update, dict):
                    continue
                update_id = update.get("update_id")
                if isinstance(update_id, int) and update_id + 1 > offset:
                    offset = update_id + 1
                parsed = extract_control_command(
                    update,
                    control_user_id=self._control_user_id,
                )
                if parsed is None:
                    continue
                command, reply_chat_id = parsed
                try:
                    await handler(command, reply_chat_id)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("Control command %s failed", command)

    async def _get_updates(self, offset: int) -> list[Any]:
        result = await self._call(
            "getUpdates",
            {
                "offset": offset,
                "timeout": 25,
                "allowed_updates": ["message"],
            },
            timeout=40.0,
            expect_list=True,
        )
        return result if isinstance(result, list) else []

    def _prepare_cycle(self, key: str, status_value: Optional[str]) -> None:
        if not _should_open_new_message(self._state.last_statuses.get(key), status_value):
            return
        if key in self._prepared_new_cycles:
            return
        self._begin_new_cycle(key)
        self._prepared_new_cycles.add(key)

    def _begin_new_cycle(self, key: str) -> None:
        self._state.additions.pop(key, None)
        self._state.message_ids.pop(key, None)
        self._state.close_notice_ids.pop(key, None)
        self._state.opened_at.pop(key, None)

    async def publish(
        self,
        key: str,
        html: str,
        status: Union[CardStatus, str, None] = None,
    ) -> int:
        """Edit the existing card for ``key``, or send a new message."""
        status_value = _status_value(status)
        self._prepare_cycle(key, status_value)
        existing = self._state.message_ids.get(key)
        if existing is not None:
            try:
                await self._edit(existing, html)
                self._remember(key, existing, status_value)
                return existing
            except TelegramError as exc:
                if _is_not_modified(exc):
                    self._remember(key, existing, status_value)
                    return existing
                # A rate limit or temporary failure must never turn an edit
                # into a fresh broadcast of a historical operation.
                if "message to edit not found" not in str(exc).lower() or status_value in TERMINAL_CARD_STATUSES:
                    raise
                logger.warning("Missing live message for %s (id=%s), replacing it", key, existing)
        message_id = await self._send(html)
        self._remember(key, message_id, status_value)
        return message_id

    async def publish_new(
        self,
        key: str,
        html: str,
        status: Union[CardStatus, str, None] = None,
    ) -> int:
        """Always send a new group message and point later edits at it.

        Used by /update to resend the latest operation. A leftover
        non-terminal card (for example 已减仓) must not be edited in place.
        Opened-at and close-notice state for the same cycle are kept.
        """
        status_value = _status_value(status)
        self._prepare_cycle(key, status_value)
        message_id = await self._send(html)
        self._remember(key, message_id, status_value)
        return message_id

    async def edit_close_details(
        self, ids: tuple[int | None, int | None], main: str, notice: str,
    ) -> bool:
        """Edit the original pair only. A newer trade may already own this key."""
        ok = True
        for message_id, html in zip(ids, (main, notice)):
            if message_id is None:
                continue
            try:
                await self._edit(message_id, html)
            except Exception as exc:
                if not _is_not_modified(exc):
                    logger.warning("Cannot enrich closed message %s", message_id)
                    ok = False
        return ok

    async def publish_close_notice(self, key: str, html: str) -> Optional[int]:
        """Send one close-notice message per cycle; no-op if already sent."""
        existing = self._state.close_notice_ids.get(key)
        if existing is not None:
            return existing
        message_id = await self._send(html)
        self._state.close_notice_ids[key] = message_id
        self._state.last_statuses[key] = CardStatus.CLOSED.value
        self._state.additions.pop(key, None)
        self._save_state()
        return message_id

    def _remember(self, key: str, message_id: int, status: Optional[str]) -> None:
        self._state.message_ids[key] = message_id
        if status:
            self._state.last_statuses[key] = status
        if status in TERMINAL_CARD_STATUSES or status in {CardStatus.PLANNED.value, CardStatus.FILLED.value}:
            self._state.additions.pop(key, None)
        self._prepared_new_cycles.discard(key)
        self._save_state()

    async def _client_obj(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=20.0)
        return self._client

    async def _send(self, html: str) -> int:
        data = await self._call(
            "sendMessage",
            {
                "chat_id": self._chat_id,
                "text": html,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
        )
        message_id = data.get("message_id")
        if not isinstance(message_id, int):
            raise TelegramError(f"sendMessage returned no message_id: {data}")
        return message_id

    async def _edit(self, message_id: int, html: str) -> None:
        await self._call(
            "editMessageText",
            {
                "chat_id": self._chat_id,
                "message_id": message_id,
                "text": html,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
        )

    async def _call(
        self,
        method: str,
        payload: dict[str, Any],
        *,
        timeout: float | None = None,
        expect_list: bool = False,
    ) -> Any:
        client = await self._client_obj()
        url = f"{TELEGRAM_API}/bot{self._token}/{method}"
        if timeout is None:
            response = await client.post(url, json=payload)
        else:
            response = await client.post(url, json=payload, timeout=timeout)
        try:
            body = response.json()
        except ValueError as exc:
            raise TelegramError(f"{method} returned non-JSON ({response.status_code})") from exc
        if not body.get("ok"):
            description = body.get("description") or response.text
            raise TelegramError(f"{method} failed: {description}")
        result = body.get("result")
        if expect_list:
            return result if isinstance(result, list) else []
        return result if isinstance(result, dict) else {}

    def _load_state(self) -> LocalRelayState:
        path = self._state_file
        if not path.exists():
            return LocalRelayState()
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("Could not read state file %s: %s", path, exc)
            return LocalRelayState()
        ids = raw.get("message_ids") or raw.get("cards") or {}
        parsed: dict[str, int] = {}
        statuses: dict[str, str] = {}
        if isinstance(ids, dict):
            for key, value in ids.items():
                if isinstance(value, dict):
                    mid = value.get("message_id")
                    st = value.get("status")
                    if isinstance(mid, int):
                        parsed[str(key)] = mid
                    if isinstance(st, str) and st:
                        statuses[str(key)] = st
                elif isinstance(value, int):
                    parsed[str(key)] = value
        raw_statuses = raw.get("last_statuses") or {}
        if isinstance(raw_statuses, dict):
            for key, value in raw_statuses.items():
                if isinstance(value, str) and value:
                    statuses[str(key)] = value
        close_notice_ids: dict[str, int] = {}
        raw_notices = raw.get("close_notice_ids") or {}
        if isinstance(raw_notices, dict):
            for key, value in raw_notices.items():
                if isinstance(value, int):
                    close_notice_ids[str(key)] = value
        opened_at: dict[str, int] = {}
        raw_opened = raw.get("opened_at") or {}
        if isinstance(raw_opened, dict):
            for key, value in raw_opened.items():
                if isinstance(value, int) and value > 0:
                    opened_at[str(key)] = value
        paused = raw.get("paused") is True
        return LocalRelayState(
            message_ids=parsed,
            last_statuses=statuses,
            close_notice_ids=close_notice_ids,
            opened_at=opened_at,
            paused=paused,
            additions=raw["additions"] if isinstance(raw.get("additions"), dict) else {},
        )

    def _save_state(self) -> None:
        path = self._state_file
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        payload = {
            "message_ids": self._state.message_ids,
            "last_statuses": self._state.last_statuses,
            "close_notice_ids": self._state.close_notice_ids,
            "opened_at": self._state.opened_at,
            "additions": self._state.additions,
            "paused": self._state.paused,
        }
        tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        tmp.replace(path)


def _status_value(status: Union[CardStatus, str, None]) -> Optional[str]:
    if status is None:
        return None
    if isinstance(status, CardStatus):
        return status.value
    text = str(status).strip()
    return text or None


def _should_open_new_message(last_status: Optional[str], new_status: Optional[str]) -> bool:
    if new_status is None or new_status in TERMINAL_CARD_STATUSES:
        return False
    return last_status in TERMINAL_CARD_STATUSES


def _is_not_modified(exc: Exception) -> bool:
    text = str(exc).lower()
    return "message is not modified" in text

