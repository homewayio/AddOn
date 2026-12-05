"""Tests for the persistent Home Assistant WebSocket connection."""

# pylint: disable=import-error,no-name-in-module,protected-access

import logging
import threading
import unittest
from typing import Any, Dict, List, Optional, cast
from unittest.mock import patch

from homeway_linuxhost.ha.connection import Connection, PendingContexts
from homeway_linuxhost.ha.eventhandler import EventHandler
from homeway_linuxhost.ha.homecontext import HomeContext, HomeContextQueryResult
from homeway.buffer import Buffer
from homeway.compression import Compression
from homeway.httpsessions import HttpSessions
from homeway.interfaces import IWebSocketClient, WebSocketOpCode


class FakeWebSocket:
    """WebSocket fake that records when a message is sent."""

    def __init__(self) -> None:
        self.MessageSent = threading.Event()

    def Send(
        self,
        buffer: Buffer,
        msgStartOffsetBytes: Optional[int] = None,
        msgSize: Optional[int] = None,
        isData: bool = True,
    ) -> None:
        del buffer, msgStartOffsetBytes, msgSize, isData
        self.MessageSent.set()


class StateEventExposureTests(unittest.TestCase):
    """Exercise exposure checks across the WebSocket and upload workers."""

    def setUp(self) -> None:
        logger = logging.getLogger("test_ha_connection")
        # Drive the upload queue synchronously and keep temperature detection offline.
        with patch.object(threading.Thread, "start"):
            self.handler = EventHandler(logger, "test-plugin", None)
        self.context = HomeContext(logger, Connection(logger, self.handler), self.handler)
        self.handler.HomewayApiKey = "test-key"

    def state_changed(self, entityId: str) -> None:
        self.handler.OnEvent({
            "event_type": "state_changed",
            "data": {
                "entity_id": entityId,
                "old_state": {"state": "off", "attributes": {"friendly_name": "Hall"}},
                "new_state": {"state": "on", "attributes": {"friendly_name": "Hall"}},
            },
        }, None)

    def test_state_events_do_not_wait_for_the_entity_registry(self) -> None:
        # The same thread that dispatches this event must read the registry replies.
        with patch.object(self.context.CacheUpdatedEvent, "wait") as wait:
            self.state_changed("light.cold_cache")
            self.context.FullEntityMap = {
                "light.private": {},
                "light.alexa": {"options": {"cloud.alexa": {"should_expose": True}}},
            }
            self.state_changed("light.missing")
            self.state_changed("light.private")
            self.state_changed("light.alexa")
            wait.assert_not_called()
        queued = self.handler.EventSendThreadedQueue.Queue
        self.assertEqual([(event["EntityId"], needsLookup) for event, needsLookup in queued], [
            ("light.cold_cache", True), ("light.missing", True), ("light.alexa", False),
        ])
        self.assertTrue(queued[-1][0]["IsUpdateForAlexa"])
        self.assertFalse(queued[-1][0]["IsUpdateForGoogle"])

    def test_upload_worker_uses_refreshed_exposure_for_cache_misses(self) -> None:
        self.state_changed("light.private")
        self.state_changed("light.new")

        def publish_registry(timeout: float) -> bool:
            del timeout
            self.context.FullEntityMap = {
                "light.private": {},
                "light.new": {"options": {"cloud.google_assistant": {"should_expose": True}}},
            }
            return True

        with patch.object(self.context.CacheUpdatedEvent, "wait", side_effect=publish_registry) as wait, patch.object(
            HttpSessions, "GetSession"
        ) as getSession:
            post = getSession.return_value.post
            post.return_value.status_code = 200
            self.assertTrue(self.handler._ProcessSendEvents(self.handler.EventSendThreadedQueue.Queue))
            wait.assert_called_once()
            post.assert_called_once()
            events = post.call_args[1]["json"]["Events"]
            self.assertEqual([event["EntityId"] for event in events], ["light.new"])
            self.assertFalse(events[0]["IsUpdateForAlexa"])
            self.assertTrue(events[0]["IsUpdateForGoogle"])

    def test_failed_entity_registry_preserves_snapshot_until_valid_empty_reply(self) -> None:
        registry = HomeContextQueryResult()
        empty = {"success": True, "result": []}
        registry.Devices = registry.Areas = registry.Floors = registry.Labels = empty
        self.context.FullEntityMap = {"light.hall": {"name": "Hall"}}
        for response in (None, {"success": False}, {"success": True}):
            registry.Entities = response
            with self.assertLogs(self.context.Logger, level="WARNING"):
                self.assertIsNone(self.context._HandleAllObjectsResult(registry))
            self.assertIn("light.hall", self.context.FullEntityMap)
            self.assertFalse(self.context.CacheUpdatedEvent.is_set())

        registry.Entities = empty
        with patch.object(Compression, "Get"):
            self.assertEqual(self.context._HandleAllObjectsResult(registry), (0, 0))
        self.assertEqual(self.context.FullEntityMap, {})
        self.assertTrue(self.context.CacheUpdatedEvent.is_set())


