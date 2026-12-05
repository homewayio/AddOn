import time
import asyncio
import logging
import threading
from functools import partial
from typing import Optional

from wyoming.server import AsyncServer
from wyoming.zeroconf import HomeAssistantZeroconf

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

    # This is the server port we will use to run the wyoming server.
    # Maybe this should be dynamic to support multiple instances, but it can't change after it's been discovered.
    c_ServerPort = 11027

    def __init__(self, logger:logging.Logger, addonVersion:str, homeContext:HomeContext, haWebsocket:IHomeAssistantWebSocket, sagePrefix:Optional[str], devLocalHomewayServerAddress:Optional[str]):
        self.Logger = logger
        self.AddonVersion = addonVersion
        self.HomeContext = homeContext
        self.HaWebsocket = haWebsocket
        self.SagePrefix = sagePrefix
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

        # Setup the server
        self.Logger.info(f"Starting wyoming server on port {SageHost.c_ServerPort}")
        server = AsyncServer.from_uri(f"tcp://0.0.0.0:{SageHost.c_ServerPort}")
        zeroConfigServer:Optional[HomeAssistantZeroconf] = None

        # Setup zeroconf for Home Assistant discovery.
        try:
            # The name seems to be anything with no spaces, usually using _
            # The port is the port the server is running on.
            # We don't set the host, which makes the function get the system's IP.
            serverName = "Homeway_Zeroconf"
            if self.SagePrefix is not None:
                serverName = f"{self.SagePrefix}_Homeway_Zeroconf"
                serverName = serverName.replace(" ", "_")
            zeroConfigServer = HomeAssistantZeroconf(port=SageHost.c_ServerPort, name=serverName)
            await zeroConfigServer.register_server()
            self.Logger.info(f"Zeroconf registration complete. Name: {serverName}, Port: {SageHost.c_ServerPort}")
        except Exception as e:
            Sentry.OnException("Zeroconf failed to setup.", e)

        if self.Fabric is None or self.FiberManager is None or self.HomeContext is None or self.SageHistory is None:
            self.Logger.error("SageHost is not properly initialized, cannot start wyoming server.")
            return

        # Home Assistant opens a new connection each time it asks for our voices. Give all of
        # the handlers the same catalog so they can reuse the info event and any pending refresh.
        buildInfo = partial(SageHandler.BuildInfoEvent, sagePrefix=self.SagePrefix, logger=self.Logger)
        catalog = SageCatalog(self.Logger, self.DevLocalHomewayServerAddress, buildInfo)
        try:
            # Run!
            await server.run(
                partial(
                    SageHandler,
                    self.Logger,
                    self.Fabric,
                    self.FiberManager,
                    self.HomeContext,
                    self.SageHistory,
                    self.SageLanguage,
                    catalog
                )
            )
        finally:
            await catalog.Close()
