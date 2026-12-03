"""Parse private Telegram /stop and /update commands from getUpdates payloads."""

from __future__ import annotations

import re
from typing import Any, Optional

# /stop, /update, and the @BotUsername forms. Arguments are not accepted.
_COMMAND_RE = re.compile(r"^/(stop|update)(?:@[A-Za-z0-9_]+)?$", re.IGNORECASE)


def parse_control_text(text: object) -> Optional[str]:
    """Return ``stop`` or ``update`` when ``text`` is exactly that command."""
    if not isinstance(text, str):
        return None
    token = text.strip()
    if not token or not token.startswith("/"):
        return None
    parts = token.split()
    if len(parts) != 1:
        return None
    match = _COMMAND_RE.fullmatch(parts[0])
    if match is None:
        return None
    return match.group(1).lower()


def extract_control_command(
    update: dict[str, Any],
    *,
    control_user_id: str,
) -> Optional[tuple[str, int]]:
    """Return ``(command, private_chat_id)`` for an authorized private command.

    Only ``message`` updates in a ``private`` chat from the configured
    control user are accepted. Group, supergroup, and channel chats are
    ignored, as are unknown senders and non-command text.
    """
    message = update.get("message")
    if not isinstance(message, dict):
        return None
    chat = message.get("chat")
    if not isinstance(chat, dict) or chat.get("type") != "private":
        return None
    sender = message.get("from")
    if not isinstance(sender, dict):
        return None
    sender_id = sender.get("id")
    if str(sender_id) != str(control_user_id).strip():
        return None
    command = parse_control_text(message.get("text"))
    if command is None:
        return None
    chat_id = chat.get("id")
    if not isinstance(chat_id, int):
        return None
    return command, chat_id