class HomeAssistantConnectionTests(unittest.TestCase):
    """Exercise connection teardown behavior."""

    def test_close_wakes_pending_send_and_receive(self) -> None:
        connection = Connection(
            logging.getLogger("test_ha_connection"), cast(EventHandler, object())
        )
        websocket = FakeWebSocket()
        connection.Ws = cast(Any, websocket)
        connection.IsConnected = True
        responses: List[Optional[Dict[str, Any]]] = []

        worker = threading.Thread(
            target=lambda: responses.append(
                connection.SendAndReceiveMsg(
                    {"type": "test/pending"}, timeoutSec=5.0
                )
            ),
            daemon=True,
        )
        worker.start()
        self.assertTrue(websocket.MessageSent.wait(1.0))

        connection.Closed(cast(IWebSocketClient, websocket))
        worker.join(1.0)

        self.assertFalse(worker.is_alive())
        self.assertEqual(responses, [None])
        self.assertFalse(connection.IsConnected)
        self.assertIsNone(connection.Ws)
        self.assertEqual(connection.PendingContexts, {})

    def test_stale_close_does_not_reset_current_connection(self) -> None:
        connection = Connection(
            logging.getLogger("test_ha_connection"), cast(EventHandler, object())
        )
        currentWebsocket = FakeWebSocket()
        oldWebsocket = FakeWebSocket()
        connection.Ws = cast(Any, currentWebsocket)
        connection.IsConnected = True

        connection.Closed(cast(IWebSocketClient, oldWebsocket))

        self.assertTrue(connection.IsConnected)
        self.assertIs(connection.Ws, currentWebsocket)

    def test_stale_data_does_not_authenticate_current_connection(self) -> None:
        connection = Connection(
            logging.getLogger("test_ha_connection"), cast(EventHandler, object())
        )
        currentWebsocket = FakeWebSocket()
        oldWebsocket = FakeWebSocket()
        connection.Ws = cast(Any, currentWebsocket)

        connection._OnData(
            cast(IWebSocketClient, oldWebsocket),
            Buffer(b'{"type":"auth_ok"}'),
            WebSocketOpCode.TEXT,
        )

        self.assertFalse(connection.IsConnected)

    def test_result_that_becomes_stale_cannot_complete_a_new_request(self) -> None:
        connection = Connection(
            logging.getLogger("test_ha_connection"), cast(EventHandler, object())
        )
        oldWebsocket = FakeWebSocket()
        currentWebsocket = FakeWebSocket()
        connection.Ws = cast(Any, oldWebsocket)
        connection.IsConnected = True
        pendingContext = PendingContexts()
        connection.PendingContexts[1] = pendingContext

        class SwitchingBuffer:
            """Switch connections after the callback's initial identity check."""

            def GetBytesLike(self) -> bytes:
                with connection.PendingContextsLock:
                    connection.Ws = cast(Any, currentWebsocket)
                return b'{"id":1,"type":"result","success":true,"result":{}}'

        connection._OnData(
            cast(IWebSocketClient, oldWebsocket),
            cast(Buffer, SwitchingBuffer()),
            WebSocketOpCode.TEXT,
        )

        self.assertFalse(pendingContext.Event.is_set())
        self.assertIsNone(pendingContext.Response)

    def test_auth_keeps_expected_restart_armed_until_config_is_resolved(self) -> None:
        connection = Connection(
            logging.getLogger("test_ha_connection"), cast(EventHandler, object())
        )
        websocket = FakeWebSocket()
        connection.Ws = cast(Any, websocket)
        connection.SetServerRestartExpected()

        with patch.object(connection, "_OnConnected"):
            connection._OnData(
                cast(IWebSocketClient, websocket),
                Buffer(b'{"type":"auth_ok"}'),
                WebSocketOpCode.TEXT,
            )

        self.assertTrue(connection.IsConnected)
        self.assertTrue(connection.ServerRestartExpected.is_set())

    def test_expected_restart_reconnect_state_has_a_bounded_budget(self) -> None:
        connection = Connection(
            logging.getLogger("test_ha_connection"), cast(EventHandler, object())
        )
        connection.SetServerRestartExpected()

        for _ in range(Connection.c_ExpectedServerRestartReconnectMaxAttempts):
            self.assertTrue(connection._ShouldUseExpectedServerRestartReconnect())

        self.assertFalse(connection._ShouldUseExpectedServerRestartReconnect())
        self.assertFalse(connection.ServerRestartExpected.is_set())
        self.assertEqual(connection.ServerRestartReconnectAttempt, 0)


if __name__ == "__main__":
    unittest.main()
