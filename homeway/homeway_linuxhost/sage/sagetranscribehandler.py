import time
import logging
from typing import Optional

from wyoming.event import Event
from wyoming.asr import Transcript
from wyoming.audio import AudioChunk, AudioStart, AudioStop
from wyoming.error import Error

from homeway.Proto.SageDataTypesFormats import SageDataTypesFormats
from homeway.buffer import Buffer

from .fibermanager import FiberManager
from .interfaces import ISageHandler


# Handles the incoming audio stream for speech-to-text.
# Home Assistant sends us an audio-start, audio chunks, and then an audio-stop for each recording.
class SageTranscribeHandler:

    # After the first chunk, buffer up to 200ms of audio so we don't send a message to the server
    # for every small chunk we get from Home Assistant.
    c_MinChunkTimeSec = 0.200

    # The max amount of time we will stream audio to the server. Keep this in sync with Core.MaxListenTime.
    c_MaxStreamTimeSec = 30.0


    def __init__(self, logger:logging.Logger, sageHandler:ISageHandler, fiberManager:FiberManager, transcribeLanguage:Optional[str], startAudioEvent:Event):
        if AudioStart.is_type(startAudioEvent.type) is False:
            raise ValueError("SageTranscribeHandler requires an audio-start event.")

        self.Logger = logger
        self.SageHandler = sageHandler
        self.FiberManager = fiberManager
        self.TranscribeLanguage = transcribeLanguage
        # All chunks in this stream use the audio format from the start event.
        self.IncomingAudioStartEvent:AudioStart = AudioStart.from_event(startAudioEvent)
        self.DataBuffer = bytearray()

        # This stays None if Home Assistant stops the recording before it sends us any audio.
        self.AudioStreamStartTimeSec:Optional[float] = None
        self.LastSentTimeSec = 0.0
        self.IsFinished = False

        # Starting a new recording takes over the one Listen stream we have to the server.
        # The previous handler might still have events to process, so give this recording its own token.
        self.ListenOwner = object()
        self.FiberManager.ResetListen()
        self.FiberManager.ListenOwner = self.ListenOwner
        self.Logger.debug(f"Sage - Listen Start - {self.TranscribeLanguage}")


    # Called on a disconnect or error. Only reset the stream if this handler still owns it.
    def Abort(self) -> None:
        self.IsFinished = True
        self.DataBuffer.clear()
        if self.FiberManager.ListenOwner is self.ListenOwner:
            self.FiberManager.ListenOwner = None
            self.FiberManager.ResetListen()


    # An error ends this request. Home Assistant treats any text sent in a transcript as something the user said.
    async def _WriteError(self, text:str) -> None:
        if self.IsFinished:
            return
        self.Abort()
        self.Logger.warning(f"Sage Listen Failed - {text}")
        await self.SageHandler.write_event(Error(text=text).event())


    # Handles audio chunks and the final audio-stop event for this recording.
    async def HandleStreamingAudio(self, event:Event) -> bool:
        # Home Assistant may have already sent more audio or a stop by the time it reads our error.
        if self.IsFinished:
            return True
        if self.FiberManager.ListenOwner is not self.ListenOwner:
            await self._WriteError("Another Sage recording started before this one finished.")
            return True

        isFinal = AudioStop.is_type(event.type)
        nowSec = time.monotonic()
        if AudioChunk.is_type(event.type):
            audio = AudioChunk.from_event(event).audio
            if not audio:
                return True
            self.DataBuffer.extend(audio)

            # Send the first audio right away so the service can connect to the speech provider
            # while the user is still speaking. After that, send the audio in batches.
            if self.AudioStreamStartTimeSec is None:
                self.AudioStreamStartTimeSec = nowSec
            elif nowSec - self.AudioStreamStartTimeSec > self.c_MaxStreamTimeSec:
                await self._WriteError(f"You hit the max speech-to-text time limit of {int(self.c_MaxStreamTimeSec)} seconds.")
                return True
            elif nowSec - self.LastSentTimeSec < self.c_MinChunkTimeSec:
                return True
        elif isFinal:
            # Sometimes we get a start and stop with no audio in between. An empty transcript is a valid result.
            if self.AudioStreamStartTimeSec is None:
                self.IsFinished = True
                self.FiberManager.ListenOwner = None
                await self.SageHandler.write_event(Transcript(text="").event())
                return True
        else:
            self.Logger.warning(f"SageTranscribeHandler received an unexpected event: {event.type}")
            return True

        # On audio-stop we still need to tell the service we're done, even if the last chunk emptied the buffer.
        # Listen returns immediately for an upload. On the final call it waits for the transcript.
        audioFormat = self.IncomingAudioStartEvent
        data = Buffer(self.DataBuffer)
        self.DataBuffer = bytearray()
        try:
            result = await self.FiberManager.Listen(isFinal, data, SageDataTypesFormats.AudioPCM,
                                                    audioFormat.rate, audioFormat.channels, audioFormat.width, self.TranscribeLanguage)
        except Exception:
            self.Logger.exception("Sage Listen failed while sending audio to the service.")
            await self._WriteError("Homeway Sage could not transcribe the audio.")
            return True

        # Check again after the wait. We may have disconnected or another recording may have started.
        if self.IsFinished:
            return True
        if self.FiberManager.ListenOwner is not self.ListenOwner:
            await self._WriteError("Another Sage recording started before this one finished.")
        elif result is None:
            await self._WriteError("Homeway Sage returned no speech-to-text result.")
        elif result.Error is not None:
            await self._WriteError(result.Error)
        elif isFinal:
            if result.Result is None:
                await self._WriteError("Homeway Sage returned no speech-to-text result.")
                return True
            self.IsFinished = True
            self.FiberManager.ListenOwner = None
            self.Logger.debug(f"Sage Listen End - `{result.Result}` - latency: {time.monotonic() - nowSec}s")
            await self.SageHandler.write_event(Transcript(text=result.Result).event())
        else:
            self.LastSentTimeSec = time.monotonic()
            deltaSec = self.LastSentTimeSec - nowSec
            if deltaSec > 0.020:
                self.Logger.warning(f"Sage Listen upload chunk stream took more than 20ms. Time: {deltaSec}s")
        return True
