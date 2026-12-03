"""Private /stop and /update command parsing (no live Telegram calls)."""

from __future__ import annotations

from trade_relay.telegram_commands import extract_control_command, parse_control_text

CONTROL_USER_ID = "424242424"
GROUP_CHAT_ID = -100123


def _update(
    *,
    text: str,
    chat_type: str = "private",
    chat_id: int = 424242424,
    user_id: int = 424242424,
    edited: bool = False,
) -> dict:
    message = {
        "message_id": 1,
        "from": {"id": user_id, "is_bot": False, "first_name": "Test"},
        "chat": {"id": chat_id, "type": chat_type},
        "text": text,
    }
    key = "edited_message" if edited else "message"
    return {"update_id": 10, key: message}


def test_parse_control_text_accepts_plain_and_at_forms() -> None:
    assert parse_control_text("/stop") == "stop"
    assert parse_control_text("/update") == "update"
    assert parse_control_text("  /STOP  ") == "stop"
    assert parse_control_text("/Update@ExampleBot") == "update"
    assert parse_control_text("/stop@ExampleBot") == "stop"


def test_parse_control_text_ignores_play_chatter_and_arguments() -> None:
    assert parse_control_text(None) is None
    assert parse_control_text("") is None
    assert parse_control_text("stop") is None
    assert parse_control_text("/status") is None
    assert parse_control_text("/play") is None
    assert parse_control_text("/Play@ExampleBot") is None
    assert parse_control_text("/stop now") is None
    assert parse_control_text("/update now") is None
    assert parse_control_text("please /stop") is None


def test_authorized_private_commands_are_extracted() -> None:
    assert extract_control_command(
        _update(text="/stop"),
        control_user_id=CONTROL_USER_ID,
    ) == ("stop", 424242424)
    assert extract_control_command(
        _update(text="/update@ExampleBot"),
        control_user_id=CONTROL_USER_ID,
    ) == ("update", 424242424)


def test_group_and_channel_commands_are_ignored() -> None:
    for chat_type, chat_id in (
        ("group", GROUP_CHAT_ID),
        ("supergroup", GROUP_CHAT_ID),
        ("channel", GROUP_CHAT_ID),
    ):
        for text in ("/stop", "/update"):
            assert (
                extract_control_command(
                    _update(text=text, chat_type=chat_type, chat_id=chat_id, user_id=424242424),
                    control_user_id=CONTROL_USER_ID,
                )
                is None
            )


def test_unknown_private_sender_is_ignored() -> None:
    assert (
        extract_control_command(
            _update(text="/update", user_id=99, chat_id=99),
            control_user_id=CONTROL_USER_ID,
        )
        is None
    )


def test_non_command_private_chatter_is_ignored() -> None:
    assert (
        extract_control_command(
            _update(text="hello"),
            control_user_id=CONTROL_USER_ID,
        )
        is None
    )


def test_edited_messages_are_ignored() -> None:
    assert (
        extract_control_command(
            _update(text="/update", edited=True),
            control_user_id=CONTROL_USER_ID,
        )
        is None
    )
