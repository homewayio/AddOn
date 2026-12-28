import time
import asyncio
import errno
import hashlib
import logging
import socket
import threading
from functools import partial
from typing import Optional

from wyoming.server import AsyncServer
from zeroconf import NonUniqueNameException
from zeroconf.asyncio import AsyncServiceInfo, AsyncZeroconf

from homeway.sentry import Sentry
from homeway.interfaces import IHomeAssistantWebSocket
from ..ha.homecontext import HomeContext

from .fabric import Fabric
from .sagecatalog import SageCatalog
from .sagehandler import SageHandler
from .sagehistory import SageHistory
from .fibermanager import FiberManager
from .sagelanguage import SageLanguage

# The main root host for Sage
class SageHost:

    # HA remembers this port, so never silently move a listener after a conflict.
    c_ServerPort = 11027

    def __init__(self, logger:logging.Logger, addonVersion:str, homeContext:HomeContext, haWebsocket:IHomeAssistantWebSocket,
                 sagePrefix:Optional[str], devLocalHomewayServerAddress:Optional[str], serverPort:int=c_ServerPort):
        self.Logger = logger
        self.AddonVersion = addonVersion
        self.HomeContext = homeContext
        self.HaWebsocket = haWebsocket
        self.SagePrefix = sagePrefix
        self.ServerPort = serverPort
        self.DevLocalHomewayServerAddress = devLocalHomewayServerAddress
        self.PluginId:Optional[str] = None
        self.ApiKey:Optional[str] = None
        self.Fabric:Optional[Fabric] = None
        self.FiberManager:Optional[FiberManager] = None
        self.SageHistory:SageHistory = SageHistory(logger)
        self.SageLanguage:SageLanguage = SageLanguage(logger, self.HaWebsocket, sagePrefix)


    # Once the api key is known, we can start.
    # Note this is called every time the main WS connection to Homeway is reset, which happens about every day.
    def StartOrRefresh(self, pluginId:str, apiKey:str) -> None:

        # Set or update these values.
        self.PluginId = pluginId
        self.ApiKey = apiKey

        # After the first run, we just do a restart to refresh.
        if self.Fabric is not None:
            # Set the new key into the fabric and refresh the fabric if needed.
            self.Fabric.UpdateApiKeyAndRefreshIfNeeded(self.ApiKey)
            return

        self.Logger.info("Starting Sage Fabric connection.")

        # This is the first run, get things going.
        self.FiberManager = FiberManager(self.Logger)
        self.Fabric = Fabric(self.Logger, self.FiberManager, self.PluginId, self.ApiKey, self.AddonVersion, self.DevLocalHomewayServerAddress)
        self.FiberManager.SetFabric(self.Fabric)
        self.Fabric.Start()

        # Start an independent thread to run asyncio.
        threading.Thread(target=self._run).start()


    def _run(self):
        # A main protector for the asyncio loop.
        while True:
            try:
                asyncio.run(self._ServerThread())
            except Exception as e:
                Sentry.OnException("SageHost Asyncio Error", e)
            self.Logger.error("Sage exited the asyncio loop. Restarting in 30 seconds.")
            time.sleep(30)


    # The main asyncio loop for the server.
    async def _ServerThread(self):

        if self.Fabric is None or self.FiberManager is None or self.HomeContext is None or self.SageHistory is None:
            self.Logger.error("SageHost is not properly initialized, cannot start wyoming server.")
            return

        # Home Assistant opens a new connection each time it asks for our voices.
        buildInfo = partial(SageHandler.BuildInfoEvent, sagePrefix=self.SagePrefix, logger=self.Logger)
        catalog = SageCatalog(self.Logger, self.DevLocalHomewayServerAddress, buildInfo)
        server = AsyncServer.from_uri(f"tcp://0.0.0.0:{self.ServerPort}")
        handler = partial(SageHandler, self.Logger, self.Fabric, self.FiberManager, self.HomeContext,
                          self.SageHistory, self.SageLanguage, catalog)
        try:
            # Only advertise a port we actually own. start() keeps serving direct HA
            # connections even while the network or multicast discovery is unavailable.
            try:
                await server.start(handler)
            except OSError as e:
                if e.errno != errno.EADDRINUSE:
                    raise
                self.Logger.error(f"Sage cannot start because TCP port {self.ServerPort} is in use. "
                                  "Check for another Homeway instance or set sage_port to a free port.")
                return
            self.Logger.info(f"Sage Wyoming server listening on port {self.ServerPort}.")
            await self._AdvertiseServer()
        finally:
            await server.stop()
            await catalog.Close()


    @staticmethod
    def _DiscoveryAddress() -> bytes:
        # Choose the local interface used for Wyoming's IPv4 multicast route.
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("224.0.0.251", 1))
            return socket.inet_aton(probe.getsockname()[0])


    async def _AdvertiseServer(self) -> None:
        # Preserve the existing name across upgrades. Retry once before changing it
        # since the old announcement can linger briefly when the add-on restarts.
        name = "Homeway_Zeroconf"
        if self.SagePrefix:
            name = f"{self.SagePrefix}_{name}".replace(" ", "_")
        collisions = 0
        delay = 2
        while True:
            serverName = name
            if collisions >= 2 and self.PluginId:
                suffix = hashlib.sha256(self.PluginId.encode()).hexdigest()[:8]
                serverName = f"{name}_{suffix}"
            try:
                # Own the zeroconf context so retries and shutdown unregister the service and close sockets.
                address = self._DiscoveryAddress()
                serviceType = "_wyoming._tcp.local."
                info = AsyncServiceInfo(serviceType, f"{serverName}.{serviceType}", addresses=[address], port=self.ServerPort)
                async with AsyncZeroconf() as discovery:
                    await discovery.async_register_service(info)  # pyright: ignore[reportUnknownMemberType] - zeroconf leaves the returned awaitable untyped.
                    self.Logger.info(f"Sage discovery registered {serverName} on port {self.ServerPort}.")
                    await asyncio.Event().wait()
            except NonUniqueNameException:
                collisions += 1
                self.Logger.warning(f"Sage discovery name {serverName} is already in use. Retrying in {delay}s.")
            except Exception as e:
                self.Logger.warning(f"Sage discovery unavailable ({type(e).__name__}). Retrying in {delay}s.")
            await asyncio.sleep(delay)
            delay = min(delay * 2, 300)
