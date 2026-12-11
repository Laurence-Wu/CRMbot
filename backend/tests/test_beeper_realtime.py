from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import asynccontextmanager, closing
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from app.agent_daemon import BeeperAgentDaemon
from app.connectors.beeper import BeeperConnector
from app.db import Database


ROOM = {
    "chat_id": "!project:matrix.org",
    "project_slug": "project",
    "group_name": "Project",
}


def make_daemon(database=None) -> BeeperAgentDaemon:
    database = database or Mock()
    return BeeperAgentDaemon(
        database, BeeperConnector(database), Mock(), Mock(),
        matrix_bot=Mock(), poll_interval_sec=0.01, sync_interval_sec=0.01,
    )


def test_websocket_draft_updates_do_not_read_or_write_chat() -> None:
    async def run() -> None:
        daemon = make_daemon()
        chat_id = ROOM["chat_id"]
        daemon._ws_rooms = {chat_id: ROOM}
        daemon.beeper.get_chat = AsyncMock()
        daemon.beeper.send_message = AsyncMock()
        daemon.beeper.edit_message = AsyncMock()
        for draft in ("/", "\\", "/links", ""):
            event = {"type": "chat.upserted", "chatID": chat_id, "entries": [{"draft": {"text": draft}}]}
            daemon._queue_ws_event(event)
            await daemon._handle_ws_event(event)

        daemon.beeper.get_chat.assert_not_awaited()
        daemon.beeper.send_message.assert_not_awaited()
        daemon.beeper.edit_message.assert_not_awaited()
        assert not daemon._ws_event_tasks
        assert not daemon._ws_pending_events

    asyncio.run(run())


