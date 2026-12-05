"""Wyoming STT event and single-stream ownership checks."""

import asyncio
import logging
import unittest
from unittest.mock import AsyncMock, Mock, patch

from wyoming.asr import Transcript
from wyoming.audio import AudioChunk, AudioStart, AudioStop
from wyoming.error import Error
from wyoming.event import Event

from homeway_linuxhost.sage.fibermanager import FiberManager, ListenResult
from homeway_linuxhost.sage.interfaces import ISageHandler
from homeway_linuxhost.sage.sagetranscribehandler import SageTranscribeHandler


def chunk(data: bytes) -> Event:
    """Build an audio chunk with the same format Home Assistant sends to Sage."""
    return AudioChunk(rate=16000, width=2, channels=1, audio=data).event()


class SageTranscribeTests(unittest.TestCase):
    """Exercise a single Wyoming recording and its shared connection to the service."""

    def setUp(self) -> None:
        # Advance the handler's clock between chunks so the buffering and duration checks are repeatable.
        clockPatch = patch("homeway_linuxhost.sage.sagetranscribehandler.time")
        self.addCleanup(clockPatch.stop)
        self.clock = clockPatch.start()
        self.clock.monotonic.return_value = 100.0
        self.client = Mock(spec=ISageHandler)
        self.fiber = Mock(spec=FiberManager)
        self.fiber.Listen = AsyncMock(return_value=ListenResult.Success())
        self.handler = self.new_handler(self.client)

    def new_handler(self, client: ISageHandler) -> SageTranscribeHandler:
        """Start a recording using the same fiber manager as the other connections."""
        return SageTranscribeHandler(logging.getLogger(__name__), client, self.fiber, "fr-FR",
                                     AudioStart(rate=16000, width=2, channels=1).event())

    def send(self, event: Event) -> None:
        asyncio.run(self.handler.HandleStreamingAudio(event))

    def test_first_audio_opens_stream_then_batches_and_flushes(self) -> None:
        self.send(chunk(b""))
        self.fiber.Listen.assert_not_awaited()
        self.send(chunk(b"aa"))
        self.assertEqual(self.fiber.Listen.await_count, 1)

        # The second chunk stays buffered until the next one passes the 200ms mark.
        self.clock.monotonic.return_value = 100.1
        self.send(chunk(b"bb"))
        self.assertEqual(self.fiber.Listen.await_count, 1)
        self.clock.monotonic.return_value = 100.21
        self.send(chunk(b"cc"))

        # audio-stop must flush the fourth chunk even though the clock hasn't advanced again.
        self.send(chunk(b"dd"))
        self.fiber.Listen.return_value = ListenResult.Success("lumière")
        self.send(AudioStop().event())
        uploads = [call.args for call in self.fiber.Listen.await_args_list]
        self.assertEqual([(args[0], bytes(args[1].GetBytesLike())) for args in uploads],
                         [(False, b"aa"), (False, b"bbcc"), (True, b"dd")])
        self.assertTrue(all(args[3:] == (16000, 1, 2, "fr-FR") for args in uploads))
        self.send(AudioStop().event())
        self.client.write_event.assert_awaited_once_with(Transcript(text="lumière").event())

    def test_no_audio_returns_empty_transcript(self) -> None:
        self.send(chunk(b""))
        self.send(AudioStop().event())
        self.fiber.Listen.assert_not_awaited()
        self.client.write_event.assert_awaited_once_with(Transcript(text="").event())

    def test_no_words_is_success_even_when_final_buffer_is_empty(self) -> None:
        self.send(chunk(b"aa"))
        self.fiber.Listen.return_value = ListenResult.Success("")
        self.send(AudioStop().event())
        self.assertEqual(bytes(self.fiber.Listen.await_args.args[1].GetBytesLike()), b"")
        self.client.write_event.assert_awaited_once_with(Transcript(text="").event())

    def test_upload_error_ends_recording_immediately(self) -> None:
        self.fiber.Listen.return_value = ListenResult.Failure("Quota reached")
        self.send(chunk(b"aa"))
        self.client.write_event.assert_awaited_once_with(Error(text="Quota reached").event())
        self.send(chunk(b"bb"))
        self.send(AudioStop().event())
        self.fiber.Listen.assert_awaited_once()
        self.client.write_event.assert_awaited_once()

    def test_final_provider_error_is_not_a_transcript(self) -> None:
        self.send(chunk(b"aa"))
        self.fiber.Listen.return_value = ListenResult.Failure("Unavailable")
        self.send(AudioStop().event())
        self.client.write_event.assert_awaited_once_with(Error(text="Unavailable").event())

    def test_disconnect_aborts_only_once(self) -> None:
        self.send(chunk(b"aa"))
        self.fiber.ResetListen.reset_mock()
        self.handler.Abort()
        self.handler.Abort()
        self.send(AudioStop().event())
        self.fiber.ResetListen.assert_called_once()
        self.fiber.Listen.assert_awaited_once()
        self.client.write_event.assert_not_awaited()

    def test_elapsed_limit_matches_service(self) -> None:
        self.send(chunk(b"aa"))
        self.clock.monotonic.return_value += 30.0
        self.send(chunk(b"bb"))
        self.assertEqual(self.fiber.Listen.await_count, 2)
        self.clock.monotonic.return_value += 0.01
        self.send(chunk(b"cc"))
        self.send(AudioStop().event())
        self.assertEqual(self.fiber.Listen.await_count, 2)
        event = self.client.write_event.await_args.args[0]
        self.assertTrue(Error.is_type(event.type))
        self.assertIn("30 seconds", Error.from_event(event).text)
        self.assertIsNone(self.fiber.ListenOwner)

    def test_late_stop_and_disconnect_preserve_replacement(self) -> None:
        self.send(chunk(b"aa"))
        client = Mock(spec=ISageHandler)
        replacement = self.new_handler(client)
        asyncio.run(replacement.HandleStreamingAudio(chunk(b"bb")))

        # The first client is still connected. Its stop and disconnect both belong to the old recording.
        self.fiber.ResetListen.reset_mock()
        self.send(AudioStop().event())
        self.handler.Abort()
        self.fiber.ResetListen.assert_not_called()
        self.assertTrue(Error.is_type(self.client.write_event.await_args.args[0].type))
        self.fiber.Listen.return_value = ListenResult.Success("oui")
        asyncio.run(replacement.HandleStreamingAudio(AudioStop().event()))
        client.write_event.assert_awaited_once_with(Transcript(text="oui").event())
