import os
import sys
import json
import time
from typing import Any, List, Optional

import zlib
import logging
import threading
import subprocess
import multiprocessing

from .sentry import Sentry
from .memorymanager import MemoryManager
from .buffer import Buffer, BufferOrNone, ByteLikeOrMemoryView
from .zstandarddictionary import ZStandardDictionary

from .Proto.DataCompression import DataCompression


# A return type for the compression operation.
class CompressionResult:
    def __init__(self, b:Buffer, duration:float, compressionType:int, uncompressedSize:int) -> None:
        self.Bytes = b
        self.CompressionType = compressionType
        self.CompressionTimeSec = duration
        self.UncompressedSize = uncompressedSize


class CompressionError(Exception):
    """A single relay stream can no longer encode or decode its payload."""


# A WebSocket owns one independent stream per direction. Native zstd operations can
# release the GIL, so close must wait for both operations, including their callbacks.
class CompressionContext:

    # This is the default value used by the zstandard to indicate the full size of the data is unknown.
    TOTAL_SIZE_UNKNOWN = -1


    def __init__(self, logger:logging.Logger) -> None:
        self.Logger = logger
        self.CompressionLock = threading.Lock()
        self.DecompressionLock = threading.Lock()
        self.IsClosed = False

        # Compression - can't be shared to be thread safe
        self.Compressor = None
        self.StreamWriter = None
        self.CompressionByteBuffer:Optional[bytes] = None
        self.CompressionInputBytes = 0
        self.CompressionTotalSizeOfDataBytes:int = CompressionContext.TOTAL_SIZE_UNKNOWN

        # Decompression - can't be shared to be thread safe
        self.Decompressor = None
        self.StreamReader = None
        self.DecompressionByteBuffer:BufferOrNone = None
        self.DecompressionByteBufferReadPosition = 0



    def __del__(self):
        # Ensure exit was called before the object is destroyed.
        # This ensures we always return the compression contexts
        try:
            self.__exit__(None, None, None)
        except Exception as e:
            Sentry.OnException("CompressionContext had an exception on object delete", e)


    def __enter__(self):
        return self


    def __exit__(self, exc_type:Any, exc_value:Any, traceback:Any):
        # Reject new work immediately. WebSocket teardown already runs on a background
        # worker, so waiting here never blocks the session's receive thread.
        self.IsClosed = True
        with self.CompressionLock, self.DecompressionLock:
            if self.StreamWriter is not None:
                # A cancelled request or a switch to uncompressed chunks can leave a
                # partial frame. Finalizing it would violate zstd's size pledge, so only
                # drop its writer. The compressor didn't fail and can still be pooled,
                # since zstd resets its session when the next frame starts.
                if self.CompressionTotalSizeOfDataBytes in (self.TOTAL_SIZE_UNKNOWN, self.CompressionInputBytes):
                    try:
                        self.StreamWriter.__exit__(exc_type, exc_value, traceback)
                    except Exception as e:
                        # Close only produces a frame trailer, after our final block
                        # was sent. Do not mask a request error or leak the other codec.
                        self.Compressor = None
                        self.Logger.warning("Discarding zstd writer after close failed: %s", e)
                self.StreamWriter = None
            self.CompressionByteBuffer = None
            if self.Compressor is not None:
                Compression.Get().ReturnZStandardCompressor(self.Compressor)
                self.Compressor = None

            if self.StreamReader is not None:
                try:
                    self.StreamReader.__exit__(exc_type, exc_value, traceback)
                except Exception as e:
                    self.Decompressor = None
                    self.Logger.warning("Discarding zstd reader after close failed: %s", e)
                self.StreamReader = None
            self.DecompressionByteBuffer = None
            if self.Decompressor is not None:
                Compression.Get().ReturnZStandardDecompressor(self.Decompressor)
                self.Decompressor = None


    # The HTTP handler may correct this before the first byte if it rewrites the body.
    def SetTotalCompressedSizeOfData(self, totalSizeBytes:int):
        with self.CompressionLock:
            if self.IsClosed or self.Compressor is not None:
                raise CompressionError("Cannot set the size of a closed or started compressor")
            self.CompressionTotalSizeOfDataBytes = totalSizeBytes


    # This is the callback from stream_writer that get called when it has data to write.
    def write(self, data:bytes):
        # A bytearray is a better option if we are continuously appending data, since we can allocate a bigger buffer
        # and copy into it. But 99% of the time we are only doing one compress callback at a time, in which case it's
        # better to just take the buffer given to us and use it.
        if self.CompressionByteBuffer is None:
            self.CompressionByteBuffer = data
        else:
            self.CompressionByteBuffer += data


    def Compress(self, data:Buffer) -> CompressionResult:
        with self.CompressionLock:
            if self.IsClosed:
                raise CompressionError("The compression context is closed")
            try:
                return self._Compress(data)
            except Exception as e:
                # Reusing a failed native context can corrupt an unrelated stream.
                self.IsClosed = True
                self.StreamWriter = None
                self.Compressor = None
                raise CompressionError(f"Zstd compression failed after {self.CompressionInputBytes} bytes") from e


    def _Compress(self, data:Buffer) -> CompressionResult:
        startSec = time.time()
        if self.Compressor is None:
            self.Compressor = Compression.Get().RentZStandardCompressor()
            if self.Compressor is None:
                raise CompressionError("Failed to rent a zstd compressor")

        source = data.Get()
        originalDataSize = len(source)
        total = self.CompressionTotalSizeOfDataBytes
        if total != self.TOTAL_SIZE_UNKNOWN and self.CompressionInputBytes + originalDataSize > total:
            raise CompressionError(f"Compressed input exceeds the promised {total} bytes")

        if self.StreamWriter is None and originalDataSize == total:
            # A complete frame is independent and no output has escaped. Pay for
            # one fresh compressor only on a codec failure, never during a stream.
            # pylint: disable=import-outside-toplevel
            import zstandard as zstd
            try:
                resultBuffer = self.Compressor.compress(source)
            except zstd.ZstdError as e:
                self.Logger.warning("Retrying %d bytes with a fresh zstd compressor after %s", originalDataSize, e)
                self.Compressor = Compression.Get().RentZStandardCompressor(forceNew=True)
                if self.Compressor is None:
                    raise CompressionError("Failed to create a fresh zstd compressor") from e
                resultBuffer = self.Compressor.compress(source)
        else:
            # Flush a block per message and keep the history for the next one.
            if self.StreamWriter is None:
                self.StreamWriter = self.Compressor.stream_writer(self, size=total) #pyright: ignore[reportArgumentType]
            self.StreamWriter.write(source)
            self.StreamWriter.flush()
            if self.CompressionByteBuffer is None:
                raise CompressionError("Zstd did not produce a compressed block")
            resultBuffer = self.CompressionByteBuffer
            self.CompressionByteBuffer = None

        self.CompressionInputBytes += originalDataSize
        return CompressionResult(Buffer(resultBuffer), time.time() - startSec, DataCompression.ZStandard, originalDataSize)


    # This is the callback from stream_reader that get called when it needs more data to read.
    def read(self, readSizeBytes:int) -> ByteLikeOrMemoryView:
        if self.DecompressionByteBuffer is None:
            # This is bad. If we return bytes(), which is what is normally done when the stream has ended, it will prevent
            # the stream_reader from ever reading again. In our case, we should never hit this, because we don't know how much
            # more of the stream there is to read.
            # We prevent this from happening by calling read with exactly the uncompressed size of the data. This means that the read
            # loop will consume the full buffer, but then never come back for more because it's output all it should have.
            raise Exception("CompressionContext read ran out of buffer to read so the stream will be terminated early.")
            #return bytes()

        # If this is the first call and we can consume the entire buffer at once, do it.
        if self.DecompressionByteBufferReadPosition == 0 and readSizeBytes >= len(self.DecompressionByteBuffer):
            ret = self.DecompressionByteBuffer
            self.DecompressionByteBuffer = None
            # We can return bytes like so either bytes or a bytearray is returned.
            return ret.Get()

        # Otherwise, return how much it asked for up to the limit of how much we have left.
        bufferLeft = len(self.DecompressionByteBuffer) - self.DecompressionByteBufferReadPosition
        if bufferLeft <= 0:
            raise Exception("CompressionContext read ran out of buffer to read so the stream will be terminated early.")

        # Set the read size to the max we can read.
        readSizeBytes = min(readSizeBytes, bufferLeft)

        # Ensure we have converted the buffer to a byte array.
        ba = self.DecompressionByteBuffer.ForceAsByteArray()

        # Get the slice of the data we need to return.
        s = ba[self.DecompressionByteBufferReadPosition:self.DecompressionByteBufferReadPosition + readSizeBytes]
        self.DecompressionByteBufferReadPosition += readSizeBytes
        return s


    def Decompress(self, data:Buffer, thisMsgUncompressedDataSize:int, isLastMessage:bool) -> Buffer:
        with self.DecompressionLock:
            if self.IsClosed:
                raise CompressionError("The compression context is closed")
            try:
                decoded = self._Decompress(data, thisMsgUncompressedDataSize, isLastMessage)
                if len(decoded) != thisMsgUncompressedDataSize:
                    raise CompressionError(f"Zstd output size mismatch. Expected {thisMsgUncompressedDataSize}, got {len(decoded)}")
                return Buffer(decoded)
            except Exception as e:
                # A corrupt block invalidates the shared history. Do not replay it
                # with an empty dictionary or publish a partial result.
                self.IsClosed = True
                self.StreamReader = None
                self.Decompressor = None
                raise CompressionError(f"Zstd decompression failed for {len(data)} bytes") from e
            finally:
                self.DecompressionByteBuffer = None


    def _Decompress(self, data:Buffer, expectedSize:int, isLastMessage:bool) -> bytes:
        if self.Decompressor is None:
            self.Decompressor = Compression.Get().RentZStandardDecompressor()
            if self.Decompressor is None:
                raise CompressionError("Failed to rent a zstd decompressor")
            if isLastMessage:
                return self.Decompressor.decompress(data.Get())

        if self.StreamReader is None:
            self.StreamReader = self.Decompressor.stream_reader(self) #pyright: ignore[reportArgumentType]

        # Read exactly one message. Asking for more would require the next
        # message's compressed input, which is not available yet.
        self.DecompressionByteBufferReadPosition = 0
        self.DecompressionByteBuffer = data
        return self.StreamReader.read(expectedSize)


