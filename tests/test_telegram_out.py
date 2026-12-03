"""Telegram send-or-edit and local message-id persistence (no live API)."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx

from trade_relay.models import CardStatus
from trade_relay.telegram_out import TelegramCardSink


def _handler_factory(store: dict[str, Any]):
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        store.setdefault("calls", []).append((path, request.read().decode("utf-8")))
        if path.endswith("/sendMessage"):
            store["next_id"] = store.get("next_id", 100) + 0
            message_id = store.get("next_id", 100)
            store["next_id"] = message_id + 1
            return httpx.Response(200, json={"ok": True, "result": {"message_id": message_id}})
        if path.endswith("/editMessageText"):
            if store.get("fail_edit"):
                return httpx.Response(
                    200,
                    json={"ok": False, "description": "Bad Request: message to edit not found"},
                )
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 100}})
        return httpx.Response(404, json={"ok": False, "description": "unknown"})

    return handler


def _methods(store: dict[str, Any]) -> list[str]:
    return [path.rsplit("/", 1)[-1] for path, _ in store["calls"]]


def test_first_publish_sends_then_edits_and_persists(tmp_path) -> None:
    asyncio.run(_first_publish(tmp_path))


async def _first_publish(tmp_path) -> None:
    store: dict[str, Any] = {"next_id": 42}
    transport = httpx.MockTransport(_handler_factory(store))
    client = httpx.AsyncClient(transport=transport)
    state_file = tmp_path / "state.json"
    sink = TelegramCardSink("demo-token", "-100", state_file, client=client)
    first = await sink.publish("BTCUSDT:BOTH", "<b>one</b>")
    assert first == 42
    assert sink.message_id_for("BTCUSDT:BOTH") == 42
    assert state_file.exists()

    # New sink instance should reuse the persisted id and edit, not send.
    client2 = httpx.AsyncClient(transport=transport)
    sink2 = TelegramCardSink("demo-token", "-100", state_file, client=client2)
    second = await sink2.publish("BTCUSDT:BOTH", "<b>two</b>")
    assert second == 42
    assert _methods(store) == ["sendMessage", "editMessageText"]
    await client.aclose()
    await client2.aclose()


def test_missing_message_falls_back_to_send(tmp_path) -> None:
    asyncio.run(_fallback(tmp_path))


async def _fallback(tmp_path) -> None:
    store: dict[str, Any] = {"next_id": 7, "fail_edit": True}
    transport = httpx.MockTransport(_handler_factory(store))
    client = httpx.AsyncClient(transport=transport)
    state_file = tmp_path / "state.json"
    state_file.write_text('{"message_ids": {"BTCUSDT:BOTH": 1}}\n', encoding="utf-8")
    sink = TelegramCardSink("demo-token", "-100", state_file, client=client)
    message_id = await sink.publish("BTCUSDT:BOTH", "<b>new</b>")
    assert message_id == 7
    await client.aclose()


def test_mid_trade_edits_keep_same_message_id(tmp_path) -> None:
    asyncio.run(_mid_trade(tmp_path))


async def _mid_trade(tmp_path) -> None:
    store: dict[str, Any] = {"next_id": 100}
    transport = httpx.MockTransport(_handler_factory(store))
    client = httpx.AsyncClient(transport=transport)
    sink = TelegramCardSink("demo-token", "-100", tmp_path / "state.json", client=client)
    key = "BTCUSDT:LONG"
    first = await sink.publish(key, "<b>open</b>", status=CardStatus.PLANNED)
    amended = await sink.publish(key, "<b>amended</b>", status=CardStatus.AMENDED)
    filled = await sink.publish(key, "<b>filled</b>", status=CardStatus.FILLED)
    working = await sink.publish(key, "<b>close</b>", status=CardStatus.CLOSE_WORKING)
    closed = await sink.publish(key, "<b>flat</b>", status=CardStatus.CLOSED)
    assert first == amended == filled == working == closed == 100
    assert _methods(store) == [
        "sendMessage",
        "editMessageText",
        "editMessageText",
        "editMessageText",
        "editMessageText",
    ]
    await client.aclose()


def test_new_message_after_canceled(tmp_path) -> None:
    asyncio.run(_after_terminal(tmp_path, CardStatus.CANCELED))


def test_new_message_after_closed(tmp_path) -> None:
    asyncio.run(_after_terminal(tmp_path, CardStatus.CLOSED))


async def _after_terminal(tmp_path, terminal: CardStatus) -> None:
    store: dict[str, Any] = {"next_id": 200}
    transport = httpx.MockTransport(_handler_factory(store))
    client = httpx.AsyncClient(transport=transport)
    state_file = tmp_path / "state.json"
    sink = TelegramCardSink("demo-token", "-100", state_file, client=client)
    key = "BTCUSDT:SHORT"
    first = await sink.publish(key, "<b>open</b>", status=CardStatus.PLANNED)
    terminal_id = await sink.publish(key, "<b>done</b>", status=terminal)
    assert first == terminal_id == 200
    second = await sink.publish(key, "<b>open again</b>", status=CardStatus.PLANNED)
    assert second == 201
    assert sink.message_id_for(key) == 201
    assert sink.last_status_for(key) == CardStatus.PLANNED.value
    raw = json.loads(state_file.read_text(encoding="utf-8"))
    assert raw["message_ids"][key] == 201
    assert raw["last_statuses"][key] == CardStatus.PLANNED.value
    assert _methods(store) == ["sendMessage", "editMessageText", "sendMessage"]
    await client.aclose()


def test_restart_after_canceled_sends_new_message(tmp_path) -> None:
    asyncio.run(_restart_after_terminal(tmp_path, CardStatus.CANCELED))


def test_restart_after_closed_sends_new_message(tmp_path) -> None:
    asyncio.run(_restart_after_terminal(tmp_path, CardStatus.CLOSED))


async def _restart_after_terminal(tmp_path, terminal: CardStatus) -> None:
    store: dict[str, Any] = {"next_id": 6607}
    transport = httpx.MockTransport(_handler_factory(store))
    client = httpx.AsyncClient(transport=transport)
    state_file = tmp_path / "state.json"
    sink = TelegramCardSink("demo-token", "-100", state_file, client=client)
    key = "BTCUSDT:SHORT"
    first = await sink.publish(key, "<b>open</b>", status=CardStatus.PLANNED)
    await sink.publish(key, "<b>done</b>", status=terminal)
    assert first == 6607
    await client.aclose()

    client2 = httpx.AsyncClient(transport=transport)
    sink2 = TelegramCardSink("demo-token", "-100", state_file, client=client2)
    assert sink2.message_id_for(key) == 6607
    assert sink2.last_status_for(key) == terminal.value
    second = await sink2.publish(key, "<b>new trade</b>", status=CardStatus.PLANNED)
    assert second == 6608
    assert sink2.message_id_for(key) == 6608
    assert _methods(store)[-1] == "sendMessage"
    await client2.aclose()


def test_close_notice_sent_once_and_skipped_for_cancel(tmp_path) -> None:
    asyncio.run(_close_notice(tmp_path))


async def _close_notice(tmp_path) -> None:
    store: dict[str, Any] = {"next_id": 300}
    transport = httpx.MockTransport(_handler_factory(store))
    client = httpx.AsyncClient(transport=transport)
    state_file = tmp_path / "state.json"
    sink = TelegramCardSink("demo-token", "-100", state_file, client=client)
    key = "ETHUSDT:BOTH"
    await sink.publish(key, "<b>open</b>", status=CardStatus.FILLED)
    await sink.publish(key, "<b>reduced</b>", status=CardStatus.REDUCED)
    assert sink.close_notice_sent(key) is False
    first = await sink.publish_close_notice(key, "<b>notice</b>")
    # notice before close should still only send once; in app we only call on CLOSED
    second = await sink.publish_close_notice(key, "<b>notice again</b>")
    assert first == second == 301
    assert sink.close_notice_id_for(key) == 301
    assert _methods(store).count("sendMessage") == 2
    raw = json.loads(state_file.read_text(encoding="utf-8"))
    assert raw["close_notice_ids"][key] == 301
    assert "next_tag" not in raw
    assert "tags" not in raw
    await client.aclose()

    client2 = httpx.AsyncClient(transport=transport)
    sink2 = TelegramCardSink("demo-token", "-100", state_file, client=client2)
    assert sink2.close_notice_sent(key) is True
    third = await sink2.publish_close_notice(key, "<b>after restart</b>")
    assert third == 301
    assert _methods(store).count("sendMessage") == 2
    await client2.aclose()


def test_canceled_trade_does_not_need_close_notice(tmp_path) -> None:
    asyncio.run(_canceled(tmp_path))


async def _canceled(tmp_path) -> None:
    store: dict[str, Any] = {"next_id": 400}
    transport = httpx.MockTransport(_handler_factory(store))
    client = httpx.AsyncClient(transport=transport)
    sink = TelegramCardSink("demo-token", "-100", tmp_path / "state.json", client=client)
    key = "BTCUSDT:SHORT"
    await sink.publish(key, "<b>open</b>", status=CardStatus.PLANNED)
    await sink.publish(key, "<b>canceled</b>", status=CardStatus.CANCELED)
    assert sink.close_notice_sent(key) is False
    assert _methods(store) == ["sendMessage", "editMessageText"]
    await client.aclose()


def test_new_cycle_allows_a_new_close_notice(tmp_path) -> None:
    asyncio.run(_new_cycle_notice(tmp_path))


async def _new_cycle_notice(tmp_path) -> None:
    store: dict[str, Any] = {"next_id": 500}
    transport = httpx.MockTransport(_handler_factory(store))
    client = httpx.AsyncClient(transport=transport)
    sink = TelegramCardSink("demo-token", "-100", tmp_path / "state.json", client=client)
    key = "BTCUSDT:BOTH"
    await sink.publish(key, "<b>filled</b>", status=CardStatus.FILLED)
    await sink.publish(key, "<b>flat</b>", status=CardStatus.CLOSED)
    first = await sink.publish_close_notice(key, "<b>notice-1</b>")
    assert first == 501
    await sink.publish(key, "<b>open</b>", status=CardStatus.PLANNED)
    assert sink.close_notice_sent(key) is False
    await sink.publish(key, "<b>flat</b>", status=CardStatus.CLOSED)
    second = await sink.publish_close_notice(key, "<b>notice-2</b>")
    assert second == 503
    assert second != first
    await client.aclose()



def test_opened_at_persists_and_resets_on_new_cycle(tmp_path) -> None:
    asyncio.run(_opened_at(tmp_path))


async def _opened_at(tmp_path) -> None:
    store: dict[str, Any] = {"next_id": 800}
    transport = httpx.MockTransport(_handler_factory(store))
    client = httpx.AsyncClient(transport=transport)
    state_file = tmp_path / "state.json"
    sink = TelegramCardSink("demo-token", "-100", state_file, client=client)
    key = "BTCUSDT:BOTH"
    sink.remember_opened_at(key, 200)
    sink.remember_opened_at(key, 350)
    await sink.publish(key, "<b>filled</b>", status=CardStatus.FILLED)
    raw = json.loads(state_file.read_text(encoding="utf-8"))
    assert raw["opened_at"][key] == 200
    await client.aclose()

    client2 = httpx.AsyncClient(transport=transport)
    sink2 = TelegramCardSink("demo-token", "-100", state_file, client=client2)
    assert sink2.opened_at_for(key) == 200
    await sink2.publish(key, "<b>flat</b>", status=CardStatus.CLOSED)
    assert sink2.opened_at_for(key) == 200
    await sink2.publish(key, "<b>open</b>", status=CardStatus.PLANNED)
    assert sink2.opened_at_for(key) is None
    raw = json.loads(state_file.read_text(encoding="utf-8"))
    assert key not in raw.get("opened_at", {})
    await client2.aclose()


def test_paused_defaults_false_and_persists(tmp_path) -> None:
    asyncio.run(_paused_persists(tmp_path))


async def _paused_persists(tmp_path) -> None:
    state_file = tmp_path / "state.json"
    sink = TelegramCardSink("demo-token", "-100", state_file, control_user_id="424242424")
    assert sink.is_paused() is False
    assert sink.set_paused(True) is True
    assert sink.set_paused(True) is False
    raw = json.loads(state_file.read_text(encoding="utf-8"))
    assert raw["paused"] is True
    await sink.aclose()

    sink2 = TelegramCardSink("demo-token", "-100", state_file, control_user_id="424242424")
    assert sink2.is_paused() is True
    assert sink2.set_paused(False) is True
    raw = json.loads(state_file.read_text(encoding="utf-8"))
    assert raw["paused"] is False
    await sink2.aclose()


def test_missing_paused_key_defaults_to_running(tmp_path) -> None:
    state_file = tmp_path / "state.json"
    state_file.write_text('{"message_ids": {"BTCUSDT:BOTH": 1}}\n', encoding="utf-8")
    sink = TelegramCardSink("demo-token", "-100", state_file)
    assert sink.is_paused() is False


def test_publish_new_sends_even_for_reduced_card(tmp_path) -> None:
    asyncio.run(_publish_new_reduced(tmp_path))


async def _publish_new_reduced(tmp_path) -> None:
    store: dict[str, Any] = {"next_id": 6631}
    transport = httpx.MockTransport(_handler_factory(store))
    client = httpx.AsyncClient(transport=transport)
    state_file = tmp_path / "state.json"
    sink = TelegramCardSink("demo-token", "-100", state_file, client=client)
    key = "BTCUSDT:SHORT"
    first = await sink.publish(key, "<b>reduced</b>", status=CardStatus.REDUCED)
    assert first == 6631
    # Regular publish would edit the leftover reduced card.
    edited = await sink.publish(key, "<b>still reduced</b>", status=CardStatus.REDUCED)
    assert edited == 6631
    resent = await sink.publish_new(key, "<b>resend</b>", status=CardStatus.REDUCED)
    assert resent == 6632
    assert sink.message_id_for(key) == 6632
    assert sink.last_status_for(key) == CardStatus.REDUCED.value
    later = await sink.publish(key, "<b>close working</b>", status=CardStatus.CLOSE_WORKING)
    assert later == 6632
    assert _methods(store) == [
        "sendMessage",
        "editMessageText",
        "sendMessage",
        "editMessageText",
    ]
    await client.aclose()