def test_room_read_pool_reuses_client_until_daemon_stops() -> None:
    async def run() -> None:
        daemon = make_daemon()
        connector = daemon.beeper
        connector._token = Mock(return_value="test-token")
        connector._base_url = Mock(return_value="http://localhost:23373")
        clients = []
        requests = []
        seen = asyncio.Event()

        def reply(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if request.url.path.endswith("/messages"):
                return httpx.Response(200, json={"items": [{"id": "message"}]})
            return httpx.Response(200, json={"draft": {"text": "/status"}})

        def create_client(timeout: float) -> httpx.AsyncClient:
            client = httpx.AsyncClient(transport=httpx.MockTransport(reply), timeout=timeout, trust_env=False)
            clients.append(client)
            return client

        async def run_loop() -> None:
            chat_id = ROOM["chat_id"]
            assert await connector.get_chat(chat_id) == {"draft": {"text": "/status"}}
            assert await connector.fetch_chat_messages(chat_id, cursor="latest") == [{"id": "message"}]
            seen.set()
            await asyncio.Event().wait()

        connector._client = create_client
        daemon._run_loop = run_loop
        daemon._get_polled_rooms = Mock(return_value=[ROOM])
        daemon.start()
        try:
            await asyncio.wait_for(seen.wait(), 1)
            assert len(clients) == 1 and not clients[0].is_closed
            assert all(request.headers["Authorization"] == "Bearer test-token" for request in requests)
            assert dict(requests[1].url.params) == {"cursor": "latest", "direction": "before"}
        finally:
            await daemon.stop()

        assert clients[0].is_closed
        assert await connector.get_chat(ROOM["chat_id"])
        assert len(clients) == 2 and clients[1].is_closed

    asyncio.run(run())


def test_websocket_message_batch_preserves_explicit_payloads() -> None:
    async def run() -> None:
        daemon = make_daemon()
        chat_id = ROOM["chat_id"]
        daemon._ws_rooms = {chat_id: ROOM}
        latest = {"id": "recent", "text": "REST copy"}
        daemon.beeper.fetch_chat_messages = AsyncMock(return_value=[latest])
        daemon._process_room_messages = AsyncMock()
        notice = {"type": "message.upserted", "chatID": chat_id}
        older = {"id": "older", "text": "WebSocket copy"}
        for index in range(20):
            daemon._queue_ws_event({**notice, "ids": [str(index)]})
            daemon._queue_ws_event({**notice, "entries": [older]})
        daemon._queue_ws_event({**notice, "entries": [{"id": "recent", "text": "stale copy"}]})

        assert len(daemon._ws_event_tasks) == len(daemon._ws_pending_events) == 1
        await asyncio.wait_for(asyncio.gather(*daemon._ws_event_tasks.values()), 1)

        daemon.beeper.fetch_chat_messages.assert_awaited_once_with(chat_id, limit=20)
        daemon._process_room_messages.assert_awaited_once_with(ROOM, [older, latest])

    asyncio.run(run())


def test_slow_sync_and_room_do_not_stall_other_message_polls() -> None:
    async def run() -> None:
        daemon = make_daemon()
        fast_room = {**ROOM, "project_slug": "fast", "chat_id": "!fast:matrix.org"}
        roster_reads = 0

        def get_rooms() -> list[dict]:
            nonlocal roster_reads
            roster_reads += 1
            if roster_reads == 1:
                raise sqlite3.OperationalError("database busy")
            return [ROOM, fast_room]

        daemon._get_polled_rooms = Mock(side_effect=get_rooms)
        daemon._seed_watermarks_if_needed = AsyncMock()
        daemon.sync_all_bot_avatars = AsyncMock()
        daemon._run_beeper_ws = AsyncMock()
        daemon._ws_connection = Mock()
        msg_started = asyncio.Event()
        sync_started = asyncio.Event()
        subscription_started = asyncio.Event()
        fast_poll_while_busy = asyncio.Event()
        block = asyncio.Event()

        async def poll_messages(room: dict) -> None:
            if room == ROOM:
                async with daemon._room_locks.setdefault(room["chat_id"], asyncio.Lock()):
                    msg_started.set()
                    await block.wait()
            elif msg_started.is_set() and sync_started.is_set() and subscription_started.is_set():
                fast_poll_while_busy.set()

        async def sync() -> None:
            sync_started.set()
            await block.wait()

        async def subscribe() -> None:
            subscription_started.set()
            await block.wait()

        daemon._refresh_ws_subscriptions = AsyncMock(side_effect=subscribe)
        daemon._poll_room_messages = AsyncMock(side_effect=poll_messages)
        daemon.run_sync_cycle_once = AsyncMock(side_effect=sync)
        daemon.beeper.get_chat = AsyncMock()

        daemon.start()
        try:
            await asyncio.wait_for(fast_poll_while_busy.wait(), 1)
            assert sum(call.args == (ROOM,) for call in daemon._poll_room_messages.await_args_list) == 1
            daemon.run_sync_cycle_once.assert_awaited_once()
            daemon._refresh_ws_subscriptions.assert_awaited_once()
            daemon.beeper.get_chat.assert_not_awaited()
            assert daemon._last_error is None
            daemon.sync_all_bot_avatars.assert_not_awaited()
        finally:
            await daemon.stop()

    asyncio.run(run())


def test_running_roster_cache_observes_external_commits_and_closes_at_stop(tmp_path) -> None:
    async def run() -> None:
        db = Database(tmp_path / "roster.db")
        daemon = make_daemon(db)
        starting = asyncio.Event()
        read_roster = Mock(wraps=daemon._read_polled_rooms)
        daemon._read_polled_rooms = read_roster

        async def wait_running() -> None:
            starting.set()
            await asyncio.Event().wait()

        daemon._run_loop = wait_running
        db.set_setting("beeper_demo_chat_id", "")
        daemon.start()
        try:
            await asyncio.wait_for(starting.wait(), 1)
            before = daemon._get_polled_rooms()
            assert daemon._get_polled_rooms() == before
            read_roster.assert_called_once()
            reader = daemon._room_roster_reader

            with closing(sqlite3.connect(db.db_path)) as writer, writer:
                writer.execute("UPDATE project_groups SET name='Renamed', demo_chat_id='!new' WHERE slug='hypit'")
                writer.execute("UPDATE settings SET value='!legacy' WHERE key='beeper_demo_chat_id'")

            changed = daemon._get_polled_rooms()
            by_chat_id = {room["chat_id"]: room for room in changed}
            assert by_chat_id["!new"]["group_name"] == "Renamed"
            assert "!legacy" not in by_chat_id
            assert daemon._get_polled_rooms() == changed
            assert read_roster.call_count == 2

            reader.close()
            assert daemon._get_polled_rooms() == changed
            assert daemon._room_roster_cache is None
            daemon._room_roster_retry_at = 0.0
            assert daemon._get_polled_rooms() == changed
            reader = daemon._room_roster_reader
        finally:
            await daemon.stop()

        assert daemon._room_roster_reader is None
        assert daemon._room_roster_cache is None
        with pytest.raises(sqlite3.ProgrammingError):
            reader.execute("PRAGMA data_version")

    asyncio.run(run())


def test_websocket_reconnects_when_subscription_acknowledgement_is_incomplete(monkeypatch) -> None:
    from app import agent_daemon as daemon_module

    monkeypatch.setattr(daemon_module, "WS_SUBSCRIPTION_TIMEOUT", 0.05)

    async def run() -> None:
        daemon = make_daemon()
        daemon._get_polled_rooms = Mock(return_value=[ROOM])
        daemon._seed_watermarks_if_needed = AsyncMock()
        daemon.beeper._headers = Mock(return_value={"Authorization": "fixture"})
        daemon.beeper._base_url = Mock(return_value="http://localhost:23373")
        daemon._poll_room_messages = AsyncMock()
        daemon.run_sync_cycle_once = AsyncMock()
        first_timed_out = asyncio.Event()
        acknowledged = asyncio.Event()
        sockets = []

        class Socket:
            def __init__(self, omit_room):
                self.omit_room = omit_room
                self.frames = asyncio.Queue()

            async def send(self, frame):
                room_ids = [] if self.omit_room else json.loads(frame)["chatIDs"]
                self.frames.put_nowait(json.dumps({"type": "subscriptions.updated", "chatIDs": room_ids}))

            async def close(self, **_):
                self.frames.put_nowait(None)
                first_timed_out.set()

            def __aiter__(self):
                return self

            async def __anext__(self):
                frame = await self.frames.get()
                if frame is None:
                    raise StopAsyncIteration
                if not self.omit_room:
                    acknowledged.set()
                return frame

        @asynccontextmanager
        async def connect(*_, **__):
            socket = Socket(omit_room=not sockets)
            sockets.append(socket)
            yield socket

        monkeypatch.setattr(daemon_module, "connect", connect)
        daemon.start()
        try:
            await asyncio.wait_for(first_timed_out.wait(), 1)
            assert not daemon._ws_connected
            assert daemon._poll_room_messages.await_count > 1
            await asyncio.wait_for(acknowledged.wait(), 2)
            assert len(sockets) == 2
            assert daemon._ws_connected
            assert daemon._ws_subscribed_rooms == {ROOM["chat_id"]}
        finally:
            await daemon.stop()

    asyncio.run(run())