# A helper class to handle compression for streams.
class Compression:

    # Defines the min size a buffer must be before we compress it.
    # There's some small size that's not worth the time to compress, and also compressing it usually makes it bigger.
    # That said, zstandard actually does quite well with small payloads, so we can set this quite low.
    MinSizeToCompress = 200

    # Since zstandard can't be a required dep since it will fail on some platforms, we try to install it via the runtime or
    # the linux installer if possible. This is the package version string they use to install it.
    # Keep 0.21 available for older Python; pip uses Requires-Python to select a compatible release (0.23 on PY3.8).
    # Allow 0.25 for PY3.14 (Alpine 3.24), preserving the existing zstd wire format and Homeway dictionary.
    # Raising only the maximum avoids forcing a native package rebuild on hosts with a working older version.
    # THIS MUST STAY IN SYNC WITH both Dockerfiles, .dev/setup.sh, and the GitHub actions linter file.
    ZStandardPipPackageString = "zstandard>=0.21.0,<0.26.0"
    ZStandardMinCoreCountForInstall = 3

    _Instance:"Compression" = None #pyright: ignore[reportAssignmentType]

    @staticmethod
    def Init(logger: logging.Logger, localFileStoragePath:str):
        Compression._Instance = Compression(logger, localFileStoragePath)


    @staticmethod
    def Get():
        return Compression._Instance


    def __init__(self, logger: logging.Logger, localFileStoragePath:str) -> None:
        self.Logger = logger
        self.LocalFileStoragePath = localFileStoragePath
        self.ZStandardCompressorPool:List[Any] = []
        self.ZStandardCompressorPoolLock = threading.Lock()
        self.ZStandardCompressorCreatedCount = 0

        self.ZStandardDecompressorPool:List[Any]  = []
        self.ZStandardDecompressorPoolLock = threading.Lock()
        self.ZStandardDecompressorCreatedCount = 0

        # Determine the thread count we will allow zstandard to use.
        # This can use a lot of ram and cpu, so we want to keep it low.
        # If there are 3 or less cores, we will only use one thread.
        # If there are 4 or more cores, we will use all but 2.
        self.ZStandardThreadCount = 1
        cpuCores = multiprocessing.cpu_count()
        if cpuCores <= 3:
            self.ZStandardThreadCount = 1
        else:
            self.ZStandardThreadCount = min(4, cpuCores - 2)

        # Always init the zstandard singleton, even if we aren't using zstandard.
        ZStandardDictionary.Init(logger)

        # Try to load the zstandard library, if it fails, we won't use it.
        # Some systems don't have the native lib this will try to load, so we will fall back to zlib.
        self.CanUseZStandardLib = False
        try:
            #pylint: disable=import-outside-toplevel,unused-import
            import zstandard as zstd # noqa: F401 - Disable ruff for this line.

            # Since we are using zlib, try to load the pre-trained dictionary.
            # This will throw if it fails, and we must load this dict to use zstandard, because the server expects it.
            ZStandardDictionary.Get().InitPreComputedDict()

            # Only set this flag after everything is setup and good.
            self.CanUseZStandardLib = True
            self.Logger.info(f"Compression is using zstandard with {self.ZStandardThreadCount} threads")

            # Once the state is set, make a compressor and decompressor so they are cached and ready to go.
            c = self.RentZStandardCompressor()

            self.ReturnZStandardCompressor(c)


            d = self.RentZStandardDecompressor()

            self.ReturnZStandardDecompressor(d)

        except Exception as e:
            self.Logger.info(f"Failed to load the zstandard lib, so we won't use it. Error: {e}")

        # If we can't use zstandard, we assume it's not installed since it doesn't install as a required dependency.
        # In that case, we will use this function to try to install it async, and it will be used on the next restart.
        # But, if the system has two or less cores, dont try to install, because it's probably not powerful enough to use it.
        if self.CanUseZStandardLib is False and cpuCores >= Compression.ZStandardMinCoreCountForInstall:
            self._TryInstallZStandardIfNeededAsync()


    # Given a buffer of data, compress it using the best available compression library.
    def Compress(self, compressionContext:CompressionContext, data:Buffer) -> CompressionResult:
        # If we have zstandard lib, use that, since it's better.
        if self.CanUseZStandardLib:
            # If we are training, submit the data to be sampled.
            # ZStandardDictionary.Get().SubmitData(data)
            return compressionContext.Compress(data)

        # If we can't use zStandard lib, fallback to zlib
        startSec = time.time()
        compressed = zlib.compress(data.Get(), 3)
        return CompressionResult(Buffer(compressed), time.time() - startSec, DataCompression.Zlib, len(data.Get()))


    @staticmethod
    def DecompressZlib(data:Buffer, expectedSize:int) -> Buffer:
        # Each WebSocket message or upload chunk contains exactly one complete zlib stream.
        # The extra byte detects overflow and keeps max_length nonzero for empty messages
        # (zero means unlimited to zlib). flush() only takes an initial buffer size, not a cap.
        if expectedSize < 0 or expectedSize >= sys.maxsize:
            raise CompressionError(f"Invalid zlib chunk size: {expectedSize}")
        decoder = zlib.decompressobj()
        try:
            decoded = decoder.decompress(data.Get(), expectedSize + 1)
        except zlib.error as e:
            raise CompressionError(f"Failed to decompress zlib chunk of {len(data)} bytes") from e
        if len(decoded) > expectedSize:
            raise CompressionError(f"Decompressed zlib chunk exceeded expected size of {expectedSize} bytes")
        if not decoder.eof:
            raise CompressionError("Incomplete zlib chunk")
        if decoder.unused_data:
            raise CompressionError("Trailing data after zlib chunk")
        if len(decoded) != expectedSize:
            raise CompressionError(f"Zlib output size mismatch. Expected {expectedSize}, got {len(decoded)}")
        return Buffer(decoded)


    # Given a buffer of data and the compression type, decompresses it.
    def Decompress(self, compressionContext:CompressionContext, data:Buffer, thisMsgUncompressedDataSize:int, isLastMessage:bool, compressionType:int) -> Buffer:
        # Decompress depending on what type of compression was used.
        if compressionType == DataCompression.Zlib:
            return self.DecompressZlib(data, thisMsgUncompressedDataSize)
        elif compressionType == DataCompression.ZStandard:
            if self.CanUseZStandardLib is False:
                raise Exception("We tried to decompress data using DataCompression.ZStandard, but we can't support that library on this system.")
            return compressionContext.Decompress(data, thisMsgUncompressedDataSize, isLastMessage)
            # This is logic we use if we want to train the zstandard lib.
            # data = compressionContext.Decompress(data, thisMsgUncompressedDataSize, isLastMessage)
            # ZStandardDictionary.Get().SubmitData(data)
            # return data
        else:
            raise Exception(f"Unknown compression type: {compressionType}")


    # Returns a compressor or None if it fails to load.
    # The compressor warps the zstandard lib context, they are reusable but not thread safe.
    def RentZStandardCompressor(self, forceNew:bool=False) -> Optional[Any]:
        if self.CanUseZStandardLib is False:
            return None
        try:
            with self.ZStandardCompressorPoolLock:
                if not forceNew and len(self.ZStandardCompressorPool) > 0:
                    return self.ZStandardCompressorPool.pop()

                # Report how many we have created for leak detection.
                self.ZStandardCompressorCreatedCount += 1
                if self.ZStandardCompressorCreatedCount > 40:
                    self.Logger.warning(f"Compression zstandard compressor pool has created {self.ZStandardCompressorCreatedCount} items, there might be a leak")

                #pylint: disable=import-outside-toplevel
                import zstandard as zstd
                # We must use the pre-trained dict, since the service uses it as well and it must match.
                return zstd.ZstdCompressor(threads=self.ZStandardThreadCount, dict_data=ZStandardDictionary.Get().PreTrainedDict)
        except Exception as e:
            self.Logger.error(f"Failed to rent zstandard compressor. Error: {e}")
        return None


    # Puts the compressor back into the pool
    def ReturnZStandardCompressor(self, compressor:Optional[Any]) -> None:
        if compressor is None:
            return
        with self.ZStandardCompressorPoolLock:
            if len(self.ZStandardCompressorPool) >= MemoryManager.Compression_MaxPoolSize:
                self.Logger.debug("ZStandard compressor pool is full, dropping compressor")
                return
            self.ZStandardCompressorPool.append(compressor)


    # Returns a decompressor or None if it fails to load.
    # The decompressor warps the zstandard lib context, they are reusable but not thread safe.
    def RentZStandardDecompressor(self) -> Optional[Any]:
        if self.CanUseZStandardLib is False:
            return None
        try:
            with self.ZStandardDecompressorPoolLock:
                if len(self.ZStandardDecompressorPool) > 0:
                    return self.ZStandardDecompressorPool.pop()

                # Report how many we have created for leak detection.
                self.ZStandardDecompressorCreatedCount += 1
                if self.ZStandardDecompressorCreatedCount > 40:
                    self.Logger.warning(f"Compression zstandard decompressor pool has created {self.ZStandardDecompressorCreatedCount} items, there might be a leak")

                #pylint: disable=import-outside-toplevel
                import zstandard as zstd
                # We must use the pre-trained dict, since the service uses it as well and it must match.
                return zstd.ZstdDecompressor(dict_data=ZStandardDictionary.Get().PreTrainedDict)
        except Exception as e:
            self.Logger.error(f"Failed to rent zstandard decompressor. Error: {e}")
        return None


    # Puts the decompressor back into the pool
    def ReturnZStandardDecompressor(self, decompressor:Optional[Any]) -> None:
        if decompressor is None:
            return
        with self.ZStandardDecompressorPoolLock:
            if len(self.ZStandardDecompressorPool) >= MemoryManager.Compression_MaxPoolSize:
                self.Logger.debug("ZStandard decompressor pool is full, dropping decompressor")
                return
            self.ZStandardDecompressorPool.append(decompressor)

    # If we can't use zstandard, we assume it's not installed since it doesn't install as a required dependency.
    # In that case, we will use this function to try to install it async, and it will be used on the next restart.
    def _TryInstallZStandardIfNeededAsync(self) -> None:
        threading.Thread(target=self._TryInstallZStandardIfNeeded, daemon=True).start()


    def _TryInstallZStandardIfNeeded(self) -> None:
        lastAttemptFileName = "CompressionData.json"
        try:
            # First, see if we need to try to do this again.
            filePath = os.path.join(self.LocalFileStoragePath, lastAttemptFileName)
            if os.path.exists(filePath):
                with open(filePath, encoding="utf-8") as f:
                    data = json.load(f)
                    if "LastUpdateTimeSec" in data:
                        lastUpdateTimeSec = float(data["LastUpdateTimeSec"])
                        # If the most recent attempt was less than 30 days ago, we won't try again.
                        if time.time() - lastUpdateTimeSec < 30 * 24 * 60 * 60:
                            return

            # We are going to update, write a file now with the current time.
            with open(filePath, encoding="utf-8", mode="w") as f:
                data = {
                    "LastUpdateTimeSec": time.time()
                }
                json.dump(data, f)

            # Try to do the update now.
            # Limit the install, but give it a longer timeout since it might try to compile.
            # Use `sys.executable` to make sure we get our virtual env python.
            result = subprocess.run([sys.executable, '-m', 'pip', 'install', Compression.ZStandardPipPackageString], timeout=60.0, check=False, capture_output=True)
            if result.returncode == 0:
                self.Logger.info(f"Pip install/update of {sys.executable} {Compression.ZStandardPipPackageString} successful.")
                return
            self.Logger.info(f"Compression pip install failed. {sys.executable} {Compression.ZStandardPipPackageString}. stdout:{result.stdout} - stderr:{result.stderr}")
        except Exception as e:
            self.Logger.error(f"Compression failed to pip install zstandard lib. {e}")
