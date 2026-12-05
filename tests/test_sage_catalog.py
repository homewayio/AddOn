"""Tests for Wyoming discovery while Sage refreshes its list of models and voices."""

# pylint: disable=import-error,no-name-in-module

import asyncio
import logging
import unittest
from functools import partial
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestServer

from homeway_linuxhost.sage.sagecatalog import SageCatalog
from homeway_linuxhost.sage.sagehandler import SageHandler


class SageCatalogTests(unittest.TestCase):
    """Use a local getmodels endpoint so the test can hold a refresh open or make it fail."""

    def test_catalog_refresh_lifecycle(self) -> None:
        asyncio.run(self.check_catalog_refresh_lifecycle())

    async def check_catalog_refresh_lifecycle(self) -> None:
        logger = logging.getLogger("test_sage_catalog")
        requestCount = 0
        responseStatus = 200
        programName = "First"
        requestStarted = asyncio.Event()
        sendResponse = asyncio.Event()

        async def models(request: web.Request) -> web.Response:
            nonlocal requestCount
            requestCount += 1
            self.assertEqual(request.headers["Accept-Encoding"], "gzip, deflate")
            requestStarted.set()
            await sendResponse.wait()
            program = {
                "Name": programName,
                "Description": "Speech",
                "Version": "1",
                "Attribution": {"Name": "Test", "Url": "https://example.com"},
                "Options": [],
            }
            result = {"SpeechToText": [], "LlmChat": [], "TextToSpeech": [program]}
            return web.json_response({"Result": result}, status=responseStatus)

        app = web.Application()
        app.router.add_get("/api/sage/getmodels", models)
        async with TestServer(app) as server:
            buildInfo = partial(SageHandler.BuildInfoEvent, sagePrefix="House", logger=logger)
            catalog = SageCatalog(logger, server.make_url("/").authority, buildInfo)
            try:
                # Home Assistant can give up while the first getmodels request is still running.
                firstClient = asyncio.create_task(catalog.GetInfoEvent())
                await asyncio.wait_for(requestStarted.wait(), timeout=2)
                firstClient.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await firstClient

                # The next two clients should get the same info event from that original request.
                sendResponse.set()
                cachedInfo, otherClientInfo = await asyncio.gather(catalog.GetInfoEvent(), catalog.GetInfoEvent())
                assert cachedInfo is not None
                self.assertIs(cachedInfo, otherClientInfo)
                self.assertEqual(cachedInfo.data["tts"][0]["name"], "House - First")
                self.assertEqual(requestCount, 1)

                # The refresh is due, but the service is slow and will return a 503. Describe
                # should return the cached list for both clients while that request is still open.
                catalog.NextRefreshTimeSec = 0.0
                sendResponse.clear()
                requestStarted.clear()
                responseStatus = 503
                self.assertIs(cachedInfo, await asyncio.wait_for(catalog.GetInfoEvent(), timeout=1))
                await asyncio.wait_for(requestStarted.wait(), timeout=2)
                self.assertIs(cachedInfo, await catalog.GetInfoEvent())
                refreshTask = catalog.RefreshTask
                assert refreshTask is not None
                with patch.object(logger, "warning") as warning:
                    sendResponse.set()
                    await refreshTask
                warning.assert_called()
                self.assertIs(cachedInfo, await catalog.GetInfoEvent())
                self.assertIsNone(catalog.RefreshTask)
                self.assertGreater(catalog.NextRefreshTimeSec, asyncio.get_running_loop().time())
                self.assertEqual(requestCount, 2)

                # Let the next retry succeed. The client that starts it still gets the old list.
                catalog.NextRefreshTimeSec = 0.0
                responseStatus = 200
                programName = "Updated"
                self.assertIs(cachedInfo, await catalog.GetInfoEvent())
                refreshTask = catalog.RefreshTask
                assert refreshTask is not None
                await refreshTask
                updatedInfo = await catalog.GetInfoEvent()
                assert updatedInfo is not None
                self.assertEqual(updatedInfo.data["tts"][0]["name"], "House - Updated")
                self.assertEqual(requestCount, 3)

                # Stop the server with a refresh in progress. It should close the pending request.
                catalog.NextRefreshTimeSec = 0.0
                sendResponse.clear()
                requestStarted.clear()
                self.assertIs(updatedInfo, await catalog.GetInfoEvent())
                await asyncio.wait_for(requestStarted.wait(), timeout=2)
                await catalog.Close()
                self.assertIsNone(catalog.RefreshTask)
            finally:
                sendResponse.set()
                await catalog.Close()
