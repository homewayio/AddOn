import logging
import threading
from typing import Dict, List, Optional

from homeway.interfaces import IHomeAssistantWebSocket
from homeway.sentry import Sentry


# A class that helps with language related operations for Sage.
class SageLanguage:

    def __init__(self, logger:logging.Logger, haWebsocket:IHomeAssistantWebSocket, sagePrefix:Optional[str]) -> None:
        self.Logger = logger
        self.HaWebsocket = haWebsocket
        self.SagePrefix = sagePrefix

        # These are the languages we fall back to if HA didn't send one with the request.
        # Chat and TTS can have their own settings even when they're part of the same Assist pipeline.
        self.ConversationLanguage:Optional[str] = None
        self.TtsLanguage:Optional[str] = None
        # HA often sends us the voice name without a language. If the user picked a different Sage
        # voice for each pipeline, we can use that name to find the language they picked for it.
        self.TtsLanguagesByVoice:Dict[str, str] = {}

        self.RefreshLock = threading.Lock()
        self.RefreshEvent = threading.Event()
        self.RefreshWaitEvent = threading.Event()
        self.RefreshThread = threading.Thread(target=self._WorkerThread, name="SageLanguageWorker")
        self.RefreshThread.start()


    # Refresh the language information.
    # This is used to ideally prevent the TTS language from blocking.
    def Refresh(self) -> None:
        # Signal the worker thread to refresh.
        self.RefreshEvent.set()


    # If possible, this returns the user's selected chat language from Home Assistant.
    # Note this is blocking for the text to speech operation, so it should be quick.
    def GetConversationLanguage(self) -> Optional[str]:
        # If we have a recent value, return it.
        with self.RefreshLock:
            # If we have anything return it. The speech to text action will kick off a refresh, so this should always be fresh.
            if self.ConversationLanguage is not None:
                # Always kick off a refresh to keep it updated.
                # Chat doesn't happen often, so it's fine to kick it off each time.
                self.RefreshEvent.set()
                return self.ConversationLanguage

        # This shouldn't happen, so note it.
        # Ideally we would have the value from the first connect or a recent refresh.
        self.Logger.info("Conversation language not yet available, forcing refresh.")

        # Otherwise, signal a refresh and return the last known value.
        self.RefreshEvent.set()

        # Dont wait long since this is blocking.
        self.RefreshWaitEvent.wait(0.2)

        # Return whatever we have.
        with self.RefreshLock:
            return self.ConversationLanguage


    # If possible, this returns the user's selected TTS language from Home Assistant.
    # If we don't know the voice, we use the default Sage TTS language we found in the pipeline list.
    def GetTtsLanguage(self, voiceName:Optional[str]=None) -> Optional[str]:
        # If we have a recent value, return it.
        with self.RefreshLock:
            # If we have anything return it. The speech to text action will kick off a refresh, so this should always be fresh.
            if self.TtsLanguage is not None:
                # Always kick off a refresh to keep it updated.
                # TTS doesn't happen often, so it's fine to kick it off each time.
                self.RefreshEvent.set()
                return self.TtsLanguagesByVoice.get(voiceName or "", self.TtsLanguage)

        # This shouldn't happen, so note it.
        # Ideally we would have the value from the first connect or a recent refresh.
        self.Logger.info("TTS language not yet available, forcing refresh.")

        # Otherwise, signal a refresh and return the last known value.
        self.RefreshEvent.set()

        # Dont wait long since this is blocking.
        self.RefreshWaitEvent.wait(0.2)

        # Return whatever we have.
        with self.RefreshLock:
            return self.TtsLanguagesByVoice.get(voiceName or "", self.TtsLanguage)


    # Starts the worker thread.
    def _WorkerThread(self) -> None:
        firstRun = True
        failedUpdateCount = 0
        while True:
            try:
                # If we have never updated, do it immediately.
                if not firstRun:
                    # If we failed the last update, use a timeout to retry.
                    # Otherwise, wait indefinitely until we are told to refresh.
                    waitTime = None
                    if failedUpdateCount > 0:
                        waitTime = 5.0 * min(failedUpdateCount, 6)
                    self.RefreshEvent.wait(waitTime)
                firstRun = False

                # Clear the event.
                with self.RefreshLock:
                    self.RefreshEvent.clear()
                    self.RefreshWaitEvent.clear()

                # Perform the refresh.
                failedUpdateCount += 1
                if self._RefreshPipelineInfo():
                    failedUpdateCount = 0
            except Exception as ex:
                Sentry.OnException("SageLanguage Worker Thread Error", ex)
            finally:
                # Notify any waiters that we are done.
                self.RefreshWaitEvent.set()


    def _RefreshPipelineInfo(self) -> bool:
        # Get the TTS language from Home Assistant via the websocket.
        if self.HaWebsocket is None:
            self.Logger.error("Home Assistant WebSocket is not available to get TTS language.")
            return False

        try:
            response = self.HaWebsocket.SendAndReceiveMsg({"type":"assist_pipeline/pipeline/list"})
            if response is None:
                # This will happen if the socket isn't connected.
                self.Logger.debug("No response received from Home Assistant for TTS language request.")
                return False

            # An empty list is valid if the user removed their pipelines. A missing list means we
            # didn't get a usable response, so keep the values from the last successful refresh.
            result = response.get("result", {})
            pipelines:Optional[List[Dict[str, str]]] = result.get("pipelines")
            if pipelines is None:
                return False

            # Check HA's preferred pipeline first. Two pipelines can use the same Sage voice with
            # different languages, and in that case the voice name alone can't tell us which one HA used.
            # Keep the others in the order HA sent them so we always pick the same fallback.
            preferredPipelineId = result.get("preferred_pipeline", None)
            orderedPipelines = sorted(pipelines, key=lambda pipeline: pipeline.get("id") != preferredPipelineId)
            ttsLanguage:Optional[str] = None
            conversationLanguage:Optional[str] = None
            languagesByVoice:Dict[str, str] = {}
            for pipeline in orderedPipelines:
                # A user can use Sage for chat and Piper for speech in the same pipeline. Check each
                # engine separately so we only save a language for the part Sage is actually handling.
                if conversationLanguage is None and self._IsSageEngine(pipeline.get("conversation_engine")):
                    conversationLanguage = pipeline.get("conversation_language") or pipeline.get("language")
                if self._IsSageEngine(pipeline.get("tts_engine")) is False:
                    continue

                language = pipeline.get("tts_language") or pipeline.get("language")
                if not language:
                    continue

                # Save the first matching language as our default. Also remember the first language
                # we find for each voice, so a later pipeline can't overwrite the preferred one.
                if ttsLanguage is None:
                    ttsLanguage = language
                voiceName = pipeline.get("tts_voice", None)
                if voiceName and voiceName not in languagesByVoice:
                    languagesByVoice[voiceName] = language

            # Update all the values together. If a Sage pipeline was removed, this also clears
            # its old language so we don't keep using it for future requests.
            with self.RefreshLock:
                self.ConversationLanguage = conversationLanguage
                self.TtsLanguage = ttsLanguage
                self.TtsLanguagesByVoice = languagesByVoice
            return True
        except Exception as e:
            self.Logger.error(f"Error retrieving TTS language from Home Assistant: {e}")
        return False


    # Checks if this pipeline is using our Sage engine. HA uses underscores in the entity ID,
    # so a prefix like "West Wing" will show up as "west_wing" in the engine name.
    def _IsSageEngine(self, engine:Optional[str]) -> bool:
        if not engine:
            return False
        engineLower = engine.lower()
        if "homeway" not in engineLower:
            return False
        if self.SagePrefix is None:
            return True
        prefix = self.SagePrefix.lower().replace(" ", "_").replace("-", "_")
        return prefix in engineLower
