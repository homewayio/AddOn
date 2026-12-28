"""Exercise HA WebSocket routing, proxy probes and read-only configurations."""

# pylint: disable=import-error,no-name-in-module,protected-access

import errno
import json
import logging
import threading
import unittest
from typing import Any, Dict, List, Optional
from unittest.mock import Mock, mock_open, patch

import requests

from homeway_linuxhost.ha.configmanager import ConfigManager
from homeway_linuxhost.ha.connection import Connection, PendingContexts
from homeway_linuxhost.ha.serverinfo import ServerInfo

from homeway.buffer import Buffer
from homeway.interfaces import WebSocketOpCode
from homeway.sentry import Sentry


class EventRoutingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.handler = Mock()
        self.ws = Mock()
        self.connection = Connection(logging.getLogger(__name__), self.handler)
        self.connection.Ws = self.ws
        self.connection.IsConnected = True

    def test_only_own_subscriptions_dispatch_including_immediate_replies(self) -> None:
        def send(buffer: Buffer, isData: bool) -> None:
            self.assertFalse(isData)
            msg = json.loads(buffer.GetBytesLike())
            self.assertEqual(msg["type"], "subscribe_events")
            reply = {"id": msg["id"], "type": "event", "event": {"event_type": msg["event_type"]}}
            self.connection._OnData(self.ws, Buffer(json.dumps(reply).encode()), WebSocketOpCode.TEXT)

        self.ws.Send.side_effect = send
        with patch.object(ServerInfo, "DetectXForwardedForHeaderSupportAsync"):
            self.connection._OnConnected()
        self.assertEqual(self.connection.EventSubscriptions, {1: "state_changed", 2: "entity_registry_updated"})
        self.assertEqual(self.handler.OnEvent.call_count, 2)
        self.handler.OnEvent.reset_mock()
        valid = b'{"id":1,"type":"event","event":{"event_type":"state_changed"}}'
        for message in (
            b'{"id":3,"type":"event","event":[{"slots":1}]}',
            b'{"id":4,"type":"event","event":[{"flow_id":"setup"}]}',
            b'{"id":5,"type":"event","event":{"event_type":"state_changed"}}',
            b'{"id":1,"type":"event","event":[]}',
            b'{"id":1,"type":"event","event":{"event_type":"entity_registry_updated"}}',
            b'{"id":true,"type":"event","event":{"event_type":"state_changed"}}',
            valid,
        ):
            self.connection._OnData(self.ws, Buffer(message), WebSocketOpCode.TEXT)
        self.handler.OnEvent.assert_called_once_with({"event_type": "state_changed"}, None)
        self.connection.Closed(self.ws)
        self.assertFalse(self.connection.EventSubscriptions)
        self.connection.Ws = Mock()
        self.connection.IsConnected = True
        self.connection._OnData(self.connection.Ws, Buffer(valid), WebSocketOpCode.TEXT)
        self.handler.OnEvent.assert_called_once()

    def test_concurrent_commands_reach_ha_in_id_order_without_waiting_for_replies(self) -> None:
        # Stall the first command just before enqueue. The next caller must wait
        # for enqueue, but must be free to send while the first waits for a reply.
        firstSending = threading.Event()
        secondAttempted = threading.Event()
        ids: List[int] = []
        replies: List[Optional[Dict[str, Any]]] = []
        sendLock = self.connection.MsgIdLock

        def acquire() -> bool:
            if sendLock.locked():
                secondAttempted.set()
            return sendLock.acquire()

        def send(buffer: Buffer, isData: bool) -> None:
            del isData
            msgId = json.loads(buffer.GetBytesLike())["id"]
            if msgId == 1:
                firstSending.set()
                secondAttempted.wait(2)
            ids.append(msgId)
            if msgId == 2:
                secondAttempted.set()
                reply = Buffer(b'{"id":1,"type":"result","success":true}')
                self.connection._OnData(self.ws, reply, WebSocketOpCode.TEXT)

        def query() -> None:
            replies.append(self.connection.SendAndReceiveMsg({"type": "get_states"}, timeoutSec=2))

        self.ws.Send.side_effect = send
        with patch.object(self.connection, "MsgIdLock") as lock:
            lock.__enter__.side_effect = acquire
            lock.__exit__.side_effect = sendLock.__exit__
            worker = threading.Thread(target=query, daemon=True)
            worker.start()
            self.assertTrue(firstSending.wait(2))
            self.connection.SendMsg({"type": "subscribe_events", "event_type": "state_changed"})
            worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(ids, [1, 2])
        self.assertEqual(replies, [{"id": 1, "type": "result", "success": True}])
        self.assertFalse(self.connection.PendingContexts)

    def test_one_shot_commands_cannot_leave_subscriptions(self) -> None:
        for command in ("subscribe_events", "config_entries/flow/subscribe", "bluetooth/subscribe_scanner_state"):
            self.assertIsNone(self.connection.SendAndReceiveMsg({"type": command}))
        self.ws.Send.assert_not_called()

    def test_unexpected_handshake_message_does_not_trigger_authentication(self) -> None:
        self.connection.IsConnected = False
        with patch.object(Sentry, "LogError"):
            self.connection._OnData(self.ws, Buffer(b'{"type":"event"}'), WebSocketOpCode.TEXT)
        self.ws.Send.assert_not_called()
        self.ws.Close.assert_called_once()

    def test_invalid_messages_do_not_leak_data_or_disrupt_later_complete_text(self) -> None:
        self.connection.EventSubscriptions[1] = "state_changed"
        with patch.object(Sentry, "LogError") as report, patch.object(Sentry, "OnException") as onException:
            for malformed in (b'{"private":"\xff"}', b'{"private":"\xc3\xa9\x07"}', b'[]'):
                self.connection._OnData(self.ws, Buffer(malformed), WebSocketOpCode.TEXT)
            self.connection._OnData(self.ws, Buffer(b"private"), WebSocketOpCode.BINARY)
            self.assertEqual([call.args[1]["offset"] for call in report.call_args_list], [12, 14, None, None])
            self.assertNotIn("private", str(report.call_args_list))
            onException.assert_not_called()
            # The socket client only calls us once the final frame arrives.
            frames = (b'{"id":1,"type":"event","event":{"event_type":"state_changed","name":"\xc3', b'\xa9"}}')
            self.connection._OnData(self.ws, Buffer(b"".join(frames)), WebSocketOpCode.TEXT)
            self.handler.OnEvent.assert_called_once_with({"event_type": "state_changed", "name": "é"}, None)
            self.ws.Close.assert_not_called()
            self.connection.PendingContexts[4] = PendingContexts()
            self.connection._OnData(self.ws, Buffer(b"{"), WebSocketOpCode.TEXT)
            self.ws.Close.assert_called_once()


class HeaderProbeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.logger = Mock()
        for name, value in (("c_ProbeDelaysSec", (0, 0, 0)), ("_ProbeFailureReported", False),
                            ("_ProbeCancelled", threading.Event()), ("AllowXForwardedForHeader", False)):
            option = patch.object(ServerInfo, name, value)
            option.start()
            self.addCleanup(option.stop)

    def test_api_and_frontend_retry_independently_and_do_not_share_credentials(self) -> None:
        with patch.object(requests, "get", side_effect=[
            requests.ReadTimeout(), Mock(status_code=200), requests.ConnectionError(), Mock(status_code=200),
        ]) as get, patch.object(Sentry, "LogError") as report:
            ServerInfo._DetectXForwardedForHeaderSupport(self.logger, threading.Event())
            self.assertTrue(ServerInfo.AllowXForwardedForHeader)
            self.assertEqual(["Authorization" in call.kwargs["headers"] for call in get.call_args_list], [True, True, False, False])
            report.assert_not_called()

    def test_unsupported_header_is_definitive_for_either_target(self) -> None:
        for statuses in ([400], [200, 400]):
            with patch.object(requests, "get", side_effect=[Mock(status_code=s) for s in statuses]) as get:
                ServerInfo._DetectXForwardedForHeaderSupport(self.logger, threading.Event())
                self.assertFalse(ServerInfo.AllowXForwardedForHeader)
                self.assertEqual(get.call_count, len(statuses))

    def test_persistent_failure_reported_once_until_recovery(self) -> None:
        for error, hint in ((requests.ConnectionError("connection refused"), "port"),
                            (requests.ConnectionError("failed to resolve private"), "DNS"),
                            (requests.exceptions.SSLError(), "HTTPS")):
            self.assertIn(hint, ServerInfo._ProbeFailureReason(error))
        with patch.object(requests, "get") as get, patch.object(Sentry, "LogError") as report:
            get.side_effect = requests.ConnectionError("failed to resolve private")
            for _ in range(2):
                ServerInfo._DetectXForwardedForHeaderSupport(self.logger, threading.Event())
            self.assertEqual(get.call_count, 6)
            self.assertFalse(ServerInfo.AllowXForwardedForHeader)
            report.assert_called_once()
            self.assertNotIn("private", str(report.call_args))
            get.side_effect = None
            get.return_value.status_code = 200
            ServerInfo._DetectXForwardedForHeaderSupport(self.logger, threading.Event())
            self.assertTrue(ServerInfo.AllowXForwardedForHeader)
            self.assertFalse(ServerInfo._ProbeFailureReported)

    def test_reconnect_cancels_an_inflight_success(self) -> None:
        # Reconnect while the first probe is waiting for its final HTTP response.
        with patch.object(threading, "Thread") as thread:
            ServerInfo.DetectXForwardedForHeaderSupportAsync(self.logger)
            old = thread.call_args.kwargs["target"]
            def reconnect(url: str, **_kwargs: object) -> Mock:
                if not url.endswith("/api/"):
                    ServerInfo.DetectXForwardedForHeaderSupportAsync(self.logger)
                return Mock(status_code=200)
            with patch.object(requests, "get", side_effect=reconnect):
                old()
            self.assertFalse(ServerInfo.AllowXForwardedForHeader)
            with patch.object(requests, "get", return_value=Mock(status_code=200)):
                thread.call_args.kwargs["target"]()
            self.assertTrue(ServerInfo.AllowXForwardedForHeader)
            ServerInfo.CancelXForwardedForProbe()
            self.assertFalse(ServerInfo.AllowXForwardedForHeader)


class AssistantConfigTests(unittest.TestCase):
    def test_access_denials_do_not_trigger_a_restart(self) -> None:
        manager = object.__new__(ConfigManager)
        manager.Logger = logging.getLogger(__name__)
        manager.RestartRequired = False
        for operation, error in (("read", PermissionError()), ("append", PermissionError()), ("append", OSError(errno.EROFS, "read-only"))):
            results = [mock_open(read_data="default_config:\n")(), error] if operation == "append" else [error]
            with patch.object(manager, "_GetConfigFilePath", return_value="configuration.yaml"), \
                 patch("builtins.open", side_effect=results), patch.object(Sentry, "OnException") as report, \
                 patch.object(manager, "RestartHomeAssistant") as restart, patch.object(manager.Logger, "warning") as warning:
                manager.UpdateConfigIfNeeded()
                self.assertIn("Cannot " + operation, warning.call_args.args[0])
                self.assertIn("assistant-manual-setup", warning.call_args.args[0])
                self.assertFalse(manager.RestartRequired)
                restart.assert_not_called()
                report.assert_not_called()
