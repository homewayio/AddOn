from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable, Dict, Optional

import aiohttp
from wyoming.event import Event
from wyoming.info import Info


# Keeps the Wyoming info event for this Sage host. Each new connection gets its own handler,
# but all of them need the same list of models and voices from the service.
class SageCatalog:

    # Home Assistant asks for the list every 30 seconds. It rarely changes, so we only
    # need to check with the service once an hour while Home Assistant is using Sage.
    c_RefreshIntervalSec = 60 * 60

    # If we can't reach the service, let the next request try again after a short delay.
    c_FirstRetrySec = 5
    c_MaxRetrySec = 5 * 60

    def __init__(self, logger:logging.Logger, devLocalHomewayServerAddress:Optional[str],
                 buildInfo:Callable[[Dict[str, Any]], Info]) -> None:
        self.Logger = logger
        self.BuildInfo = buildInfo

        self.Url = "https://homeway.io/api/sage/getmodels"
        if devLocalHomewayServerAddress is not None:
            self.Url = f"http://{devLocalHomewayServerAddress}/api/sage/getmodels"

        self.CachedInfoEvent:Optional[Event] = None
        self.RefreshTask:Optional[asyncio.Task[None]] = None
        self.NextRefreshTimeSec = 0.0
        self.RetryDelaySec = self.c_FirstRetrySec


    # Called when Home Assistant sends Describe. Once we have an info event, we can send it
    # back right away even if we're in the middle of getting the latest voices.
    async def GetInfoEvent(self) -> Optional[Event]:
        if self.RefreshTask is None and asyncio.get_running_loop().time() >= self.NextRefreshTimeSec:
            self.RefreshTask = asyncio.create_task(self._Refresh())

        if self.CachedInfoEvent is None and self.RefreshTask is not None:
            # Home Assistant gives us five seconds to respond. Leave a second to send the reply.
            # If this client times out or disconnects, keep the request going for the next client.
            try:
                await asyncio.wait_for(asyncio.shield(self.RefreshTask), timeout=4)
            except asyncio.TimeoutError:
                pass

        return self.CachedInfoEvent


    async def _Refresh(self) -> None:
        try:
            # aiohttp can advertise zstd, but it isn't available on all of the ARM devices we support.
            async with aiohttp.ClientSession(headers={"Accept-Encoding": "gzip, deflate"}) as session:
                async with session.get(self.Url, timeout=aiohttp.ClientTimeout(total=10)) as response:
                    response.raise_for_status()
                    data = await response.json()
                    infoEvent = self.BuildInfo(data).event()

            # We have a complete list, so it's safe to replace the one we're sending to Home Assistant.
            self.CachedInfoEvent = infoEvent
            self.RetryDelaySec = self.c_FirstRetrySec
            self.NextRefreshTimeSec = asyncio.get_running_loop().time() + self.c_RefreshIntervalSec
        except Exception as e:
            # Keep the last list we got. Home Assistant can still use it while the service is down.
            self.Logger.warning(f"Sage catalog refresh failed, will retry in {self.RetryDelaySec}s: {e}")
            self.NextRefreshTimeSec = asyncio.get_running_loop().time() + self.RetryDelaySec
            self.RetryDelaySec = min(self.RetryDelaySec * 2, self.c_MaxRetrySec)
        finally:
            self.RefreshTask = None


    # The Wyoming server is stopping. Wait for any open HTTP request to close before its event loop exits.
    async def Close(self) -> None:
        refreshTask = self.RefreshTask
        if refreshTask is not None:
            refreshTask.cancel()
            await asyncio.gather(refreshTask, return_exceptions=True)
            self.RefreshTask = None
