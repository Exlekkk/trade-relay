"""User-data watch must not DELETE the account listenKey on stop."""

from __future__ import annotations

import asyncio
from typing import Any

import websockets

from trade_relay.binance_watch import BinanceReadClient, UserDataWatch
from trade_relay.book import AccountBook


class _FakeClient:
    def __init__(self) -> None:
        self.created = 0
        self.deleted: list[str] = []
        self.keepalives = 0

    async def create_listen_key(self) -> str:
        self.created += 1
        return "lk-test"

    async def close_listen_key(self, listen_key: str) -> None:
        self.deleted.append(listen_key)

    async def keepalive_listen_key(self, listen_key: str) -> None:
        self.keepalives += 1

    async def snapshot(self) -> tuple[list[Any], list[Any]]:
        return [], []


class _FakeWS:
    async def recv(self) -> str:
        await asyncio.sleep(0.01)
        return ""

    async def close(self) -> None:
        return None

    async def __aenter__(self) -> "_FakeWS":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None


def test_stop_drops_websocket_and_does_not_delete_listen_key(monkeypatch) -> None:
    def fake_connect(*args, **kwargs):
        return _FakeWS()

    monkeypatch.setattr(websockets, "connect", fake_connect)
    client = _FakeClient()
    watch = UserDataWatch(client, AccountBook())

    async def _run() -> None:
        task = asyncio.create_task(watch.run())
        for _ in range(50):
            if client.created:
                break
            await asyncio.sleep(0.01)
        watch.stop()
        await asyncio.wait_for(task, timeout=2)

    asyncio.run(_run())
    assert client.created == 1
    assert client.deleted == []


def test_read_client_has_no_listenkey_delete_method() -> None:
    assert not hasattr(BinanceReadClient, "close_listen_key")
