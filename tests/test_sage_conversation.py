"""Conversation metadata, room selection, and text limits for Wyoming chat."""

# pylint: disable=protected-access

import json
import logging
import unittest
from typing import Any, Dict, Optional
from unittest.mock import AsyncMock, Mock, patch

from wyoming.asr import Transcript
from wyoming.error import Error
from wyoming.handle import Handled

from homeway_linuxhost.ha.homecontext import AssistantDeviceContext, HomeContext, HomeContextQueryResult
from homeway_linuxhost.sage.fibermanager import FiberManager
from homeway_linuxhost.sage.sagehandler import SageHandler
from homeway_linuxhost.sage.sagehistory import SageHistory
from homeway.buffer import Buffer
from homeway.compression import Compression


class ConversationTests(unittest.IsolatedAsyncioTestCase):
    """Send Wyoming transcripts through the handler and inspect what Sage sends to the service and HA."""

    async def test_shared_turns_retain_origin_and_use_their_request_language(self) -> None:
        logger = logging.getLogger("test_sage_conversation")
        history = SageHistory(logger)
        home = Mock()
        home.GetStatesAndLiveContext.return_value = (None, None)
        language = Mock()
        language.GetConversationLanguage.return_value = "en"
        manager = Mock()
        # Each emoji takes two UTF-16 code units on the service. The first answer exceeds both text limits.
        manager.Chat = AsyncMock(side_effect=["🙂" * 2100, "second answer", "third answer"])
        handler = SageHandler(logger, Mock(), manager, home, history, language, Mock(), Mock(), Mock())

        with patch.object(handler, "write_event", new_callable=AsyncMock) as write:
            firstTranscript = Transcript("a" * 2100, language="fr", context={
                "conversation_id": "first",
                "satellite_id": "assist_satellite.hall",
                "device_id": "hall",
            })
            await handler.handle_event(firstTranscript.event())
            assert write.await_args is not None
            spokenReply = Handled.from_event(write.await_args.args[0])
            assert spokenReply.text == "🙂" * 2000
            home.GetStatesAndLiveContext.assert_called_once_with("assist_satellite.hall", "hall")
            language.GetConversationLanguage.assert_not_called()

            # The next request has a different ID. The third comes from a client that sends no context at all.
            await handler.handle_event(Transcript("second", context={"conversation_id": "second"}).event())
            await handler.handle_event(Transcript("third").event())

        # The third request should still contain all earlier turns, including the shorter history copy of the first reply.
        messages = json.loads(manager.Chat.await_args.args[0])["Messages"]
        assert messages == [
            {"Type": "User", "Text": "a" * 2000, "ConversationId": "first"},
            {"Type": "Assistant", "Text": "🙂" * 1000, "ConversationId": "first"},
            {"Type": "User", "Text": "second", "ConversationId": "second"},
            {"Type": "Assistant", "Text": "second answer", "ConversationId": "second"},
            {"Type": "User", "Text": "third"},
        ]
        assert history.GetHistoryMessagesJsonObj()[-1] == {"Type": "Assistant", "Text": "third answer"}
        assert [call.args[-1] for call in manager.Chat.await_args_list] == ["fr", "en", "en"]


    async def test_auth_abort_is_a_wyoming_error_and_never_enters_assistant_history(self) -> None:
        logger = logging.getLogger(__name__)
        history = SageHistory(logger)
        home = Mock()
        home.GetStatesAndLiveContext.return_value = (None, None)
        home.GetSageHomeContext.return_value = None
        manager = FiberManager(logger)
        fabric = Mock()
        manager.SetFabric(fabric)
        handler = SageHandler(logger, fabric, manager, home, history, Mock(), Mock(), Mock(), Mock())

        def abort() -> bool:
            context = next(iter(manager.StreamContextMap.values()))
            context.IsAborted = True
            context.StatusCode = 401
            context.Event.set()
            return True

        with patch.object(manager, "_SendStreamMessage", side_effect=lambda *_: abort()), \
             patch.object(handler, "write_event", new_callable=AsyncMock) as write, \
             patch.object(handler, "stop", new_callable=AsyncMock):
            assert not await handler.handle_event(Transcript("Hello", language="en").event())
            assert write.await_args is not None
            error = Error.from_event(write.await_args.args[0])
            assert "link" in error.text
            assert history.GetHistoryMessagesJsonObj() == [{"Type": "User", "Text": "Hello"}]

            # The same service status during synthesis must reach HA before any audio stop.
            write.reset_mock()
            assert not await handler._Speak("Hello", {"language": "en"})
            write.assert_awaited_once()
            assert "link" in Error.from_event(write.await_args.args[0]).text

    async def test_early_upload_abort_preserves_service_status(self) -> None:
        manager = FiberManager(logging.getLogger(__name__))
        manager.SetFabric(Mock())

        def abort() -> bool:
            context = next(iter(manager.StreamContextMap.values()))
            context.IsAborted = True
            context.StatusCode = 413
            return True

        with patch.object(manager, "_SendStreamMessage", side_effect=lambda *_: abort()):
            result = await manager.Listen(False, Buffer(b"aa"), 1, 16000, 1, 2, "fr")
        assert "413" in (result.Error or "")


