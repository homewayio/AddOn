import time
import json
import logging
from typing import Optional, Any, Dict

from wyoming.asr import Transcript, Transcribe
from wyoming.tts import Synthesize, SynthesizeStart, SynthesizeChunk, SynthesizeStop, SynthesizeStopped
from wyoming.error import Error
from wyoming.event import Event
from wyoming.handle import Handled
from wyoming.server import AsyncEventHandler
from wyoming.audio import AudioChunk, AudioStart, AudioStop
from wyoming.info import Describe, AsrModel, AsrProgram, Attribution, Info, TtsProgram, TtsVoice, IntentProgram, IntentModel

from ..util import Util
from ..ha.homecontext import HomeContext

from .fabric import Fabric
from .sagecatalog import SageCatalog
from .sagehistory import SageHistory
from .sagelanguage import SageLanguage
from .fibermanager import FiberManager, SageServiceError, SpeakDataResponse
from .sagetranscribehandler import SageTranscribeHandler
from .interfaces import ISageHandler


class SageHandler(AsyncEventHandler, ISageHandler):

    # These need to stay in sync with Chat.MaxChatTextLength and Core.MaxSpeakCharCount on the service.
    # We can speak a longer answer than we can send back to chat on the next request.
    c_MaxChatMessageLength = 2000
    c_MaxSpeakTextLength = 4000
    # HA normally sends a short ID. If we get something unexpected, we can still handle the message without it.
    c_MaxConversationIdLength = 128


    # Note this handler is created for each new request flow, like for a full Listen session.
    def __init__(self, logger:logging.Logger, fabric:Fabric, fiberManger:FiberManager, homeContext:HomeContext,
                   sageHistory:SageHistory, sageLanguage:SageLanguage, catalog:SageCatalog,
                   *args:Any, **kwargs:Any) -> None:
        super().__init__(*args, **kwargs)
        self.Logger = logger
        self.Fabric = fabric
        self.FiberManager = fiberManger
        self.HomeContext = homeContext
        self.SageHistory = sageHistory
        self.SageLanguage = sageLanguage
        self.Catalog = catalog

        # This is created when the first audio stream starts and is reset when the stream ends.
        # It handles holding the context of the incoming audio stream for transcribing.
        self.SageTranscribeHandler:Optional[SageTranscribeHandler] = None

        # Holds the language we were told from transcribe.
        # This can be None if no language is sent.
        self.TranscribeLanguage:Optional[str] = None

        # HA sends the voice once at the start of a streamed TTS request. Keep it until we get
        # the stop event, even if we've already received the full text and sent the audio.
        self.SynthesizeVoice:Optional[Dict[str, Any]] = None
        self.SynthesizeText:Optional[str] = None


    # Logs and error and writes an error message back to the client.
    async def WriteError(self, text:str, code:Optional[str]=None) -> None:
        self.Logger.error(f"Homeway Sage Error: {text}")
        await self.write_event(Error(text, code).event())
        # Calling stop actually makes HA realize the error happened. Otherwise it will keep spinning,
        # even if we return False from handle_event which should disconnect, but it doesn't.
        await self.stop()


    # HA can close the connection while it's still sending audio. Give the listen handler a chance
    # to clean up its stream, since in that case we won't get an AudioStop event.
    async def disconnect(self) -> None:
        if self.SageTranscribeHandler is not None:
            self.SageTranscribeHandler.Abort()


    # The main event handler for all wyoming events.
    # Returning False will disconnect the client.
    async def handle_event(self, event:Event) -> bool:

        # Fired when the server is first connected to and the client wants to know what models are available.
        if Describe.is_type(event.type):
            return await self._HandleDescribe()

        # This is sent before the audio stream, the only thing we need from it is the language.
        if Transcribe.is_type(event.type):
            transcribe = Transcribe.from_event(event)
            # An empty language is valid. In that case we want the service to auto-detect it for this recording.
            self.TranscribeLanguage = transcribe.language
            # Kick the language refresh so it's ready for chat and TTS.
            self.SageLanguage.Refresh()
            return True

        # All speech to text audio is handled by this function.
        if AudioChunk.is_type(event.type) or AudioStart.is_type(event.type) or AudioStop.is_type(event.type):
            # On start, we always re-create the transcribe handler.
            if AudioStart.is_type(event.type):
                self.SageTranscribeHandler = SageTranscribeHandler(self.Logger, self, self.FiberManager, self.TranscribeLanguage, event)
                return True

            # We should always have a handler now.
            if self.SageTranscribeHandler is None:
                await self.WriteError("Homeway Sage received an audio chunk or stop before the audio start event.")
                return False

            # Let the handler handle the event.
            return await self.SageTranscribeHandler.HandleStreamingAudio(event)

        # Fired when there's a input phrase from the user that the client wants to run the model on.
        if Transcript.is_type(event.type):
            transcript = Transcript.from_event(event)

            # Make sure the user's message will fit when we send the history to the service.
            newMsg = self._EnforceMaxStringLength(transcript.text, SageHandler.c_MaxChatMessageLength)
            self.Logger.debug(f"Sage - Transcript Start - {newMsg}")

            # Ensure the message exists and isn't just white space.
            if Util.IsStrNullOrWhitespace(newMsg):
                self.Logger.info("Sage - Transcript Start - Empty message, ignoring.")
                await self.write_event(Handled("").event())
                return True

            # If the user starts talking in the kitchen and then walks to another room, we still want Sage
            # to remember what they just asked. Keep one history and tag both messages with HA's ID if we have it.
            context = transcript.context
            if not isinstance(context, dict):
                context = {}
            conversationId = context.get("conversation_id", None)
            if not isinstance(conversationId, str) or len(conversationId) > SageHandler.c_MaxConversationIdLength or Util.IsStrNullOrWhitespace(conversationId):
                conversationId = None
            self.SageHistory.AddUserText(newMsg, conversationId)

            # Build the request.
            request:Dict[str, Any] = {
                "Messages" : self.SageHistory.GetHistoryMessagesJsonObj(),
            }
            supportsContinueConversation = self._SupportsContinueConversation()
            if supportsContinueConversation:
                request["SupportsContinueConversation"] = True
            requestJsonStr = json.dumps(request)

            # Get the home context, which is all of the entities and their relationships.
            homeContext = self.HomeContext.GetSageHomeContext()

            # Get the current states and the room the request came from. Older HA clients don't send
            # these IDs, so HomeContext will look for an active satellite in the states for those clients.
            satelliteId = context.get("satellite_id", None)
            deviceId = context.get("device_id", None)
            states, liveContext = self.HomeContext.GetStatesAndLiveContext(satelliteId, deviceId)

            # Use the language for this request if HA sent it. This matters if the user has two
            # assistants set up with different languages, since the cached pipeline language can be for either one.
            languageCode = transcript.language
            if not isinstance(languageCode, str) or Util.IsStrNullOrWhitespace(languageCode):
                languageCode = self.SageLanguage.GetConversationLanguage()

            # Make the request.
            start = time.time()
            try:
                reply = await self.FiberManager.Chat(requestJsonStr, homeContext, states, liveContext, languageCode)
            except SageServiceError as e:
                await self.WriteError(str(e))
                return False

            # Check the result
            if reply is None:
                await self.WriteError("Homeway Sage failed to answer the request.")
                return False

            # Keep as much of the answer as HA can speak. Only the copy that goes into the next chat
            # request needs to fit the smaller history limit.
            responseText, continueConversation = reply
            responseText = self._EnforceMaxStringLength(responseText, SageHandler.c_MaxSpeakTextLength)
            self.Logger.debug(f"Sage - Transcript End - Time: {time.time() - start} - {newMsg} -> {responseText} -")
            historyText = self._EnforceMaxStringLength(responseText, SageHandler.c_MaxChatMessageLength)
            self.SageHistory.AddAssistantText(historyText, conversationId)

            handled = Handled(responseText).event()
            if supportsContinueConversation and continueConversation:
                # Set the wire field directly so older Python installs using Wyoming 1.8 can send it too.
                handled.data["continue_conversation"] = True
            await self.write_event(handled)
            return True

        if SynthesizeStart.is_type(event.type):
            self.SynthesizeVoice = event.data.get("voice") or {}
            self.SynthesizeText = ""
            return True

        if SynthesizeChunk.is_type(event.type):
            if self.SynthesizeText is not None:
                # The service takes the whole reply in one Speak request. Only keep as much text
                # as we can send, even if HA keeps sending us chunks for a long announcement.
                chunk = SynthesizeChunk.from_event(event).text
                if not self.SynthesizeText:
                    chunk = chunk.lstrip()
                remaining = SageHandler.c_MaxSpeakTextLength - len(self.SynthesizeText)
                self.SynthesizeText += chunk[:remaining]
            return True

        if Synthesize.is_type(event.type):
            # HA sends the full text after the chunks for backwards compatibility. We can start
            # speaking it right now. Clear the saved text so the stop event won't speak it again.
            text = event.data["text"]
            voiceData = event.data.get("voice") or {}
            if self.SynthesizeVoice is not None:
                if self.SynthesizeText is None:
                    return True
                self.SynthesizeText = None
                return await self._Speak(text, self.SynthesizeVoice or voiceData)

            # Older clients send just this one event for the whole request.
            if not await self._Speak(text, voiceData):
                return False
            await self.write_event(SynthesizeStopped().event())
            return True

        if SynthesizeStop.is_type(event.type):
            if self.SynthesizeVoice is None:
                return True
            voiceData = self.SynthesizeVoice
            self.SynthesizeVoice = None

            # If the client only sent chunks, we have the full text now.
            if self.SynthesizeText is not None:
                text = self.SynthesizeText
                self.SynthesizeText = None
                if not await self._Speak(text, voiceData):
                    return False
            await self.write_event(SynthesizeStopped().event())
            return True

        # For all other events, return True.
        # Returning False will disconnect the client.
        return True


    # HA 2026.12 added support for re-opening the microphone after a Wyoming reply.
    # Only let Sage ask for a follow-up when we know HA will listen for the answer.
    def _SupportsContinueConversation(self) -> bool:
        version = self.HomeContext.HaConnection.GetHomeAssistantVersionString()
        if not version:
            return False
        try:
            parts = version.split(".")
            return (int(parts[0]), int(parts[1])) >= (2026, 12)
        except (IndexError, ValueError):
            return False


    # Makes one service request for the reply and sends the audio to HA as it comes back.
    async def _Speak(self, text:str, voiceData:Dict[str, Any]) -> bool:
        # Wyoming 1.8 drops the language when it parses a voice with a name. Use the original
        # voice data so we can honor both on older Python installs as well.
        voiceName = voiceData.get("name")
        languageCode = voiceData.get("language")
        if not isinstance(languageCode, str) or Util.IsStrNullOrWhitespace(languageCode):
            # HA usually gives us just the voice name, so look up the language from its pipeline.
            languageCode = self.SageLanguage.GetTtsLanguage(voiceName)

        # Ensure all of the text is joined on one line.
        text = " ".join(text.strip().splitlines())
        text = self._EnforceMaxStringLength(text, SageHandler.c_MaxSpeakTextLength)

        class SynthContext:
            ChunkCount:int = 0
            TotalBytes:int = 0
        synthContext = SynthContext()
        async def streamingDataReceivedCallback(response:SpeakDataResponse) -> bool:
            # The last message from the service can have audio in it or it can just be the close.
            if len(response.Bytes) == 0:
                if response.IsFinalDataChunk is False:
                    self.Logger.warning("Sage - Synthesize - Got empty buffer but not final chunk.")
                return True

            # HA uses the first AudioStart to build the WAV header, then passes each AudioChunk
            # straight through to the player. We only need one header for the whole reply.
            if synthContext.ChunkCount == 0:
                await self.write_event(AudioStart(rate=response.SampleRate, width=response.BytesPerSample, channels=response.Channels).event())
            await self.write_event(AudioChunk(audio=response.Bytes.ForceAsBytes(), rate=response.SampleRate, width=response.BytesPerSample, channels=response.Channels).event())
            synthContext.ChunkCount += 1
            synthContext.TotalBytes += len(response.Bytes)
            return True

        self.Logger.debug(f"Sage - Synthesize Start - {text}")
        start = time.time()
        try:
            result = await self.FiberManager.Speak(text, voiceName, languageCode, streamingDataReceivedCallback)
        except SageServiceError as e:
            await self.WriteError(str(e))
            return False
        self.Logger.debug(f"Sage Synthesize End - {text} - voice: {voiceName} - time: {time.time() - start} - chunks: {synthContext.ChunkCount} - bytes: {synthContext.TotalBytes}")

        # If the service failed after sending some audio, HA needs the error before either stop
        # event or it can treat that partial reply as complete.
        if not result or synthContext.ChunkCount == 0:
            await self.WriteError("Homeway Sage failed to synthesize the text.")
            return False
        await self.write_event(AudioStop().event())
        return True


    # The service checks the length of a C# string in UTF-16 code units. Most characters count as
    # one, but things like emoji count as two. Use the same limit here so the service gets the text we expect.
    def _EnforceMaxStringLength(self, text:str, maxLength:int) -> str:
        # Most voice commands are short enough that we can skip encoding them entirely.
        if len(text) <= maxLength // 2:
            return text

        # For a long announcement we only need to encode the part we might actually send.
        maxByteLength = maxLength * 2
        textBytes = text[:maxLength].encode("utf-16-le", errors="surrogatepass")
        if len(text) <= maxLength and len(textBytes) <= maxByteLength:
            return text

        # If the limit falls in the middle of an emoji, drop that last partial character.
        self.Logger.warning(f"Sage - Truncating text to {maxLength} UTF-16 code units.")
        return textBytes[:maxByteLength].decode("utf-16-le", errors="ignore")


    # HA sends Describe to find out which models and voices we have. The catalog is shared across
    # connections, so if we already have a good response we can send it while the catalog refreshes.
    async def _HandleDescribe(self) -> bool:
        event = await self.Catalog.GetInfoEvent()
        if event is None:
            await self.WriteError("Homeway Sage failed to get the models info from the service.")
            return False
        await self.write_event(event)
        return True


    # Builds the Wyoming Info object from the model list we got from the Homeway service.
    @staticmethod
    def BuildInfoEvent(response:Dict[str, Any], sagePrefix:Optional[str], logger:logging.Logger) -> Info:
        # Older services left Languages out of discovery. Keep their original list as a fallback.
        # An empty list from the service is intentional, since HA treats it as unrestricted for chat.
        sageLanguages = ["af-ZA", "am-ET", "ar-AE","ar-BH","ar-DZ","ar-EG","ar-IL","ar-IQ","ar-JO","ar-KW","ar-LB","ar-MA","ar-MR","ar-OM","ar-PS","ar-QA","ar-SA","ar-SY","ar-TN","ar-YE","az-AZ","bg-BG","bn-BD","bn-IN","bs-BA","ca-ES","cmn-Hans-CN","cmn-Hans-HK","cmn-Hant-TW","cs-CZ","da-DK","de-AT","de-CH","de-DE","el-GR","en-AU","en-CA","en-GB","en-GH","en-HK","en-IE","en-IN","en-KE","en-NG","en-NZ","en-PH","en-PK","en-SG","en-TZ","en-US","en-ZA","es-AR","es-BO","es-CL","es-CO","es-CR","es-DO","es-EC","es-ES","es-GT","es-HN","es-MX","es-NI","es-PA","es-PE","es-PR","es-PY","es-SV","es-US","es-UY","es-VE","et-EE","eu-ES","fa-IR","fi-FI","fil-PH","fr-BE","fr-CA","fr-CH","fr-FR","gl-ES","gu-IN","hi-IN","hr-HR","hu-HU","hy-AM","id-ID","is-IS","it-CH","it-IT","iw-IL","ja-JP","jv-ID","ka-GE","kk-KZ","km-KH","kn-IN","ko-KR","lo-LA","lt-LT","lv-LV","mk-MK","ml-IN","mn-MN","mr-IN","ms-MY","my-MM","ne-NP","nl-BE","nl-NL","no-NO","pa-Guru-IN","pl-PL","pt-BR","pt-PT","ro-RO","ru-RU","si-LK","sk-SK","sl-SI","sq-AL","sr-RS","su-ID","sv-SE","sw-KE","sw-TZ","ta-IN","ta-LK","ta-MY","ta-SG","te-IN","th-TH","tr-TR","uk-UA","ur-IN","ur-PK","uz-UZ","vi-VN","yue-Hant-HK","zu-ZA",]

        def getOrThrow(d:Dict[str, Any], key:str, expectedType:type, defaultValue:Optional[Any]=None) -> Any:
            value = d.get(key, None)
            if value is None:
                if defaultValue is not None:
                    return defaultValue
                raise Exception(f"Failed to get models from service, no {key}.")
            if isinstance(value, expectedType) is False:
                raise Exception(f"Failed to get models from service, {key} is not the expected type.")
            return value

        def getAttribution(d:Dict[str, Any]) -> Attribution:
            a = getOrThrow(d, "Attribution", dict)
            return Attribution(getOrThrow(a, "Name", str), getOrThrow(a, "Url", str))

        def addSagePrefixIfNeeded(s:str) -> str:
            if sagePrefix is None:
                return s
            return f"{sagePrefix} - {s}"

        # Parse the response.
        result = getOrThrow(response, "Result", dict)

        # Build the info object from the response.
        info = Info()

        # Get the AsrPrograms - Speech to Text
        info.asr = []
        for p in getOrThrow(result, "SpeechToText", list):
            program = AsrProgram(
                name=addSagePrefixIfNeeded(getOrThrow(p, "Name", str)),
                description=getOrThrow(p, "Description", str),
                version=getOrThrow(p, "Version", str),
                attribution=getAttribution(p),
                installed=True,
                models=[],
            )
            info.asr.append(program)
            for m in getOrThrow(p, "Options", list):
                model = AsrModel(
                    name=addSagePrefixIfNeeded(getOrThrow(m, "Name", str)),
                    description=getOrThrow(m, "Description", str),
                    version=getOrThrow(m, "Version", str),
                    languages=getOrThrow(m, "Languages", list, sageLanguages),
                    attribution=getAttribution(m),
                    installed=True
                )
                program.models.append(model)

        # Get the IntentProgram - ChatGPT
        info.intent = []
        for p in getOrThrow(result, "LlmChat", list):
            program = IntentProgram(
                name=addSagePrefixIfNeeded(getOrThrow(p, "Name", str)),
                description=getOrThrow(p, "Description", str),
                version=getOrThrow(p, "Version", str),
                attribution=getAttribution(p),
                installed=True,
                models=[]
            )
            info.intent.append(program)
            for m in getOrThrow(p, "Options", list):
                model = IntentModel(
                    name=addSagePrefixIfNeeded(getOrThrow(m, "Name", str)),
                    description=getOrThrow(m, "Description", str),
                    version=getOrThrow(m, "Version", str),
                    languages=getOrThrow(m, "Languages", list, sageLanguages),
                    attribution=getAttribution(m),
                    installed=True
                )
                program.models.append(model)

        # Get the TtsProgram - Text to Speech
        info.tts = []
        voiceCount = 0
        for p in getOrThrow(result, "TextToSpeech", list):
            program = TtsProgram(
                name=addSagePrefixIfNeeded(getOrThrow(p, "Name", str)),
                description=getOrThrow(p, "Description", str),
                version=getOrThrow(p, "Version", str),
                attribution=getAttribution(p),
                installed=True,
                # This tells HA to read audio as we send it. Without it HA buffers the whole WAV.
                supports_synthesize_streaming=True,
                voices=[],
            )
            info.tts.append(program)
            for m in getOrThrow(p, "Options", list):
                voice = TtsVoice(
                    name=getOrThrow(m, "Name", str),
                    description=getOrThrow(m, "Description", str),
                    version=getOrThrow(m, "Version", str),
                    languages=getOrThrow(m, "Languages", list, sageLanguages),
                    attribution=getAttribution(m),
                    installed=True
                )
                voiceCount += 1
                program.voices.append(voice)

        logger.info("Sage Info built. Voices: " + str(voiceCount))
        return info
