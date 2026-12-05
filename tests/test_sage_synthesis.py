"""Regression checks for Sage language selection and Wyoming synthesis replies."""

# pylint: disable=import-error,no-name-in-module,protected-access

import asyncio
import logging
import threading
import unittest
from typing import Awaitable, Callable, Dict, List, Optional, Tuple
from unittest.mock import Mock, patch

from wyoming.event import Event, async_read_event, async_write_event

from homeway_linuxhost.sage.fibermanager import SpeakDataResponse
from homeway_linuxhost.sage.sagehandler import SageHandler
from homeway_linuxhost.sage.sagelanguage import SageLanguage

from homeway.buffer import Buffer


class TestSageSynthesis(unittest.TestCase):
    def test_discovery_advertises_streaming_synthesis(self) -> None:
        ttsProgram = {
            "Name": "Sage", "Description": "Speech", "Version": "1",
            "Attribution": {"Name": "Test", "Url": "https://example.com"}, "Options": [],
        }
        models = {"SpeechToText": [], "LlmChat": [], "TextToSpeech": [ttsProgram]}
        info = SageHandler.BuildInfoEvent({"Result": models}, None, logging.getLogger(__name__))
        self.assertIs(info.event().data["tts"][0]["supports_synthesize_streaming"], True)

    def test_pipeline_fallback_uses_engine_voice_and_preferred_pipeline(self) -> None:
        # Drive the refresh ourselves so we know exactly which pipeline list Sage has seen.
        haWebsocket = Mock()
        with patch.object(threading.Thread, "start"):
            language = SageLanguage(logging.getLogger(__name__), haWebsocket, "West Wing")

        # Put Piper and the other Homeway instance first. Neither should decide which language
        # West Wing uses. For voice A we have two valid choices, so HA's preferred pipeline wins.
        sageEngine = "tts.west_wing_homeway_sage"
        pipelines = [
            {"tts_engine": "tts.piper", "tts_language": "de-DE"},
            {"tts_engine": "tts.east_homeway_sage", "tts_voice": "B", "tts_language": "it-IT"},
            {"id": "other", "tts_engine": sageEngine, "tts_voice": "A", "tts_language": "en-US"},
            {"tts_engine": sageEngine, "tts_voice": "B", "tts_language": "fr-FR"},
            {"id": "main", "tts_engine": sageEngine, "tts_voice": "A", "tts_language": "en-GB"},
            {"conversation_engine": "conversation.west_wing_homeway_sage", "language": "es"},
        ]
        haWebsocket.SendAndReceiveMsg.return_value = {"result": {"preferred_pipeline": "main", "pipelines": pipelines}}
        self.assertTrue(language._RefreshPipelineInfo())
        self.assertEqual(language.GetTtsLanguage("B"), "fr-FR")
        self.assertEqual(language.GetTtsLanguage("A"), "en-GB")
        self.assertEqual(language.GetTtsLanguage(), "en-GB")
        self.assertEqual(language.GetConversationLanguage(), "es")
        # A dropped HA connection should leave the last good settings in place.
        haWebsocket.SendAndReceiveMsg.return_value = None
        self.assertFalse(language._RefreshPipelineInfo())
        self.assertEqual(language.GetTtsLanguage("B"), "fr-FR")
        # If HA actually returns an empty list, the pipelines are gone and we should forget those settings.
        haWebsocket.SendAndReceiveMsg.return_value = {"result": {"pipelines": []}}
        self.assertTrue(language._RefreshPipelineInfo())
        self.assertEqual(language.TtsLanguagesByVoice, {})
        self.assertIsNone(language.TtsLanguage)
        self.assertIsNone(language.ConversationLanguage)

    def test_synthesis_events_over_wyoming(self) -> None:
        asyncio.run(self._CheckSynthesis())

    async def _CheckSynthesis(self) -> None:
        fiber = Mock()
        language = Mock()
        language.GetTtsLanguage.return_value = "it-IT"
        requests: List[Tuple[str, Optional[str], Optional[str]]] = []
        finishFirstReply = asyncio.Event()

        # The "failed" reply gets one chunk out before the service fails. For "silent" the
        # service returns successfully but never sends any audio.
        async def speak(text: str, voiceName: Optional[str], languageCode: Optional[str],
                        onAudio: Callable[[SpeakDataResponse], Awaitable[bool]]) -> bool:
            requests.append((text, voiceName, languageCode))
            if text != "silent":
                await onAudio(SpeakDataResponse(Buffer(b"\x01\x02"), 0, 16000, 1, 2, False))
            if text == "First reply.":
                await finishFirstReply.wait()
                await onAudio(SpeakDataResponse(Buffer(b"\x03\x04"), 0, 16000, 1, 2, True))
            return text != "failed"
        fiber.Speak = speak

        # Use the real Wyoming handler so we can check the order HA would actually read the events in.
        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            handler = SageHandler(logging.getLogger(__name__), Mock(), fiber, Mock(), Mock(), language, Mock(), reader, writer)
            try:
                await handler.run()
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        async with server:
            self.assertTrue(server.sockets)
            port = server.sockets[0].getsockname()[1]

            async def request(text: str, voice: Dict[str, str]) -> List[str]:
                reader, writer = await asyncio.open_connection("127.0.0.1", port)
                try:
                    await async_write_event(Event(type="synthesize", data={"text": text, "voice": voice}), writer)
                    events: List[str] = []
                    while True:
                        event = await asyncio.wait_for(async_read_event(reader), 2)
                        if event is None:
                            return events
                        events.append(event.type)
                        if event.type == "synthesize-stopped":
                            return events
                finally:
                    writer.close()
                    await writer.wait_closed()

            # The emoji takes two UTF-16 units, so it won't fit in the one remaining slot.
            # Also check that the language on this request takes priority over the cached Italian voice.
            text = "x" * 3999 + "\U0001f600"
            self.assertEqual(await request(text, {"name": "A", "language": "fr-CA"}),
                             ["audio-start", "audio-chunk", "audio-stop", "synthesize-stopped"])
            self.assertEqual(requests[-1], ("x" * 3999, "A", "fr-CA"))
            language.GetTtsLanguage.assert_not_called()

            # Once the service fails, HA should see Error even if some audio has already arrived.
            # Sending either stop event first would let HA treat that partial reply as complete.
            self.assertEqual(await request("failed", {"name": "B"}), ["audio-start", "audio-chunk", "error"])
            self.assertEqual(requests[-1], ("failed", "B", "it-IT"))
            language.GetTtsLanguage.assert_called_once_with("B")
            self.assertEqual(await request("silent", {}), ["error"])

            # Keep this connection open across replies so we can catch any leftover chunks, voice,
            # or stop events from the previous request.
            reader, writer = await asyncio.open_connection("127.0.0.1", port)

            async def expectEvent(eventType: str, payload: Optional[bytes] = None) -> None:
                event = await asyncio.wait_for(async_read_event(reader), timeout=2)
                assert event is not None
                self.assertEqual(event.type, eventType)
                if payload is not None:
                    self.assertEqual(event.payload, payload)

            requests.clear()
            try:
                # HA sends the complete text for older servers as well as the chunks. The start
                # event selects the voice and language even if the compatibility message omits the language.
                await async_write_event(Event(type="synthesize-start", data={"voice": {"name": "A", "language": "fr-CA"}}), writer)
                await async_write_event(Event(type="synthesize-chunk", data={"text": "First "}), writer)
                await async_write_event(Event(type="synthesize-chunk", data={"text": "reply."}), writer)
                await async_write_event(Event(type="synthesize", data={"text": "First reply.", "voice": {"name": "A"}}), writer)

                # The complete text is enough to start speaking. Wait for the first PCM before we
                # send stop or let the service finish, so waiting on either one would time out here.
                await expectEvent("audio-start")
                await expectEvent("audio-chunk", b"\x01\x02")
                self.assertEqual(requests, [("First reply.", "A", "fr-CA")])
                await async_write_event(Event(type="synthesize-stop"), writer)
                finishFirstReply.set()
                await expectEvent("audio-chunk", b"\x03\x04")
                await expectEvent("audio-stop")
                await expectEvent("synthesize-stopped")

                # A streaming client can also send only the chunks and stop.
                await async_write_event(Event(type="synthesize-start", data={"voice": {"name": "B", "language": "de-DE"}}), writer)
                await async_write_event(Event(type="synthesize-chunk", data={"text": "Guten"}), writer)
                await async_write_event(Event(type="synthesize-chunk", data={"text": " Tag."}), writer)
                await async_write_event(Event(type="synthesize-stop"), writer)
                await expectEvent("audio-start")
                await expectEvent("audio-chunk", b"\x01\x02")
                await expectEvent("audio-stop")
                await expectEvent("synthesize-stopped")
                self.assertEqual(requests, [("First reply.", "A", "fr-CA"), ("Guten Tag.", "B", "de-DE")])
            finally:
                finishFirstReply.set()
                writer.close()
                await writer.wait_closed()
