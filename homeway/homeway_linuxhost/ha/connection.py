import time
import json
import logging
import threading
from typing import Any, Callable, Dict, List, Optional

from homeway.buffer import Buffer
from homeway.sentry import Sentry
from homeway.websocketimpl import Client
from homeway.interfaces import IWebSocketClient, WebSocketOpCode, IHomeAssistantWebSocket

from .eventhandler import EventHandler
from .serverinfo import ServerInfo


# Connects to Home Assistant and manages the connection.
class Connection(IHomeAssistantWebSocket):


    # For debugging, it's too chatty to enable always.
    c_LogWsMessages = False

    # During an intentional HA restart, retry quickly so config confirmation and the other
    # local integrations are restored before remote clients complete their reconnect flow.
    c_ExpectedServerRestartReconnectDelaySec = 1.0
    c_ExpectedServerRestartReconnectMaxAttempts = 60


    def __init__(self, logger:logging.Logger, eventHandler:EventHandler) -> None:
        self.Logger = logger
        self.EventHandler = eventHandler
        self.HaVersionString:Optional[str] = None

        # The current websocket connection and Id
        self.ConId = 0
        self.BackoffCounter = 0
        self.Ws:Optional[Client] = None

        # We need to send a message id with each message.
        self.MsgIdLock = threading.Lock()
        self.MsgId = 1

        # Indicates if the connection is connection and authed.
        self.IsConnected = False

        # If set, when the websocket is connected, we should send the HA restart command.
        self.IssueRestartOnConnect = False

        # Set when HA tells us it is about to restart. This avoids applying the normal
        # connection-error backoff to an expected, short-lived disconnect.
        self.ServerRestartExpectedLock = threading.Lock()
        self.ServerRestartExpected = threading.Event()
        self.ServerRestartReconnectAttempt = 0

        # Allows for blocking message send responses.
        self.PendingContextsLock = threading.Lock()
        self.PendingContexts: Dict[int, PendingContexts] = {}
        # The same socket also carries replies to arbitrary HA WebSocket commands. Only
        # our two event subscriptions have the event-bus shape EventHandler expects.
        self.EventSubscriptions: Dict[int, str] = {}

        # Callbacks that fire whenever the WS is connected and authed.
        self.OnConnectedCallbacksLock = threading.Lock()
        self.OnConnectedCallbacks:List[Callable[[], None]] = []


    def Start(self) -> None:
        t = threading.Thread(target=self.ConnectionThread)
        t.daemon = True
        t.start()


    # Allows for any system to send and receive messages to Home Assistant,
    # since there are some APIs that can only be interacted with via the WS API.
    # Returns the response dict, or None on failure/timeout.
    def SendAndReceiveMsg(self, msg: Dict[str, Any], timeoutSec: float = 10.0) -> Optional[Dict[str, Any]]:
        # One-shot callers can only consume a result. A subscription would continue
        # sending events on this shared socket until the next reconnect.
        command = msg.get("type")
        if isinstance(command, str):
            action = command.rsplit("/", 1)[-1]
            if action == "subscribe" or action.startswith("subscribe_"):
                self.Logger.warning("Cannot start a subscription with a one-shot Home Assistant request.")
                return None
        return self.SendMsg(msg, waitForResponse=True, timeoutSec=timeoutSec)


    # Gets the Home Assistant version string, or None if not known.
    def GetHomeAssistantVersionString(self) -> Optional[str]:
        return self.HaVersionString


    # Indicates that Home Assistant is about to restart intentionally.
    def SetServerRestartExpected(self) -> None:
        with self.ServerRestartExpectedLock:
            self.ServerRestartReconnectAttempt = 0
            self.ServerRestartExpected.set()


    # Clears the intentional restart reconnect state when HA confirms no restart is coming.
    def ClearServerRestartExpected(self) -> None:
        with self.ServerRestartExpectedLock:
            self.ServerRestartReconnectAttempt = 0
            self.ServerRestartExpected.clear()


    def _ShouldUseExpectedServerRestartReconnect(self) -> bool:
        with self.ServerRestartExpectedLock:
            if self.ServerRestartExpected.is_set() is False:
                return False
            if (
                self.ServerRestartReconnectAttempt
                >= Connection.c_ExpectedServerRestartReconnectMaxAttempts
            ):
                self.ServerRestartReconnectAttempt = 0
                self.ServerRestartExpected.clear()
                return False
            self.ServerRestartReconnectAttempt += 1
            return True


    # Issues the restart command to Home Assistant.
    def RestartHa(self) -> None:
        if self.IsConnected:
            self.IssueRestartOnConnect = False
            self.Logger.error(f"{self._getLogTag()} Sending HA restart command.")
            self.SendMsg(
                {
                    "type": "call_service",
                    "domain": "homeassistant",
                    "service": "restart",
                    "service_data": {},
                }
            )
        else:
            self.Logger.error(f"{self._getLogTag()} HA restart command deferred, since we aren't connected.")
            self.IssueRestartOnConnect = True


    # Registers a callback to be fired whenever the WS is connected.
    # If the connection is already ready, invoke it immediately so callers can't miss the initial connection.
    def RegisterOnConnectedCallback(self, callback: Callable[[], None]) -> None:
        with self.OnConnectedCallbacksLock:
            self.OnConnectedCallbacks.append(callback)
            isConnected = self.IsConnected
        if isConnected:
            callback()


    # Called when the websocket is up and authed.
    def _OnConnected(self) -> None:
        self.Logger.info(f"{self._getLogTag()} Successfully authed and connected!")

        # If we need to restart HA, do it now.
        if self.IssueRestartOnConnect:
            # Since this will kill the websocket there's nothing else to do.
            self.RestartHa()
            return

        for eventType in ("state_changed", "entity_registry_updated"):
            if self.SendMsg({"type": "subscribe_events", "event_type": eventType}) is None:
                self.Logger.error(f"{self._getLogTag()} failed to subscribe to {eventType}.")

        # Notify all systems that are waiting for an authenticated connection.
        callbacks:List[Callable[[], None]]
        with self.OnConnectedCallbacksLock:
            callbacks = list(self.OnConnectedCallbacks)
        for callback in callbacks:
            try:
                callback()
            except Exception as e:
                Sentry.OnException("HA connected callback exception.", e)

        # Finally, update the x-forwarded-for header support state.
        with self.PendingContextsLock:
            if self.IsConnected:
                ServerInfo.DetectXForwardedForHeaderSupportAsync(self.Logger)


    # Runs the main connection we maintain with Home Assistant.
    def ConnectionThread(self):
        while True:
            # Reset the state vars
            with self.PendingContextsLock:
                self.IsConnected = False
                self.Ws = None
                self.EventSubscriptions.clear()
                ServerInfo.CancelXForwardedForProbe()
                pendingContexts = list(self.PendingContexts.values())
                self.PendingContexts.clear()
            for pendingContext in pendingContexts:
                pendingContext.Event.set()
            with self.MsgIdLock:
                self.MsgId = 1

            # If this isn't the first connection, sleep a bit before trying again.
            if self.ConId != 0:
                if self._ShouldUseExpectedServerRestartReconnect():
                    if self.ServerRestartReconnectAttempt == 1:
                        self.Logger.info(
                            f"{self._getLogTag()} HA restart expected; reconnecting without normal backoff."
                        )
                    else:
                        time.sleep(Connection.c_ExpectedServerRestartReconnectDelaySec)
                else:
                    self.BackoffCounter += 1
                    self.BackoffCounter = min(self.BackoffCounter, 12)
                    self.Logger.error(f"{self._getLogTag()} sleeping before trying the HA connection again.")
                    # Wake immediately if another thread learns that this disconnect is
                    # an expected server restart while normal backoff is in progress.
                    self.ServerRestartExpected.wait(5 * self.BackoffCounter)
            self.ConId += 1

            try:
                # First, we need to get the access token. If we are running in the addon, we should be able to pull it from the env var,
                # since we use the flag in our addon config.
                accessToken = ServerInfo.GetAccessToken()
                if accessToken is None or len(accessToken) == 0:
                    # We need an access token, so we can't do anything.
                    self.Logger.error(f"{self._getLogTag()} no access token, thus we can't connect.")
                    time.sleep(120)
                    continue

                # If we are here, we have an access token!
                # Setup our handlers.

                # Start the web socket connection.
                # If we got auth from the env var, we running in the add on and use this address.
                uri = f"{(ServerInfo.GetApiServerBaseUrl('ws'))}/api/websocket"
                self.Logger.info(f"{self._getLogTag()} Starting connection to [{uri}]")
                ws = Client(uri, onWsOpen=self.Opened, onWsData=self._OnData, onWsClose=self.Closed)
                with self.PendingContextsLock:
                    self.Ws = ws

                # It's important that we disable cert checks since the server might have a self signed cert or cert for a hostname that we aren't using.
                # This is safe to do, since the connection will be localhost or on the local LAN
                ws.SetDisableCertCheck(True)

                # Run until success or failure.
                ws.RunUntilClosed()

                self.Logger.info(f"{self._getLogTag()} Loop restarting.")

            except Exception as e:
                if Sentry.IsCommonConnectionException(e):
                    self.Logger.warning(f"{self._getLogTag()} ConnectionThread common exception: {e}")
                else:
                    Sentry.OnException("ConnectionThread exception.", e)


    # This is called when the socket is opened.
    def Opened(self, ws: IWebSocketClient):
        self.Logger.info(f"{self._getLogTag()} Websocket opened")


    # Called when the websocket is closed.
    def Closed(self, ws: IWebSocketClient):
        self.Logger.info(f"{self._getLogTag()} Websocket closed")
        # A restart can close the socket while a request is waiting for its result. Wake
        # those callers immediately rather than making them wait for the full timeout.
        # Detaching the map also prevents response IDs from the next websocket session
        # colliding with requests left over from this one.
        with self.PendingContextsLock:
            # Ignore a delayed callback from an older websocket. It must not tear down the
            # state or wake requests belonging to the current connection.
            if ws is not self.Ws:
                return
            self.IsConnected = False
            self.Ws = None
            self.EventSubscriptions.clear()
            ServerInfo.CancelXForwardedForProbe()
            pendingContexts = list(self.PendingContexts.values())
            self.PendingContexts.clear()
        for pendingContext in pendingContexts:
            pendingContext.Event.set()


    def _InvalidMessage(self, ws: IWebSocketClient, msgType: WebSocketOpCode, size: int, offset: Optional[int] = None) -> None:
        # Never attach a payload or a decoder exception (which retains the input) to telemetry.
        with self.PendingContextsLock:
            if ws is not self.Ws:
                return
            # A bad event is isolated by the message boundary. During auth or with a
            # request pending we cannot identify the lost reply, so reconnect and wake waiters.
            reconnect = not self.IsConnected or bool(self.PendingContexts) or msgType == WebSocketOpCode.CONT
        Sentry.LogError("Invalid Home Assistant WebSocket message.", {
            "bytes": size, "offset": offset, "opcode": msgType.value, "ha_version": self.HaVersionString,
        })
        if reconnect:
            ws.Close()


    def _OnData(self, ws: IWebSocketClient, buffer: Buffer, msgType: WebSocketOpCode) -> None:
        try:
            # Ignore messages delivered late by a websocket from an older connection loop.
            if ws is not self.Ws:
                return

            # Client delivers only complete messages. Decode after reassembly so UTF-8
            # characters can straddle frame boundaries.
            if msgType != WebSocketOpCode.TEXT:
                self._InvalidMessage(ws, msgType, len(buffer))
                return
            raw = buffer.GetBytesLike()
            try:
                jsonStr = raw.decode("utf-8")
                jsonObj: Dict[str, Any] = json.loads(jsonStr)
            except UnicodeDecodeError as e:
                self._InvalidMessage(ws, msgType, len(raw), e.start)
                return
            except json.JSONDecodeError as e:
                self._InvalidMessage(ws, msgType, len(raw), len(e.doc[:e.pos].encode("utf-8")))
                return
            if not isinstance(jsonObj, dict) or not isinstance(jsonObj.get("type"), str):
                self._InvalidMessage(ws, msgType, len(raw))
                return
            haMessageType = jsonObj["type"]
            if self.Logger.isEnabledFor(logging.DEBUG) and Connection.c_LogWsMessages:
                jsonFormatted = json.dumps(jsonObj, indent=2)
                self.Logger.debug(f"{self._getLogTag()} WS Message \r\n{jsonFormatted}\r\n")

            # Before we do anything, make sure we are authed.
            if self.IsConnected is False:
                # Check if this is the auth response.
                if haMessageType == "auth_ok":
                    # Auth success!
                    with self.PendingContextsLock:
                        if ws is not self.Ws:
                            return
                        self.IsConnected = True
                    self.BackoffCounter = 0
                    self._OnConnected()
                    return
                # Check for an auth failed response.
                if haMessageType == "auth_invalid":
                    msg = "unknown"
                    if "message" in jsonObj:
                        msg = jsonObj["message"]
                    self.Logger.error(f"{self._getLogTag()} Auth failed! Message: {msg}")
                    # Home assistant will close the ws, but we will do it as well.
                    ws.Close()
                    return

                # Otherwise, this should be very first message, which is the auth require message.
                if haMessageType != "auth_required":
                    self._InvalidMessage(ws, msgType, len(raw))
                    return
                # The version should be in the auth_required message, if so, print it.
                if isinstance(jsonObj.get("ha_version"), str):
                    self.HaVersionString = jsonObj["ha_version"]
                    self.Logger.info(f"{self._getLogTag()} HA version {(self.HaVersionString)}")
                # Return the auth message
                # https://developers.home-assistant.io/docs/api/websocket/
                self.SendMsg(
                    {"type": "auth", "access_token": ServerInfo.GetAccessToken()},
                    ignoreConnectionState=True,
                )
                return

            # For now, if there are any errors, we always log them.
            if "success" in jsonObj and jsonObj["success"] is not True:
                self.Logger.error(f"{self._getLogTag()} HA returned an error. {jsonStr}")

            if haMessageType == "result":
                # Check if there's a pending context for this message ID.
                msgId = jsonObj.get("id", None)
                if not isinstance(msgId, int) or isinstance(msgId, bool):
                    self._InvalidMessage(ws, msgType, len(raw))
                else:
                    # Check if there's a pending context for this message.
                    # It's ok if there's no pending context, since we might have sent a message that we don't care about the response.
                    with self.PendingContextsLock:
                        if ws is not self.Ws:
                            return
                        if jsonObj.get("success") is not True:
                            self.EventSubscriptions.pop(msgId, None)
                        if msgId in self.PendingContexts:
                            # If we find a mach, set the response and signal the event.
                            pendingContext = self.PendingContexts[msgId]
                            pendingContext.Response = jsonObj
                            pendingContext.Event.set()
                            # Return since this message is being handled by the pending context.
                            return

            # Finally, if the message is a event, invoke the handler.
            elif haMessageType == "event":
                msgId = jsonObj.get("id")
                if not isinstance(msgId, int) or isinstance(msgId, bool):
                    return
                with self.PendingContextsLock:
                    if ws is not self.Ws:
                        return
                    eventType = self.EventSubscriptions.get(msgId)
                event: Optional[Dict[str, Any]] = jsonObj.get("event")
                if eventType is None or not isinstance(event, dict) or event.get("event_type") != eventType:
                    return
                try:
                    self.EventHandler.OnEvent(event, self.HaVersionString)
                except Exception as e:
                    Sentry.OnException("HA Event Handler threw an exception.", e)

        except Exception as e:
            Sentry.OnException("ConnectionThread exception.", e)
            ws.Close()


    # Sends a message to Home Assistant.
    # If waitForResponse is True, either the response dict will be returned or None if the message failed or timeout.
    # If waitForResponse is False, an empty dict will be returned on success, or None if it failed.
    def SendMsg(
        self,
        msg: Dict[str, Any],
        waitForResponse: bool = False,
        ignoreConnectionState: bool = False,
        timeoutSec: float = 10.0,
    ) -> Optional[Dict[str, Any]]:
        msgId = 0
        pendingContext: Optional[PendingContexts] = None
        ws: Optional[Client] = None
        try:
            # HA rejects IDs that arrive out of order. Serialize assignment through
            # enqueue, then release the lock before waiting for a reply.
            with self.MsgIdLock:
                # Check the connection, capture its websocket, and register the pending
                # context under the same lock Closed() uses to tear them down. Otherwise a
                # close between the state check and registration can strand this call until
                # its full timeout and let its message ID leak into the next websocket.
                with self.PendingContextsLock:
                    if ignoreConnectionState is False and self.IsConnected is False:
                        self.Logger.error(f"{self._getLogTag()} message tried to be sent while we weren't authed.")
                        return None
                    ws = self.Ws
                    if ws is None:
                        self.Logger.error(f"{self._getLogTag()} message tried to be sent while we weren't connected.")
                        return None

                    # Add the id field to all messages that are post auth.
                    if self.IsConnected:
                        msgId = self.MsgId
                        msg["id"] = msgId
                        self.MsgId += 1
                        # A fast HA reply can arrive before Send returns.
                        if msg.get("type") == "subscribe_events" and not waitForResponse:
                            self.EventSubscriptions[msgId] = msg["event_type"]

                    # Create a pending context.
                    if waitForResponse:
                        pendingContext = PendingContexts()
                        self.PendingContexts[msgId] = pendingContext

                # Keep the reply and close handlers free while the send queue drains.
                jsonStr = json.dumps(msg)
                if self.Logger.isEnabledFor(logging.DEBUG) and Connection.c_LogWsMessages:
                    self.Logger.debug(f"{self._getLogTag()} Sending Ws Message {jsonStr}")
                ws.Send(Buffer(jsonStr.encode()), isData=False)

            # If we aren't waiting for a response, we are done.
            if pendingContext is None:
                # Send an empty dict to indicate success.
                return {}

            # Wait for the response.
            if pendingContext.Event.wait(timeoutSec) is False:
                # Timeout, return false.
                return None

            # We got the response, return it.
            return pendingContext.Response

        except Exception as e:
            with self.PendingContextsLock:
                if ws is self.Ws:
                    self.EventSubscriptions.pop(msgId, None)
            Sentry.OnException("SendMsg exception.", e)
        finally:
            # If we have a pending context, make sure to remove it.
            if pendingContext is not None:
                with self.PendingContextsLock:
                    # Closed() can already have removed this context. Only remove the
                    # current object so a reused message ID can never delete a newer call.
                    if self.PendingContexts.get(msgId) is pendingContext:
                        del self.PendingContexts[msgId]
        return None


    # Closes the connection if it's open.
    def Close(self) -> None:
        ws = self.Ws
        if ws is not None:
            ws.Close()


    def _getLogTag(self) -> str:
        return f"HaCon [{self.ConId}]"


# Holds a pending context for an outstanding sent message.
class PendingContexts:

    def __init__(self):
        self.Event = threading.Event()
        self.Response:Optional[Dict[str, Any]] = None
