import os
import logging
import threading
from typing import Any, Optional, Dict

import requests

from homeway.compat import Compat
from homeway.sentry import Sentry
from homeway.interfaces import IServerInfoHandler
from homeway.Proto.HaApiTarget import HaApiTarget

# Since ServerInfo is a static class, we need to create a handler for it for the compat class.
class ServerInfoHandler(IServerInfoHandler):

    #
    # Interface Function!!
    # This must remain the same since it's called by the compat class.
    #
    # Returns the access token, either from the environment or passed from the config.
    def GetAccessToken(self) -> Optional[str]:
        return ServerInfo.GetAccessToken()

    #
    # Interface Function!!
    # This must remain the same since it's called by the compat class.
    #
    # Returns the full <protocol>://<host or ip>:<port> depending on how the access token is setup, either in the docker container or running independently.
    # Takes a string that must be "http" or "ws" depending on the desired protocol. This can't be an enum since it's used over the compat handler API.
    # The protocol will automatically be converted to https or wss from the insecure mode as needed, determined by the server config.
    def GetApiServerBaseUrl(self, protocol: str, apiTarget:Optional[int]=None) -> str:
        return ServerInfo.GetApiServerBaseUrl(protocol, apiTarget)


    # Returns if this HA server is setup to allow X-Forwarded-For headers.
    # Ideally we want to set them, but if the server doesn't support them, HA will reject requests with a 400.
    def AllowXForwardedForHeader(self) -> bool:
        return ServerInfo.AllowXForwardedForHeader


    # Returns if this plugin has access to the supervisor API, which is determined by if it's running in the addon container with the right permissions.
    def HasSupervisorAccess(self) -> bool:
        return ServerInfo.GetAddonDockerSupervisorAccessToken() is not None


