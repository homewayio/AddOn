"""Regression tests for Wyoming discovery and speech stream completion."""

# pylint: disable=import-error,no-name-in-module,protected-access

import asyncio
import errno
import threading
import unittest
from typing import Optional
from unittest.mock import AsyncMock, Mock, patch

import octoflatbuffers
from zeroconf import NonUniqueNameException, NotRunningException

from homeway_linuxhost.sage import sagehost
from homeway_linuxhost.sage.fibermanager import FiberManager
from homeway_linuxhost.sage.sagehost import SageHost

from homeway.buffer import Buffer
from homeway.Proto.SageDataTypesFormats import SageDataTypesFormats
from homeway.Proto.SageOperationTypes import SageOperationTypes
from homeway.sentry import Sentry


class SageDiscoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.logger = Mock()
        with patch.object(threading.Thread, "start"):
            self.host = SageHost(self.logger, "test", Mock(), Mock(), "West Wing", None, 12027)
        self.host.PluginId = "test-installation"
        self.host.Fabric = Mock()
        self.host.FiberManager = Mock()

    def test_busy_port_is_never_advertised(self) -> None:
        server = AsyncMock()
        server.start.side_effect = OSError(errno.EADDRINUSE, "occupied")
        with patch.object(sagehost.AsyncServer, "from_uri", return_value=server) as create, \
             patch.object(self.host, "_AdvertiseServer") as advertise:
            asyncio.run(self.host._ServerThread())
            create.assert_called_once_with("tcp://0.0.0.0:12027")
            advertise.assert_not_called()
            self.assertIn("12027", self.logger.error.call_args.args[0])
            self.assertIn("sage_port", self.logger.error.call_args.args[0])

    def test_network_and_collision_retries_do_not_restart_the_listener(self) -> None:
        asyncio.run(self._check_discovery())

    async def _check_discovery(self) -> None:
        registered = asyncio.Event()
        server = AsyncMock()
        with patch.object(sagehost.AsyncServer, "from_uri", return_value=server), \
             patch.object(self.host, "_DiscoveryAddress", return_value=b"\x7f\x00\x00\x01"), \
             patch.object(sagehost, "AsyncZeroconf") as discovery, \
             patch.object(asyncio, "sleep", new_callable=AsyncMock) as sleep:
            register = AsyncMock(side_effect=[NotRunningException(), NonUniqueNameException(), NonUniqueNameException(), None])
            discovery.return_value.__aenter__.return_value.async_register_service = register
            self.logger.info.side_effect = lambda message: registered.set() if "discovery registered" in message else None
            task = asyncio.create_task(self.host._ServerThread())
            try:
                await asyncio.wait_for(registered.wait(), 2)
                server.start.assert_awaited_once()
                server.stop.assert_not_called()
                self.assertEqual([call.args[0] for call in sleep.await_args_list], [2, 4, 8])
                names = [call.args[0].name for call in register.await_args_list]
                self.assertEqual(names[:3], ["West_Wing_Homeway_Zeroconf._wyoming._tcp.local."] * 3)
                self.assertRegex(names[-1], r"^West_Wing_Homeway_Zeroconf_[a-f0-9]{8}\._wyoming\._tcp\.local\.$")
                self.assertEqual(register.await_args_list[-1].args[0].port, 12027)
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            self.assertEqual(discovery.return_value.__aexit__.await_count, 4)
            server.stop.assert_awaited_once()


class SageStreamTests(unittest.TestCase):
    def test_speech_close_with_and_without_audio_and_error(self) -> None:
        asyncio.run(self._check_speech_close())

    async def _check_speech_close(self) -> None:
        # Send real FlatBuffers messages into the add-on without opening a Fabric connection.
        logger = Mock()
        client = FiberManager(logger)
        service = FiberManager(logger)
        outgoing, incoming = Mock(), Mock()
        client.SetFabric(outgoing)
        service.SetFabric(incoming)

        def receive(buffer: Buffer, offset: int, size: int) -> bool:
            client.OnIncomingMessage(Buffer(buffer.Get()[offset:offset + size]))
            return True

        incoming.SendMsg.side_effect = receive

        def reply(payload: Optional[bytes], status: int, final: bool) -> None:
            builder = octoflatbuffers.Builder(200)
            stream = next(iter(client.StreamContextMap))
            fmt = service._CreateDataContext(builder, SageDataTypesFormats.AudioPCM, 16000, 1, 2) if payload is not None else None
            msg = service._CreateStreamMessage(builder, stream, SageOperationTypes.Speak,
                                               Buffer(payload) if payload is not None else None, fmt, status,
                                               isTransmissionDone=final)
            service._SendStreamMessage(builder, msg)

        async def speak(audio: Optional[bytes], code: int) -> bool:
            def send(*_args: object) -> bool:
                if audio is not None:
                    reply(audio, 200, False)
                reply(None, code, True)
                return True
            outgoing.SendMsg.side_effect = send
            return await client.Speak("Hello", None, "en", AsyncMock(return_value=True))

        with patch.object(Sentry, "OnException") as report:
            self.assertFalse(await speak(None, 200))
            self.assertIn("Speak", str(logger.error.call_args_list))
            self.assertNotIn("Listen", str(logger.error.call_args_list))
            self.assertTrue(await speak(b"\x01\x02", 200))
            self.assertFalse(await speak(b"", 200))
            self.assertFalse(await speak(None, 503))
            self.assertFalse(await speak(b"\x01\x02", 503))
            self.assertIn("503", str(logger.error.call_args))
            report.assert_not_called()
            self.assertFalse(client.StreamContextMap)