class RoomContextTests(unittest.TestCase):
    """Resolve the room from the same device and entity registry data HA supplies to the add-on."""

    def test_satellites_on_one_device_honor_entity_area_overrides(self) -> None:
        home = HomeContext(logging.getLogger("test_sage_conversation"), Mock(), Mock())
        registry = HomeContextQueryResult()
        registry.Floors = {"success": True, "result": [{"floor_id": "ground"}, {"floor_id": "upper"}]}
        registry.Areas = {"success": True, "result": [
            {"area_id": "hall", "floor_id": "ground"},
            {"area_id": "office", "floor_id": "upper"},
        ]}
        registry.Devices = {"success": True, "result": [{"id": "host", "area_id": "hall"}]}
        registry.Entities = {"success": True, "result": [
            {"id": "one", "entity_id": "assist_satellite.hall", "device_id": "host"},
            {"id": "two", "entity_id": "assist_satellite.office", "device_id": "host", "area_id": "office"},
        ]}
        registry.Labels = {"success": True, "result": []}
        with patch.object(Compression, "Get"):
            home._HandleAllObjectsResult(registry)

        # An entity ID identifies the upstairs satellite. With only the host device ID, all we know is the host's room.
        location = home._BuildLiveContext(None, "assist_satellite.office", "host")["RequestLocationContext"]
        self.assertEqual(location["area_id"], "office")
        self.assertEqual(location["floor_id"], "upper")
        deviceLocation = home._BuildLiveContext(None, deviceId="host")["RequestLocationContext"]
        self.assertEqual(deviceLocation["area_id"], "hall")
        self.assertEqual(deviceLocation["entity_id"], "None")

    def test_explicit_room_survives_missing_states(self) -> None:
        home = HomeContext(logging.getLogger(__name__), Mock(), Mock())
        home.AssistantDeviceContexts = [AssistantDeviceContext("assist_satellite.hall", "device", "hall", "ground")]
        with patch.object(home, "_QueryCurrentState", return_value=None), patch.object(Compression, "Get") as compression:
            states, live = home.GetStatesAndLiveContext("assist_satellite.hall", "device")
            self.assertIsNone(states)
            self.assertIsNotNone(live)
            data = compression.return_value.Compress.call_args.args[1]
            self.assertEqual(json.loads(bytes(data.GetBytesLike()))["RequestLocationContext"]["area_id"], "hall")
            self.assertEqual(home.GetStatesAndLiveContext(), (None, None))

    def test_origin_precedes_activity_and_unrelated_rooms_stay_out(self) -> None:
        home = HomeContext(logging.getLogger("test_sage_conversation"), Mock(), Mock())
        hall = AssistantDeviceContext("assist_satellite.hall", "hall-device", "hall", "ground")
        office = AssistantDeviceContext("assist_satellite.office", "office-device", "office", "upper")
        home.AssistantDeviceContexts = [hall, office]
        home.FullDeviceAndEntityTree = [
            {"floor_id": "ground", "areas": [{"area_id": "kitchen", "devices": [{"id": "tablet"}]}]},
        ]

        # Keep the office active through every request so an accidental fallback would show up in the result.
        def location(satellite: Optional[str] = None, device: Optional[str] = None) -> Dict[str, Any]:
            return home._BuildLiveContext(office.EntityId, satellite, device)["RequestLocationContext"]

        self.assertEqual(location(hall.EntityId, office.DeviceId)["area_id"], "hall")
        self.assertEqual(location("assist_satellite.unregistered", hall.DeviceId)["area_id"], "hall")
        self.assertEqual(location(device="tablet"), {
            "entity_id": "None", "device_id": "tablet", "area_id": "kitchen", "floor_id": "ground",
        })
        self.assertEqual(location("assist_satellite.missing", "missing")["area_id"], "None")
        self.assertEqual(location()["area_id"], "office")