# A common class for storing the Home Assistant server information
class ServerInfo:

    ServerIpOrHostname: str = ""
    ServerPort: int = 0
    ServerUseHttps: bool = False
    UserConfigAccessToken: Optional[str] = None
    AllowXForwardedForHeader: bool = False
    _ProbeLock = threading.Lock()
    _ProbeCancelled = threading.Event()
    _ProbeFailureReported = False
    c_ProbeDelaysSec = (0, 2, 5)


    @staticmethod
    def SetServerInfo(serverIpOrHostname: str, serverPort: int, useHttps: bool, accessToken: Optional[str]):
        ServerInfo.CancelXForwardedForProbe()
        ServerInfo.ServerIpOrHostname = serverIpOrHostname
        ServerInfo.ServerPort = serverPort
        ServerInfo.ServerUseHttps = useHttps
        ServerInfo.UserConfigAccessToken = accessToken
        # Also make sure we set the compat class with the server info handler.
        Compat.SetServerInfoHandler(ServerInfoHandler())


    # Returns the full <protocol>://<host or ip>:<port> depending on the access token is setup, either in the docker container or running independently.
    # Takes a string that must be "http" or "ws" depending on the desired protocol. This can't be an enum since it's used over the compat handler API.
    # The protocol will automatically be converted to https or wss from the insecure mode as needed, determined by the server config.
    @staticmethod
    def GetApiServerBaseUrl(p: str, apiTarget:Optional[int]=None) -> str:
        # If we got an access token from the env, we are running in an addon,
        # so we will use the docker core path. If we are using the docker hostname,
        # We never want to use https, so force it to false.
        localUseHttps = ServerInfo.ServerUseHttps
        specialAddonSupervisorAccessToken = ServerInfo.GetAddonDockerSupervisorAccessToken()
        if specialAddonSupervisorAccessToken is not None:
            localUseHttps = False

        # Figure out the protocol and apply https if needed.
        protocol = None
        if p == "http":
            protocol = "https" if localUseHttps is True else "http"
        elif p == "ws":
            protocol = "wss" if localUseHttps is True else "ws"
        else:
            raise Exception(
                "Unknown protocol passed to GetApiServerBaseUrl: "+str(p))

        # If we are running in an addon, return the docker hostname core path.
        # No https or port is needed, as it's a local docker hostname.
        if specialAddonSupervisorAccessToken is not None:
            if apiTarget is not None and apiTarget == HaApiTarget.Supervisor:
                # Supervisor API calls have a different path.
                return f"{protocol}://supervisor"
            return f"{protocol}://supervisor/core"

        # If we don't have a specialAddonSupervisorAccessToken and we are targeting the supervisor API, we will fail since it's not possible to access it.
        if apiTarget is not None and apiTarget == HaApiTarget.Supervisor:
            raise Exception("We are trying to access the supervisor API, but we have no supervisor access token, which means we are not running in a Home Assistant addon with the right permissions. Supervisor API calls are only possible from within a Home Assistant addon with the right permissions.")

        # Otherwise, we are running in a plugin, so return the server ip and port
        return f"{protocol}://{ServerInfo.ServerIpOrHostname}:{ServerInfo.ServerPort}"


    # Returns the access token, either from the environment or passed from the config.
    @staticmethod
    def GetAccessToken() -> Optional[str]:
        # Always check for the special addon supervisor token first.
        # And always use it if it's there.
        envSupervisorAccessToken = ServerInfo.GetAddonDockerSupervisorAccessToken()
        if envSupervisorAccessToken is not None and len(envSupervisorAccessToken) > 0:
            return envSupervisorAccessToken
        # Otherwise, return the user config token, which could be None
        return ServerInfo.UserConfigAccessToken


    # If this addon is running in a Home Assistant addon docker container, get the supervisor token from the environment.
    # If this returns a token, it indicates the special state that we are running in an addon in the Home Assistant environment, and we have access to special APIs.
    # We have direct docker hostname bindings to http://supervisor/core for API calls and http://homeasssistant:8123 for http frontend calls.
    # If there is no token, this returns None
    @staticmethod
    def GetAddonDockerSupervisorAccessToken() -> Optional[str]:
        # Ensure that if we get a token, it's not an empty string.
        token = os.environ.get('SUPERVISOR_TOKEN', None)
        if token is not None and len(token) > 0:
            return token
        return None


    # Tries to call the /api/config api on Home Assistant.
    # Returns a json dict of the result, see: https://developers.home-assistant.io/docs/api/rest/
    # If it fails, it returns None.
    @staticmethod
    def GetConfigApi(logger: logging.Logger, timeoutSec: float = 1.0) -> Optional[Dict[str, Any]]:
        try:
            # Ensure we have an API key.
            accessToken = ServerInfo.GetAccessToken()
            if accessToken is None:
                logger.warning(
                    "GetConfigApi failed because we have no HA API token.")
                return None

            # Make the request.
            headers = {}
            headers["Authorization"] = "Bearer "+accessToken
            uri = f"{(ServerInfo.GetApiServerBaseUrl('http'))}/api/config"
            # It's important to set verify (verify SSL certs) to false, because if the connection is using https, we aren't using a hostname, so the connection will fail otherwise.
            # This is safe to do, because the connection is either going be over localhost or on the local LAN
            result = requests.get(uri, headers=headers,
                                  timeout=timeoutSec, verify=False)

            # Check the response.
            if result.status_code != 200:
                logger.warning(f"Get config API {result.status_code}")
                return None

            # Return the json
            return result.json()
        except Exception as e:
            logger.warning(f"GetConfigApi failed: {e}")
        return None


    # A probe belongs to one authenticated HA connection. A late HTTP reply from a
    # previous connection must not enable forwarding after HA changes its proxy settings.
    @staticmethod
    def CancelXForwardedForProbe() -> None:
        with ServerInfo._ProbeLock:
            ServerInfo._ProbeCancelled.set()
            ServerInfo.AllowXForwardedForHeader = False


    @staticmethod
    def DetectXForwardedForHeaderSupportAsync(logger:logging.Logger) -> None:
        with ServerInfo._ProbeLock:
            ServerInfo._ProbeCancelled.set()
            ServerInfo.AllowXForwardedForHeader = False
            cancelled = threading.Event()
            ServerInfo._ProbeCancelled = cancelled

        def threadFunc() -> None:
            try:
                ServerInfo._DetectXForwardedForHeaderSupport(logger, cancelled)
            except Exception as e:
                Sentry.OnException("_DetectXForwardedForHeaderSupport exception", e)
        threading.Thread(target=threadFunc, daemon=True).start()


    @staticmethod
    def _DetectXForwardedForHeaderSupport(logger:logging.Logger, cancelled:threading.Event) -> None:
        apiUrl = f"{ServerInfo.GetApiServerBaseUrl('http')}/api/"
        protocol = "https" if ServerInfo.ServerUseHttps else "http"
        frontendUrl = f"{protocol}://{ServerInfo.ServerIpOrHostname}:{ServerInfo.ServerPort}/"
        apiHeaders = {"X-Forwarded-For": "8.8.8.8", "Authorization": f"Bearer {ServerInfo.GetAccessToken()}"}
        # Only the API needs a token. A redirect cannot prove the original endpoint accepts the header.
        probes = (("API", apiUrl, apiHeaders), ("frontend", frontendUrl, {"X-Forwarded-For": "8.8.8.8"}))
        failures = 0
        for target, url, headers in probes:
            reason = ""
            for delay in ServerInfo.c_ProbeDelaysSec:
                if cancelled.wait(delay):
                    return
                try:
                    response = requests.get(url, headers=headers, timeout=2, verify=False, allow_redirects=False)
                    if response.status_code == 200:
                        break
                    if response.status_code == 400:
                        # This is a definitive answer, not a startup race.
                        with ServerInfo._ProbeLock:
                            if cancelled.is_set():
                                return
                            ServerInfo._ProbeFailureReported = False
                        logger.info(f"Home Assistant {target} rejected X-Forwarded-For. Check trusted proxies at https://homeway.io/s/http-config-guide")
                        return
                    reason = f"HTTP {response.status_code}"
                except requests.exceptions.RequestException as e:
                    reason = ServerInfo._ProbeFailureReason(e)

                failures += 1
                logger.debug(f"X-Forwarded-For {target} check failed ({failures}): {reason}")
            else:
                # Report only the first exhausted retry budget until we get a definitive answer.
                with ServerInfo._ProbeLock:
                    if cancelled.is_set():
                        return
                    report = not ServerInfo._ProbeFailureReported
                    ServerInfo._ProbeFailureReported = True
                logger.warning(f"X-Forwarded-For disabled after {failures} failed checks. Home Assistant {target} at {url}: {reason}")
                if report:
                    Sentry.LogError("Home Assistant X-Forwarded-For checks failed repeatedly.", {"target": target, "reason": reason})
                return

        with ServerInfo._ProbeLock:
            if cancelled.is_set():
                return
            ServerInfo.AllowXForwardedForHeader = True
            ServerInfo._ProbeFailureReported = False
        logger.info(f"X-Forwarded-For enabled after both Home Assistant checks passed ({failures} transient failures).")


    @staticmethod
    def _ProbeFailureReason(error:requests.exceptions.RequestException) -> str:
        # Requests wraps the underlying DNS/socket error. Keep addresses and credentials
        # out of telemetry by returning a fixed diagnostic instead of the exception text.
        if isinstance(error, requests.exceptions.SSLError):
            return "TLS failed. Check the configured HTTP or HTTPS scheme."
        if isinstance(error, requests.exceptions.Timeout):
            return "Timed out waiting for Home Assistant."
        message = str(error).lower()
        if "resolve" in message or "name resolution" in message or "getaddrinfo" in message:
            return "DNS lookup failed. Check the hostname from the add-on."
        if "refused" in message:
            return "Connection refused. Check the configured port and Home Assistant listener."
        return type(error).__name__
