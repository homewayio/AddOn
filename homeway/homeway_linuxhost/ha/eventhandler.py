import copy
import json
import math
import time
import logging
import threading
from collections import deque
from typing import Any, Callable, Deque, Dict, FrozenSet, List, Optional, Tuple

import requests

from homeway.sentry import Sentry
from homeway.httpsessions import HttpSessions
from homeway.interfaces import IHomeAssistantWebSocket, IHomeContext

from .alexasync import AlexaSync
from .serverinfo import ServerInfo


# Holds a trimmed HA state payload alongside its normalized comparison signature.
# We keep both together so we can cheaply check if anything assistant-visible actually
# changed without re-walking or mutating the raw HA event dicts.
class StateSnapshot:

    def __init__(self, wireState:Dict[str, Any], signature:Tuple[Any, ...]) -> None:
        self.WireState = wireState
        self.Signature = signature


# Tracks the latest unsent state for a single entity in the coalescing mailbox.
# While an entity is waiting to coalesce, throttled, or retrying after a network hiccup,
# new updates simply overwrite Latest in place while preserving Baseline (the last state
# the server actually knew about).
class PendingStateUpdate:

    def __init__(self, entityId:str, latest:StateSnapshot, baseline:StateSnapshot, readyAt:float) -> None:
        self.EntityId = entityId
        self.Latest = latest
        self.Baseline = baseline
        self.ReadyAt = readyAt
        self.WasThrottled = False
        self.ChargedRateLimit = False
        # Matches EventHandler.EntityGenerations[entityId] when queued so stale in-flight
        # completions can never resurrect or clobber state after removal/unexposure/re-creation.
        self.Generation = 0


# Tracks a discrete device lifecycle event (add, remove, rename, or exposure add/remove).
# These live in their own map keyed by (entityId, targetScope) so noisy state updates can
# never push them out of a bounded queue, and rapid flips for the same target collapse cleanly.
class PendingLifecycleEvent:

    def __init__(self, entityId:str, targetScope:str, targets:Optional[Tuple[bool, bool]], createdAt:float) -> None:
        self.EntityId = entityId
        self.TargetScope = targetScope
        self.Key:Tuple[str, str] = (entityId, targetScope)
        # When Targets is None, the sender resolves Alexa/Google exposure from HomeContext right before upload.
        self.Targets = targets
        self.NewWireState:Optional[Dict[str, Any]] = None
        self.OldWireState:Optional[Dict[str, Any]] = None
        self.CreatedAt = createdAt
        self.ReadyAt = createdAt
        self.Retries = 0


# Tracks a discrete occurrence event (like a doorbell ring or button press).
# Unlike ordinary state updates, each press is its own event, but old ones expire quickly
# so an internet outage doesn't cause phantom doorbell rings minutes later.
class PendingOccurrenceEvent:

    def __init__(self, entityId:str, newWireState:Dict[str, Any], oldWireState:Dict[str, Any], createdAt:float) -> None:
        self.EntityId = entityId
        self.NewWireState = newWireState
        self.OldWireState = oldWireState
        self.CreatedAt = createdAt


# A small bundle of ready work drained from the mailbox for one upload chunk.
class PendingBatch:

    def __init__(self) -> None:
        self.HasStartupSync = False
        self.LifecycleItems:List[PendingLifecycleEvent] = []
        self.OccurrenceItems:List[PendingOccurrenceEvent] = []
        self.StateItems:List[PendingStateUpdate] = []


    def IsEmpty(self) -> bool:
        return (not self.HasStartupSync
                and len(self.LifecycleItems) == 0
                and len(self.OccurrenceItems) == 0
                and len(self.StateItems) == 0)


# Pairs a serialized-ready event dict with the source item that produced it, so we know
# how to commit LastReportedStates on 2xx or re-merge cleanly on a transport error.
class PreparedEvent:

    def __init__(self, kind:str, wireEvent:Dict[str, Any], source:Any) -> None:
        self.Kind = kind
        self.WireEvent = wireEvent
        self.Source = source


# Per-entity adaptive rate limiter.
#
# This is the core of the motion-sensor vs. spammy-device tradeoff:
#   - Quiet entities (like a hallway motion sensor someone uses for an Alexa routine, or
#     normal light toggles) have full burst tokens, so updates go out right after the tiny
#     coalesce delay (~250ms).
#   - If an entity starts chattering non-stop (like a flapping office motion sensor), once
#     its burst tokens drain we switch to escalating cooldown intervals (15s -> 30s -> 60s),
#     sending only the latest coalesced state at each interval.
#   - As soon as the entity stays quiet for a minute, it resets back to instant delivery.
class EntityRateLimiter:

    def __init__(self, now:float, burstCapacity:int, tokenRefillSec:float, throttleIntervalsSec:Tuple[float, ...]) -> None:
        self.BurstCapacity = float(burstCapacity)
        self.TokenRefillSec = tokenRefillSec
        self.ThrottleIntervalsSec = throttleIntervalsSec
        self.Tokens = float(burstCapacity)
        self.LastRefillAt = now
        self.ThrottleLevel = 0
        self.NextAllowedAt = 0.0


    # Refills tokens or resets throttle state if the entity has been quiet long enough
    # after its cooldown expired.
    def _Refresh(self, now:float, quietResetSec:float) -> None:
        if self.ThrottleLevel > 0:
            if now >= (self.NextAllowedAt + quietResetSec):
                self.ThrottleLevel = 0
                self.Tokens = self.BurstCapacity
                self.NextAllowedAt = 0.0
                self.LastRefillAt = now
            return

        elapsed = now - self.LastRefillAt
        if elapsed > 0.0:
            self.Tokens = min(self.BurstCapacity, self.Tokens + (elapsed / self.TokenRefillSec))
            self.LastRefillAt = now


    # Returns (readyAt, wasThrottled) for a newly dirty state on this entity.
    def ScheduleSend(self, now:float, coalesceDelaySec:float, quietResetSec:float) -> Tuple[float, bool]:
        self._Refresh(now, quietResetSec)
        promptAt = now + coalesceDelaySec

        if self.ThrottleLevel == 0 and self.Tokens >= 1.0:
            return promptAt, False

        # If we are in throttle mode and the cooldown hasn't passed yet, hold until NextAllowedAt.
        if self.NextAllowedAt > promptAt:
            return self.NextAllowedAt, True

        # The cooldown already passed while the entity was quiet, so let this update go promptly
        # without marking it as actively held back.
        return promptAt, False


    # Records that we actually sent a state report for this entity.
    def OnSent(self, now:float, wasThrottled:bool, quietResetSec:float) -> None:
        # Only check for quiet recovery if this send wasn't actively waiting on a throttle deadline.
        if not wasThrottled:
            self._Refresh(now, quietResetSec)

        if self.ThrottleLevel == 0:
            self.Tokens = max(0.0, self.Tokens - 1.0)
            if self.Tokens < 1.0:
                # We just spent our last immediate burst token, so enter the first throttle tier.
                self.ThrottleLevel = 1
                self.NextAllowedAt = now + self.ThrottleIntervalsSec[0]
            return

        # Only escalate to a longer interval when the entity was actively hammering against
        # the current throttle window. If it waited past the cooldown on its own, keep the tier flat.
        if wasThrottled:
            self.ThrottleLevel = min(len(self.ThrottleIntervalsSec), self.ThrottleLevel + 1)
        interval = self.ThrottleIntervalsSec[self.ThrottleLevel - 1]
        self.NextAllowedAt = now + interval
        self.Tokens = 0.0
        self.LastRefillAt = now


# Lightweight token bucket just to stop a broken button or event.* integration from flooding the server.
class OccurrenceRateLimiter:

    def __init__(self, now:float, capacity:int, refillSec:float) -> None:
        self.Capacity = float(capacity)
        self.RefillSec = refillSec
        self.Tokens = float(capacity)
        self.LastRefillAt = now


    def TryConsume(self, now:float) -> bool:
        elapsed = now - self.LastRefillAt
        if elapsed > 0.0:
            self.Tokens = min(self.Capacity, self.Tokens + (elapsed / self.RefillSec))
            self.LastRefillAt = now
        if self.Tokens < 1.0:
            return False
        self.Tokens -= 1.0
        return True


# Handles any events from Home Assistant we care about and syncs assistant-relevant changes
# to the stateless Homeway service.
#
# Important design stance — this is intentionally a BEST-EFFORT system for ordinary states,
# with a bit of extra reliability for device add/remove/rename/exposure lifecycle events:
#   - Ordinary state changes & occurrences (lights, motion, volume, doorbells): best-effort!
#     This does NOT need to be a database-style transactional queue. If the service is down
#     or returns an error after a simple bounded retry, it's totally fine to drop the update
#     and move on — assistants always query live state when a user runs a command anyway.
#   - Add / remove / rename / exposure lifecycle events: these ARE important and deserve a
#     little extra care (still nothing crazy/transactional). They only fire once, and if one
#     is lost the device stays out of sync until Alexa or Google runs a periodic verification
#     sync. That's why lifecycle events get top priority, don't expire on a short timer while
#     offline, and exposure removals don't depend on HA `get_states` succeeding.
#   - Don't pile on heavy resiliency or durability machinery here — keep the pipeline simple,
#     bounded in memory/retries, responsive for normal home events, and incapable of spamming
#     the service.
#
# Architecture overview:
#   - OnEvent() runs on the HA WebSocket reader thread and MUST stay fast and non-blocking.
#   - Ordinary state changes go into a per-entity coalescing mailbox (PendingStates) instead
#     of an append-only FIFO log. That guarantees at most 1 state report per entity per upload,
#     collapses rapid slider/jitter updates, drops A -> B -> A no-ops, and prevents stale
#     event piles during outages.
#   - Lifecycle changes (add/remove/rename/exposure) and discrete occurrences (doorbells/buttons)
#     live in separate prioritized slots so noisy state changes can never evict them.
#   - InFlightStates + per-entity Generation counters fence in-flight HTTP uploads against
#     concurrent reversals, removals, unexposures, and re-creations.
#   - Assistant exposure (Alexa / Google) is resolved late on the sender thread right before
#     upload, so we never block the WS thread on registry refreshes and never have to rewrite
#     queued events when exposure changes mid-burst.
class EventHandler:

    # Useful for debugging.
    c_LogEvents = False

    # Short coalescing window for ordinary state changes.
    # 250ms feels instant for motion routines and lights, while collapsing back-to-back HA
    # attribute updates, dimmer slider ticks, and sub-250ms contact bounces into a single report.
    c_StateCoalesceDelaySec = 0.25

    # Short batching window for lifecycle events (like bulk add/remove/exposure toggles).
    c_LifecycleCoalesceDelaySec = 0.2

    # Per-entity burst budget and escalating cooldowns for sustained chatter.
    # Quiet entities send up to 4 coalesced updates immediately, refilling 1 token every 15s.
    # Continuously flapping entities escalate 15s -> 30s -> 60s and reset once quiet for 60s.
    c_StateBurstCapacity = 4
    c_StateTokenRefillSec = 15.0
    c_StateThrottleIntervalsSec:Tuple[float, ...] = (15.0, 30.0, 60.0)
    c_StateThrottleResetQuietSec = 60.0

    # Discrete occurrence domains (doorbells, buttons) bypass state coalescing, but still get
    # a generous runaway cap and a 30s freshness TTL (matching Google Home's doorbell window).
    c_OccurrenceDomains:Tuple[str, ...] = ("event.", "button.", "input_button.")
    c_OccurrenceBurstCapacity = 10
    c_OccurrenceTokenRefillSec = 2.0
    c_OccurrenceMaxAgeSec = 30.0
    c_MaxPendingOccurrences = 100

    # Registry exposure events often arrive in bulk (e.g. toggling a whole room in HA's UI),
    # so we wait briefly for the burst to settle before doing a single HomeContext refresh + get_states.
    c_RegistryCollapseDelaySec = 0.4
    c_RegistryQuietDelaySec = 0.1
    c_RegistryMaxWaitSec = 2.0
    c_RegistryGetStatesRetryDelaySec = 1.0

    # Upload batching, timeouts, and retry bounds.
    # Keeping chunks small (20 events max) keeps server processing well under the 30s HTTP timeout
    # even when Alexa's event gateway is slow.
    c_MaxBatchSize = 20
    c_UploadTimeoutSec = 30.0
    c_MaxServerErrorRetries = 5
    c_ServerErrorBackoffInitialSec = 2.0
    c_ServerErrorBackoffMaxSec = 30.0
    # A ReadTimeout means the server received our POST and might still be calling Alexa.
    # Wait longer and retry at most once so we don't amplify traffic into a retry storm.
    c_MaxReadTimeoutRetries = 1
    c_ReadTimeoutRetryDelaySec = 10.0
    # When we can't reach the server at all (offline/DNS/connect error), back off between mailbox flushes.
    c_TransportBackoffInitialSec = 2.0
    c_TransportBackoffMaxSec = 60.0

    # Sanity cap on per-entity tracking dicts so dynamically created entity IDs can't leak memory.
    c_MaxTrackedEntities = 5000

    # This is a list of domains we always ignore for ordinary state changes.
    # Most of these aren't supported by Alexa or Google Home at all; `sensor`, `number`, and
    # `image_processing` are deliberately skipped for proactive updates because they are way too
    # chatty (the assistants can still discover and query them on demand).
    # Note that add/remove/rename events still run before this check so discovery stays in sync.
    c_DomainsToIgnoreForStateChanges:Tuple[str, ...] = (
        "ai_task.", "assist_satellite.", "calendar.", "conversation.", "counter.",
        "date.", "datetime.", "device_tracker.", "geo_location.", "image.",
        "image_processing.", "input_datetime.", "input_text.", "number.",
        "persistent_notification.", "person.", "schedule.", "sensor.", "stt.",
        "tag.", "text.", "time.", "todo.", "tts.", "update.", "wake_word.",
        "weather.", "zone."
    )

    # IMPORTANT! Keep this in sync with `HaAttributes` in Homeway.Service's StateChangeEvents.cs!
    # The stateless service deserializes strictly into `HaAttributes` and ignores every other
    # attribute on the wire. Projecting to this exact allowlist on the add-on stops noisy
    # integration attributes (media_position, entity_picture, group_members, active_child,
    # last_seen, linkquality, rssi, voltage, lux, cleaning_time, etc.) from burning burst
    # tokens or generating pointless HTTPS uploads.
    c_AssistantRelevantAttributes:FrozenSet[str] = frozenset((
        # Common identity, capability, and battery metadata
        "friendly_name", "device_class", "supported_features", "assumed_state", "battery_level", "next_state",
        # Lights
        "supported_color_modes", "brightness", "color_temp", "color_temp_kelvin", "hs_color", "color_mode", "effect",
        # Climate & water heater
        "hvac_modes", "hvac_action", "preset_mode", "preset_modes", "temperature", "target_temp_low",
        "target_temp_high", "current_temperature", "current_humidity", "unit_of_measurement",
        "fan_mode", "operation_mode", "operation_list",
        # Covers & valves
        "current_position", "current_tilt_position",
        # Fans
        "percentage", "percentage_step", "oscillating", "direction",
        # Media players & remotes
        "volume_level", "is_volume_muted", "source", "source_list", "sound_mode", "sound_mode_list",
        "current_activity", "activity_list",
        # Humidifiers
        "mode", "available_modes", "humidity", "min_humidity", "max_humidity",
        # Numbers & vacuums
        "min", "max", "step", "fan_speed", "fan_speed_list",
        # Alarm control panels
        "code_arm_required", "code_format",
    ))


    def __init__(self, logger:logging.Logger, pluginId:str, devLocalHomewayServerAddress:Optional[str], storageDir:Optional[str]=None) -> None:
        self.Logger = logger
        self.PluginId = pluginId
        self.HomewayApiKey:Optional[str] = None
        self.DevLocalHomewayServerAddress:Optional[str] = devLocalHomewayServerAddress
        self.HaVersion:Optional[str] = None
        self.AlexaSync = AlexaSync(logger, storageDir, pluginId, self.c_MaxTrackedEntities)
        self.UploadFailedAt:Optional[float] = None
        self.LastSuccessfulUpload:Optional[float] = None

        # Must be C or F, default to C until the config API tells us otherwise.
        self.HaTempUnits = "C"

        # Callbacks and dependencies wired up during startup.
        self.HomeContextCallback:Optional[Callable[[], None]] = None
        self.HomeContext:Optional[IHomeContext] = None
        self.HaWebSocketCon:Optional[IHomeAssistantWebSocket] = None

        # One lock + condition guards all mailbox and rate-limiter state so there is never
        # any lock-ordering or cross-queue synchronization headache.
        self.Lock = threading.Lock()
        self.WakeCondition = threading.Condition(self.Lock)

        # Outgoing mailbox slots (all bounded by c_MaxTrackedEntities / c_MaxPendingOccurrences).
        self.PendingStartupSync = False
        self.PendingLifecycle:Dict[Tuple[str, str], PendingLifecycleEvent] = {}
        self.PendingOccurrences:Deque[PendingOccurrenceEvent] = deque()
        self.PendingStates:Dict[str, PendingStateUpdate] = {}
        # Tracks ordinary state updates currently being prepared/uploaded so a concurrent reversal
        # (e.g. off -> on in flight, then off arrives) compares against the in-flight state instead
        # of the older LastReportedStates and never drops the final state.
        self.InFlightStates:Dict[str, PendingStateUpdate] = {}

        # Per-entity state memory, generation fences, and rate limiters (bounded by c_MaxTrackedEntities).
        self.LastReportedStates:Dict[str, StateSnapshot] = {}
        self.EntityGenerationCounter = 0
        self.LifecycleVersion = 0
        self.LifecycleVersions:Dict[str, int] = {}
        self.EntityGenerations:Dict[str, int] = {}
        self.EntityRateLimiters:Dict[str, EntityRateLimiter] = {}
        self.OccurrenceRateLimiters:Dict[str, OccurrenceRateLimiter] = {}

        # Transport-level backoff when the Homeway service isn't reachable.
        self.ConsecutiveTransportFailures = 0
        self.NextSendAllowedAt = 0.0

        # Registry exposure updates are coalesced per entity and processed on their own worker
        # because they require an HA WebSocket `get_states` round-trip.
        self.RegistryCondition = threading.Condition()
        self.PendingRegistryUpdates:Dict[str, Dict[str, Any]] = {}
        self.RegistryFirstAddAt:Optional[float] = None
        self.RegistryLastAddAt:Optional[float] = None

        # Start our worker threads.
        self.SenderThread = threading.Thread(target=self._SenderWorker, name="AssistantEventSender")
        self.SenderThread.daemon = True
        self.SenderThread.start()

        self.RegistryThread = threading.Thread(target=self._RegistryWorker, name="EntityRegistryUpdated")
        self.RegistryThread.daemon = True
        self.RegistryThread.start()

        # We need to detect the temp units so the server knows how to interpret climate/sensor values.
        self.TempThread = threading.Thread(target=self._TempUnitsDetector, name="HaTempUnitsDetector")
        self.TempThread.daemon = True
        self.TempThread.start()


    def SetHomewayApiKey(self, key:str) -> None:
        # When we get the API key for the first time, request a startup sync so assistants
        # get reconciled, and wake the sender thread immediately.
        with self.WakeCondition:
            hadKey = self.HomewayApiKey is not None and len(self.HomewayApiKey) > 0
            self.HomewayApiKey = key
            if hadKey is False and key is not None and len(key) > 0:
                self.PendingStartupSync = True
            self.WakeCondition.notify_all()


    # Called by HomeContext so we can trigger a cache refresh on structural HA changes.
    def SetHomeContextCallback(self, callback:Callable[[], None]) -> None:
        self.HomeContextCallback = callback


    # Set the home context object, which we use for looking up entity exposure and names.
    def SetHomeContext(self, homeContext:IHomeContext) -> None:
        self.HomeContext = homeContext


    # Registers the Home Assistant WebSocket connection, needed to query live states on exposure changes.
    def RegisterHomeAssistantWebsocketCon(self, haWebSocketCon:IHomeAssistantWebSocket) -> None:
        self.HaWebSocketCon = haWebSocketCon


    # Called by the HA connection class on the WS receive thread whenever HA sends any event.
    # Important! This must never block on HA WS queries or network I/O.
    def OnEvent(self, eventRoot:Dict[str, Any], haVersion:Optional[str]) -> None:
        # Always update the HA version if we get it.
        if haVersion is not None:
            self.HaVersion = haVersion

        eventType = eventRoot.get("event_type", None)
        if eventType is None:
            self.Logger.warning("Event Handler got an event that was missing the event_type.")
            return

        if eventType == "entity_registry_updated":
            self._HandleEntityRegistryUpdatedEvent(eventRoot)
            return

        if eventType == "state_changed":
            self._HandleStateChangedEvent(eventRoot)
            return


    def _HandleStateChangedEvent(self, eventRoot:Dict[str, Any]) -> None:
        if EventHandler.c_LogEvents and self.Logger.isEnabledFor(logging.DEBUG):
            self.Logger.info(f"Incoming HA State Changed Event:\r\n{json.dumps(eventRoot, indent=2)}")

        # Pull out the common fields. Note old_state or new_state can legitimately be None on add/remove.
        eventData:Optional[Dict[str, Any]] = eventRoot.get("data", None)
        if not isinstance(eventData, dict):
            self.Logger.warning("Event Handler got an event that was missing the data field.")
            return
        entityId:Optional[str] = eventData.get("entity_id", None)
        if not isinstance(entityId, str) or len(entityId) == 0:
            self.Logger.warning("Event Handler got an event that was missing the entity_id field.")
            return
        newState_CanBeNone:Optional[Dict[str, Any]] = eventData.get("new_state", None)
        oldState_CanBeNone:Optional[Dict[str, Any]] = eventData.get("old_state", None)
        if any(state is not None and (not isinstance(state, dict) or not isinstance(state.get("attributes", {}), dict))
               for state in (newState_CanBeNone, oldState_CanBeNone)):
            self.Logger.warning("Ignoring malformed HA state.")
            return
        if newState_CanBeNone is None and oldState_CanBeNone is None:
            self.Logger.debug(f"Event Handler got an event missing both new_state and old_state for {entityId}.")
            return

        # Special case: we don't get sun.sun in the list entity command, so always ignore it.
        if entityId == "sun.sun":
            return

        # We combine report state and request sync into a single API on the server:
        #   - Device added:   old_state is None, new_state has the device info.
        #   - Device removed: new_state is None, old_state has the device info.
        #   - Device renamed: both exist and friendly_name changed.
        #   - State changed:  both exist and friendly_name is the same.
        oldAttributes:Dict[str, Any] = (oldState_CanBeNone.get("attributes") or {}) if oldState_CanBeNone is not None else {}
        newAttributes:Dict[str, Any] = (newState_CanBeNone.get("attributes") or {}) if newState_CanBeNone is not None else {}
        isAddRemoveOrNameChange = (
            oldState_CanBeNone is None
            or newState_CanBeNone is None
            or oldAttributes.get("friendly_name") != newAttributes.get("friendly_name")
        )

        now = time.monotonic()

        # Handle lifecycle changes (add, remove, rename) before domain ignoring so discovery stays accurate.
        if isAddRemoveOrNameChange:
            self._HandleLifecycleStateChange(entityId, newState_CanBeNone, oldState_CanBeNone, now)
            return

        # Both states are guaranteed non-None below this point.
        if newState_CanBeNone is None or oldState_CanBeNone is None:
            return

        # Skip domains we never report proactive state changes for.
        if entityId.startswith(self.c_DomainsToIgnoreForStateChanges):
            return

        # Fast-path exposure check on the WS thread ONLY using the already-cached registry map.
        # If the entity is known to be disabled or unexposed to both assistants, drop it right here
        # without ever touching the mailbox or rate limiters. If the cache is cold or missing this
        # entity, let it proceed so the sender thread can safely refresh HomeContext off the WS thread.
        if self._IsKnownUnexposedInCache(entityId):
            with self.WakeCondition:
                self._ForgetEntityLocked(entityId)
            return

        # Handle discrete occurrence domains (doorbells, buttons). Each trigger is its own event,
        # not a persistent state to collapse away.
        if entityId.startswith(self.c_OccurrenceDomains):
            self._HandleOccurrenceStateChange(entityId, newState_CanBeNone, oldState_CanBeNone, now)
            return

        # Ordinary state change: build trimmed wire snapshots + normalized assistant signatures.
        tempUnits = self.HaTempUnits
        newSnapshot = self._BuildStateSnapshot(entityId, newState_CanBeNone, tempUnits)
        oldSnapshot = self._BuildStateSnapshot(entityId, oldState_CanBeNone, tempUnits)
        if newSnapshot is None or oldSnapshot is None:
            return

        # Drop attribute-only noise (media_position, entity_picture, linkquality, last_seen, etc.)
        # before it ever touches the mailbox or spends a burst token.
        if newSnapshot.Signature == oldSnapshot.Signature:
            return

        # Attach HwTempUnits to NewState (matching the server contract).
        newSnapshot.WireState["HwTempUnits"] = tempUnits

        # Record in the per-entity coalescing mailbox.
        with self.WakeCondition:
            existingPending = self.PendingStates.get(entityId)
            if existingPending is not None:
                baseline = existingPending.Baseline
            else:
                # If a state update for this entity is currently in flight, compare against THAT
                # state (not the older LastReportedStates) so a reversal back to the pre-flight
                # value isn't mistakenly dropped as a no-op!
                inFlight = self.InFlightStates.get(entityId)
                if inFlight is not None:
                    baseline = inFlight.Latest
                else:
                    lastReported = self.LastReportedStates.get(entityId)
                    baseline = lastReported if lastReported is not None else oldSnapshot

            # If rapid changes bounced back to the exact state the server already has (or is about
            # to receive from the in-flight upload), cancel the pending update instead of sending a no-op!
            if newSnapshot.Signature == baseline.Signature:
                self.PendingStates.pop(entityId, None)
                return

            if existingPending is not None:
                # Keep the existing ReadyAt so continuous updates (like a dimmer slider) coalesce
                # cleanly without pushing the send deadline out forever.
                existingPending.Latest = newSnapshot
            else:
                self._EvictIfNeededLocked(self.PendingStates)
                limiter = self._GetOrCreateStateLimiterLocked(entityId, now)
                readyAt, wasThrottled = limiter.ScheduleSend(now, self.c_StateCoalesceDelaySec, self.c_StateThrottleResetQuietSec)
                pending = PendingStateUpdate(entityId, newSnapshot, baseline, readyAt)
                pending.WasThrottled = wasThrottled
                pending.Generation = self.EntityGenerations.get(entityId, 0)
                self.PendingStates[entityId] = pending

            self.WakeCondition.notify_all()


    def _MarkLifecycleChangeLocked(self, entityId:str) -> None:
        self.LifecycleVersion += 1
        self.LifecycleVersions.pop(entityId, None)
        self._EvictIfNeededLocked(self.LifecycleVersions)
        self.LifecycleVersions[entityId] = self.LifecycleVersion


    def _HandleLifecycleStateChange(self, entityId:str, newState:Optional[Dict[str, Any]], oldState:Optional[Dict[str, Any]], now:float) -> None:
        # Always forget stale per-entity state tracking on add/remove/rename, even if the entity
        # is hidden or validation fails below.
        with self.WakeCondition:
            self._ForgetEntityLocked(entityId)

        # Refresh HomeContext so its cached entity tree stays up to date.
        self._FireHomeContextUpdateCallback()

        # For a removal (newState is None), the entity won't exist in HomeContext anymore, so we
        # send to both assistants and let the server ignore whichever one doesn't have it.
        # For add/rename, if the entity is already known to be unexposed in cache, we can skip it
        # right here; otherwise resolve exposure on the sender thread.
        targets:Optional[Tuple[bool, bool]] = None
        if newState is None:
            targets = (True, True)
        elif self._IsKnownUnexposedInCache(entityId):
            return

        newWireState:Optional[Dict[str, Any]] = None
        oldWireState:Optional[Dict[str, Any]] = None
        if newState is not None:
            newSnapshot = self._BuildStateSnapshot(entityId, newState, self.HaTempUnits)
            if newSnapshot is None:
                return
            newSnapshot.WireState["HwTempUnits"] = self.HaTempUnits
            newWireState = newSnapshot.WireState
        if oldState is not None:
            oldSnapshot = self._BuildStateSnapshot(entityId, oldState, self.HaTempUnits)
            if oldSnapshot is None:
                if newState is not None:
                    return
                oldWireState = self._MakeRemovalPlaceholderState(entityId)
            else:
                oldWireState = oldSnapshot.WireState

        item = PendingLifecycleEvent(entityId, "both", targets, now)
        item.NewWireState = newWireState
        item.OldWireState = oldWireState
        item.ReadyAt = now + self.c_LifecycleCoalesceDelaySec

        # A full delete covers both assistants. A re-creation may only be
        # exposed to one, in which case the other deletion is still required.
        covered = (True, True)
        if newState is not None and self.HomeContext is not None:
            entity = self.HomeContext.GetEntityById(entityId)
            covered = self._GetAssistantTargets(self.HomeContext, entity) if entity is not None else (False, False)
        with self.WakeCondition:
            self._MarkLifecycleChangeLocked(entityId)
            existing = self.PendingLifecycle.get(item.Key)
            if existing is not None and existing.NewWireState is None and newState is not None:
                del self.PendingLifecycle[item.Key]
                if covered[0] != covered[1]:
                    self._RestoreLifecycleLocked(existing, existing.ReadyAt, covered)
            if covered[0]:
                self.PendingLifecycle.pop((entityId, "alexa"), None)
            if covered[1]:
                self.PendingLifecycle.pop((entityId, "google"), None)
            if existing is not None:
                item.ReadyAt = min(item.ReadyAt, existing.ReadyAt)
            else:
                self._EvictIfNeededLocked(self.PendingLifecycle)
            self.PendingLifecycle[item.Key] = item
            self.WakeCondition.notify_all()


    def _HandleOccurrenceStateChange(self, entityId:str, newState:Dict[str, Any], oldState:Dict[str, Any], now:float) -> None:
        # In HA, event.* and button.* entities mark each real trigger by changing `state` to a
        # new timestamp. If `state` didn't change (e.g. an icon or attribute-only tweak), it's
        # NOT a new ring/press — don't invent a phantom occurrence.
        if newState.get("state") == oldState.get("state"):
            return

        newSnapshot = self._BuildStateSnapshot(entityId, newState, self.HaTempUnits)
        oldSnapshot = self._BuildStateSnapshot(entityId, oldState, self.HaTempUnits)
        if newSnapshot is None or oldSnapshot is None:
            return
        newSnapshot.WireState["HwTempUnits"] = self.HaTempUnits

        with self.WakeCondition:
            limiter = self.OccurrenceRateLimiters.get(entityId)
            if limiter is None:
                limiter = OccurrenceRateLimiter(now, self.c_OccurrenceBurstCapacity, self.c_OccurrenceTokenRefillSec)
                self._EvictIfNeededLocked(self.OccurrenceRateLimiters)
                self.OccurrenceRateLimiters[entityId] = limiter
            if not limiter.TryConsume(now):
                self.Logger.debug(f"Rate limiting runaway occurrence entity {entityId}.")
                return

            if len(self.PendingOccurrences) >= self.c_MaxPendingOccurrences:
                self.PendingOccurrences.popleft()
            self.PendingOccurrences.append(PendingOccurrenceEvent(entityId, newSnapshot.WireState, oldSnapshot.WireState, now))
            self.WakeCondition.notify_all()


    def _HandleEntityRegistryUpdatedEvent(self, eventRoot:Dict[str, Any]) -> None:
        # Always trigger a HomeContext refresh since many registry changes matter to Sage/discovery,
        # and HomeContext already debounces rapid refreshes.
        self._FireHomeContextUpdateCallback()

        dataDict:Optional[Dict[str, Any]] = eventRoot.get("data", None)
        if not isinstance(dataDict, dict):
            self.Logger.warning("Entity Registry Updated Event received, but missing data field. Ignoring event.")
            return
        entityId:Optional[str] = dataDict.get("entity_id", None)
        if not isinstance(entityId, str) or len(entityId) == 0:
            self.Logger.warning("Entity Registry Updated Event received, but missing entity_id field. Ignoring event.")
            return

        # Registry updates can be the only notification for a script or scene. Use
        # the same slot as state_changed so a duplicate removal coalesces with it.
        with self.WakeCondition:
            self._MarkLifecycleChangeLocked(entityId)
        action = dataDict.get("action")
        oldId = dataDict.get("old_entity_id")
        renamed = action == "update" and isinstance(oldId, str) and bool(oldId) and oldId != entityId
        if action == "remove" or renamed:
            removedId = oldId if action != "remove" and isinstance(oldId, str) else entityId
            with self.RegistryCondition:
                self.PendingRegistryUpdates.pop(removedId, None)
            self._HandleLifecycleStateChange(removedId, None, self._MakeRemovalPlaceholderState(removedId), time.monotonic())
            if action == "remove":
                return

        # An ID change creates a new endpoint. Compare against an unexposed
        # baseline and require a fresh, exposed registry entry and live state.
        changesDict:Optional[Dict[str, Any]] = dataDict.get("changes")
        if renamed or action == "create":
            changesDict = {"options": {}}
        if not isinstance(changesDict, dict) or not isinstance(changesDict.get("options"), dict):
            return

        now = time.monotonic()
        with self.RegistryCondition:
            # Keep the EARLIEST old changes dict for this entity in the current batch!
            # That way if a user flips exposure on and right back off within 400ms, we compare the
            # true original state against the final state and avoid sending a bogus add/remove.
            if entityId not in self.PendingRegistryUpdates:
                while len(self.PendingRegistryUpdates) >= self.c_MaxTrackedEntities:
                    oldestKey = next(iter(self.PendingRegistryUpdates))
                    del self.PendingRegistryUpdates[oldestKey]
                self.PendingRegistryUpdates[entityId] = changesDict
            if self.RegistryFirstAddAt is None:
                self.RegistryFirstAddAt = now
            self.RegistryLastAddAt = now
            self.RegistryCondition.notify_all()


    # Background worker that batches entity_registry_updated exposure events so bulk UI toggles
    # only do one HomeContext refresh and one HA `get_states` call.
    def _RegistryWorker(self) -> None:
        while True:
            try:
                batch, version = self._WaitForRegistryBatch()
                if batch:
                    self._ProcessRegistryUpdates(batch, version)
            except Exception as e:
                Sentry.OnException("EntityRegistryUpdated worker exception.", e)
                time.sleep(1.0)


    def _WaitForRegistryBatch(self) -> Tuple[Dict[str, Dict[str, Any]], int]:
        with self.RegistryCondition:
            while True:
                if len(self.PendingRegistryUpdates) == 0:
                    self.RegistryCondition.wait()
                    continue

                now = time.monotonic()
                firstAt = self.RegistryFirstAddAt if self.RegistryFirstAddAt is not None else now
                lastAt = self.RegistryLastAddAt if self.RegistryLastAddAt is not None else now

                collapseTarget = firstAt + self.c_RegistryCollapseDelaySec
                quietTarget = lastAt + self.c_RegistryQuietDelaySec
                maxTarget = firstAt + self.c_RegistryMaxWaitSec
                readyAt = min(maxTarget, max(collapseTarget, quietTarget))

                if now < readyAt:
                    self.RegistryCondition.wait(readyAt - now)
                    continue

                batch = self.PendingRegistryUpdates
                self.PendingRegistryUpdates = {}
                self.RegistryFirstAddAt = None
                self.RegistryLastAddAt = None
                return batch, self.LifecycleVersion


    def _ProcessRegistryUpdates(self, pendingRegistryUpdates:Dict[str, Dict[str, Any]], version:Optional[int]=None) -> None:
        if version is None:
            version = self.LifecycleVersion
        if self.HaWebSocketCon is None or self.HomeContext is None:
            self.Logger.error("Entity Registry Updated Event received, but no HA WebSocket connection or Home Context is registered. Ignoring event.")
            return

        start = time.monotonic()
        forceRefresh = True
        # Each entry is (entityId, alexaChangedTo, googleChangedTo).
        exposureChanges:List[Tuple[str, Optional[bool], Optional[bool]]] = []

        for entityId, oldChangesDict in pendingRegistryUpdates.items():
            # Force refresh on the first entity so we pull the latest registry snapshot from HA once.
            newEntityDict = self.HomeContext.GetEntityById(entityId, forceRefresh=forceRefresh)
            forceRefresh = False
            if newEntityDict is None:
                self.Logger.warning(f"Entity Registry Updated Event received, but entity {entityId} not found in Home Context. Ignoring event.")
                continue

            isDisabled = self.HomeContext.IsDisabled(newEntityDict)
            alexaExposed = (not isDisabled) and self.HomeContext.IsExposeToAssistant(newEntityDict, checkAlexa=True)
            googleExposed = (not isDisabled) and self.HomeContext.IsExposeToAssistant(newEntityDict, checkGoogle=True)

            oldAlexaExposed = self.HomeContext.IsExposeToAssistant(oldChangesDict, checkAlexa=True)
            oldGoogleExposed = self.HomeContext.IsExposeToAssistant(oldChangesDict, checkGoogle=True)

            alexaChangedTo:Optional[bool] = alexaExposed if oldAlexaExposed != alexaExposed else None
            googleChangedTo:Optional[bool] = googleExposed if oldGoogleExposed != googleExposed else None

            if alexaChangedTo is None and googleChangedTo is None:
                self.Logger.info(f"Entity Registry Updated Event for {entityId} but old and new Google/Alexa exposure are the same. Ignoring event.")
                continue

            # If this entity is no longer exposed to ANY assistant (or was disabled), clear its
            # pending mailbox entry immediately so even if `get_states` below fails, nothing leaks.
            # If one assistant is STILL exposed, leave PendingStates untouched — late exposure
            # resolution on the sender thread will automatically route it only to the remaining assistant!
            if not (alexaExposed or googleExposed):
                with self.WakeCondition:
                    self._ForgetEntityLocked(entityId)

            exposureChanges.append((entityId, alexaChangedTo, googleChangedTo))

        if len(exposureChanges) == 0:
            return

        # Exposure removals only need EntityId + a non-null OldState on the server (neither Alexa
        # DeleteReport nor Google RequestSync reads live attributes on removal), so queue them
        # immediately without depending on `get_states` succeeding!
        queuedAny = False
        additionsNeeded:List[Tuple[str, bool, bool]] = []
        for entityId, alexaChangedTo, googleChangedTo in exposureChanges:
            if alexaChangedTo is False:
                self._QueueExposureLifecycleEvent(entityId, "alexa", False, self._MakeRemovalPlaceholderState(entityId), version)
                queuedAny = True
            if googleChangedTo is False:
                self._QueueExposureLifecycleEvent(entityId, "google", False, self._MakeRemovalPlaceholderState(entityId), version)
                queuedAny = True

            needAlexaAdd = alexaChangedTo is True
            needGoogleAdd = googleChangedTo is True
            if needAlexaAdd or needGoogleAdd:
                additionsNeeded.append((entityId, needAlexaAdd, needGoogleAdd))

        # Only query HA for live states if at least one entity was newly exposed (adds need attributes + friendly_name).
        # Because add events only fire once, give `get_states` one quick retry if HA was momentarily busy.
        if len(additionsNeeded) > 0:
            response = self.HaWebSocketCon.SendAndReceiveMsg({"type": "get_states"})
            if response is None or response.get("success") is not True or not isinstance(response.get("result"), list):
                time.sleep(self.c_RegistryGetStatesRetryDelaySec)
                response = self.HaWebSocketCon.SendAndReceiveMsg({"type": "get_states"})
            if response is None or response.get("success") is not True or not isinstance(response.get("result"), list):
                self.Logger.warning("Entity Registry Updated Event received, but failed to get entity states from the HA WebSocket connection. Ignoring event.")
            else:
                stateByEntityId:Dict[str, Dict[str, Any]] = {}
                rawResults:List[Any] = response["result"]
                for entityState in rawResults:
                    if isinstance(entityState, dict):
                        typedEntityState:Dict[str, Any] = entityState
                        eId = typedEntityState.get("entity_id", None)
                        if isinstance(eId, str):
                            stateByEntityId[eId] = typedEntityState

                for entityId, needAlexaAdd, needGoogleAdd in additionsNeeded:
                    foundEntityState = stateByEntityId.get(entityId)
                    if foundEntityState is None:
                        self.Logger.warning(f"Entity Registry Updated Event received, but entity {entityId} not found in HA states. Ignoring event.")
                        continue

                    snapshot = self._BuildStateSnapshot(entityId, foundEntityState, self.HaTempUnits)
                    if snapshot is None:
                        self.Logger.warning(f"Entity Registry Updated Event {entityId} generated no send payload, likely missing friendly name. Ignoring event.")
                        continue

                    if needAlexaAdd:
                        self._QueueExposureLifecycleEvent(entityId, "alexa", True, snapshot.WireState, version)
                        queuedAny = True
                    if needGoogleAdd:
                        self._QueueExposureLifecycleEvent(entityId, "google", True, snapshot.WireState, version)
                        queuedAny = True

        if queuedAny:
            with self.WakeCondition:
                self.WakeCondition.notify_all()

        elapsed = time.monotonic() - start
        self.Logger.debug(f"Entity Registry Updated Event processing took {elapsed:0.2f} seconds for {len(exposureChanges)} events.")


    def _MakeRemovalPlaceholderState(self, entityId:str) -> Dict[str, Any]:
        friendlyName = self.HomeContext.MakeFriendlyNameFromEntityId(entityId) if self.HomeContext is not None else None
        if not friendlyName:
            friendlyName = entityId
        return {"state": "off", "attributes": {"friendly_name": friendlyName}}


    def ReconcileAlexa(self, entities:List[Dict[str, Any]], version:int) -> None:
        if self.HomeContext is None or self.HaWebSocketCon is None:
            return
        changes = self.AlexaSync.CheckRegistry(entities, self.HomeContext, self.HaWebSocketCon)
        for entityId, state in changes:
            if state is None:
                wire = self._MakeRemovalPlaceholderState(entityId)
            else:
                snapshot = self._BuildStateSnapshot(entityId, state, self.HaTempUnits)
                if snapshot is None:
                    continue
                wire = snapshot.WireState
            self._QueueExposureLifecycleEvent(entityId, "alexa", state is not None, wire, version, reconcile=True)


    def _QueueExposureLifecycleEvent(self, entityId:str, scope:str, isExposed:bool, wireState:Dict[str, Any], version:Optional[int]=None, reconcile:bool=False) -> None:
        now = time.monotonic()
        targets = (True, False) if scope == "alexa" else (False, True)
        item = PendingLifecycleEvent(entityId, scope, targets, now)
        stateCopy = copy.deepcopy(wireState)
        if isExposed:
            stateCopy["HwTempUnits"] = self.HaTempUnits
            item.NewWireState = stateCopy
        else:
            item.OldWireState = stateCopy
        # Exposure updates already waited in _RegistryWorker's debounce window, so send them right away.
        item.ReadyAt = now

        with self.WakeCondition:
            # An HA request may return after an entity was removed or re-exposed.
            # Check the version while holding the same lock as the mailbox update.
            if version is not None and self.LifecycleVersions.get(entityId, 0) > version:
                return
            if reconcile and (item.Key in self.PendingLifecycle or (entityId, "both") in self.PendingLifecycle):
                return
            full = self.PendingLifecycle.get((entityId, "both"))
            if full is not None:
                if full.NewWireState is None:
                    if not isExposed:
                        return
                    # Re-exposure supersedes the deletion for this assistant only.
                    other = "google" if scope == "alexa" else "alexa"
                    del self.PendingLifecycle[full.Key]
                    full.TargetScope = other
                    full.Key = (entityId, other)
                    full.Targets = (other == "alexa", other == "google")
                    self.PendingLifecycle[full.Key] = full
                elif isExposed:
                    # The pending add/rename already resolves current exposure at send time.
                    self.PendingLifecycle.pop(item.Key, None)
                    return
            if item.Key not in self.PendingLifecycle:
                self._EvictIfNeededLocked(self.PendingLifecycle)
            self.PendingLifecycle[item.Key] = item
            self.WakeCondition.notify_all()


    # Single background worker that owns scheduling, exposure resolution, batching, and HTTPS uploads.
    def _SenderWorker(self) -> None:
        while True:
            try:
                batch = self._WaitForNextBatch()
                if batch is None or batch.IsEmpty():
                    continue
                self._ProcessBatch(batch)
            except Exception as e:
                Sentry.OnException("AssistantEventSender worker exception.", e)
                time.sleep(2.0)


    # Blocks until we have an API key and at least one item is due to be uploaded, then drains
    # up to c_MaxBatchSize ready items in priority order.
    def _WaitForNextBatch(self) -> Optional[PendingBatch]:
        with self.WakeCondition:
            while True:
                # Don't do anything until the primary Homeway connection gives us an API key.
                if self.HomewayApiKey is None or len(self.HomewayApiKey) == 0:
                    self.WakeCondition.wait()
                    continue

                now = time.monotonic()
                self._PruneExpiredItemsLocked(now)

                # Respect global transport backoff if the server was unreachable.
                if self.NextSendAllowedAt > now:
                    self.WakeCondition.wait(self.NextSendAllowedAt - now)
                    continue

                batch = self._TakeReadyBatchLocked(now)
                if not batch.IsEmpty():
                    return batch

                nextWakeAt = self._GetNextWakeTimeLocked()
                if nextWakeAt is None:
                    self.WakeCondition.wait()
                else:
                    waitSec = nextWakeAt - now
                    if waitSec > 0.0:
                        self.WakeCondition.wait(waitSec)


    def _PruneExpiredItemsLocked(self, now:float) -> None:
        # Drop stale occurrences (e.g. doorbells from >30s ago while the internet was down).
        # Note: we intentionally do NOT expire PendingLifecycle here! Add/remove/rename events
        # only fire once and PendingLifecycle is already coalesced per entity and bounded by
        # c_MaxTrackedEntities, so keeping them until we reconnect avoids devices drifting out of sync.
        while self.PendingOccurrences and (now - self.PendingOccurrences[0].CreatedAt) > self.c_OccurrenceMaxAgeSec:
            self.PendingOccurrences.popleft()


    def _GetNextWakeTimeLocked(self) -> Optional[float]:
        earliest:Optional[float] = None
        if self.PendingStartupSync or len(self.PendingOccurrences) > 0:
            return 0.0

        for lifecycleItem in self.PendingLifecycle.values():
            if earliest is None or lifecycleItem.ReadyAt < earliest:
                earliest = lifecycleItem.ReadyAt

        for stateItem in self.PendingStates.values():
            if earliest is None or stateItem.ReadyAt < earliest:
                earliest = stateItem.ReadyAt

        return earliest


    # Drains up to c_MaxBatchSize ready items under self.Lock, strictly prioritizing:
    #   1) startup_sync
    #   2) lifecycle events (add / remove / rename / exposure)
    #   3) discrete occurrence events (doorbells / buttons)
    #   4) ordinary state updates (earliest ReadyAt first, at most 1 per entity!)
    def _TakeReadyBatchLocked(self, now:float) -> PendingBatch:
        batch = PendingBatch()
        remaining = self.c_MaxBatchSize

        if self.PendingStartupSync and remaining > 0:
            self.PendingStartupSync = False
            batch.HasStartupSync = True
            remaining -= 1

        # An idempotent device report can be retried for much longer than a state
        # change. Never include a button press, startup sync or another report type.
        if not batch.HasStartupSync and remaining > 0 and self.PendingLifecycle:
            readyLifecycle = [item for item in self.PendingLifecycle.values() if item.ReadyAt <= now]
            readyLifecycle.sort(key=lambda item: item.ReadyAt)
            for lifecycleItem in readyLifecycle:
                if (lifecycleItem.NewWireState is None) != (readyLifecycle[0].NewWireState is None):
                    break
                del self.PendingLifecycle[lifecycleItem.Key]
                batch.LifecycleItems.append(lifecycleItem)
                remaining -= 1
                if remaining == 0:
                    break
            if batch.LifecycleItems:
                return batch

        # Google Home deduplicates by EntityId within a single batch, so keep at most one
        # occurrence per entity in a batch. A second press of the same doorbell stays at the
        # front of the queue and goes out right away in the next batch!
        seenOccurrenceEntities:Dict[str, bool] = {}
        while remaining > 0 and self.PendingOccurrences:
            nextOccurrence = self.PendingOccurrences[0]
            if (now - nextOccurrence.CreatedAt) > self.c_OccurrenceMaxAgeSec:
                self.PendingOccurrences.popleft()
                continue
            if nextOccurrence.EntityId in seenOccurrenceEntities:
                break
            self.PendingOccurrences.popleft()
            seenOccurrenceEntities[nextOccurrence.EntityId] = True
            batch.OccurrenceItems.append(nextOccurrence)
            remaining -= 1

        if remaining > 0 and self.PendingStates:
            readyStates = [item for item in self.PendingStates.values() if item.ReadyAt <= now]
            readyStates.sort(key=lambda item: item.ReadyAt)
            for stateItem in readyStates[:remaining]:
                del self.PendingStates[stateItem.EntityId]
                self.InFlightStates[stateItem.EntityId] = stateItem
                batch.StateItems.append(stateItem)
                remaining -= 1

        return batch


    # Resolves exposure, encodes JSON, and uploads one batch chunk.
    # Returns "sent", "dropped", "empty", or "requeued".
    def _ProcessBatch(self, batch:PendingBatch) -> str:
        now = time.monotonic()
        try:
            try:
                preparedEvents = self._PrepareBatch(batch, now)
            except Exception as e:
                Sentry.OnException("Failed to prepare assistant state events", e)
                self._RequeuePendingBatchAfterFailure(batch, now)
                return "requeued"

            if len(preparedEvents) == 0:
                return "empty"

            return self._UploadPreparedEvents(preparedEvents)
        finally:
            # Always clear InFlightStates entries for this batch before moving on so nothing can
            # ever get stuck in flight after an empty filter, drop, or unexpected error.
            if batch.StateItems:
                with self.WakeCondition:
                    for stateItem in batch.StateItems:
                        if self.InFlightStates.get(stateItem.EntityId) is stateItem:
                            del self.InFlightStates[stateItem.EntityId]
            if batch.LifecycleItems:
                # An add can supersede a failed deletion before we know its exposure.
                # If the replacement never reached Alexa, verify it against live HA
                # once the sender no longer has an Alexa retry for this endpoint.
                with self.WakeCondition:
                    unscheduled = [item.EntityId for item in batch.LifecycleItems
                                   if (item.EntityId, "alexa") not in self.PendingLifecycle
                                   and (item.EntityId, "both") not in self.PendingLifecycle]
                if unscheduled and self.AlexaSync.ResumeReconciliation(unscheduled):
                    self._FireHomeContextUpdateCallback()


    # Resolves assistant exposure on the sender thread (off the WS thread) and builds wire payloads.
    def _PrepareBatch(self, batch:PendingBatch, now:float) -> List[PreparedEvent]:
        prepared:List[PreparedEvent] = []
        unexposedEntityIds:List[str] = []
        refreshedRegistry = False

        if batch.HasStartupSync:
            prepared.append(PreparedEvent("startup_sync", self._MakeWireEvent("startup_sync", (True, True), None, None), None))

        for lifecycleItem in batch.LifecycleItems:
            targets = lifecycleItem.Targets
            if lifecycleItem.NewWireState is not None:
                current, refreshedRegistry = self._ResolveAssistantTargets(lifecycleItem.EntityId, refreshedRegistry, requireExposure=True)
                if current is None:
                    unexposedEntityIds.append(lifecycleItem.EntityId)
                    continue
                # A retry can lose exposure but must never gain a new destination.
                targets = current if targets is None else (current[0] and targets[0], current[1] and targets[1])
                if not any(targets):
                    continue
                lifecycleItem.Targets = targets
            if targets is None:
                continue
            wireEvent = self._MakeWireEvent(lifecycleItem.EntityId, targets, lifecycleItem.NewWireState, lifecycleItem.OldWireState)
            prepared.append(PreparedEvent("lifecycle", wireEvent, lifecycleItem))

        for occurrenceItem in batch.OccurrenceItems:
            targets, refreshedRegistry = self._ResolveAssistantTargets(occurrenceItem.EntityId, refreshedRegistry)
            if targets is None:
                unexposedEntityIds.append(occurrenceItem.EntityId)
                continue
            wireEvent = self._MakeWireEvent(occurrenceItem.EntityId, targets, occurrenceItem.NewWireState, occurrenceItem.OldWireState)
            prepared.append(PreparedEvent("occurrence", wireEvent, occurrenceItem))

        chargedStateItems:List[PendingStateUpdate] = []
        for stateItem in batch.StateItems:
            # Double check it's still an actual state delta (defensive check).
            if stateItem.Latest.Signature == stateItem.Baseline.Signature:
                continue

            targets, refreshedRegistry = self._ResolveAssistantTargets(stateItem.EntityId, refreshedRegistry)
            if targets is None:
                unexposedEntityIds.append(stateItem.EntityId)
                continue

            wireEvent = self._MakeWireEvent(stateItem.EntityId, targets, stateItem.Latest.WireState, stateItem.Baseline.WireState)
            prepared.append(PreparedEvent("state", wireEvent, stateItem))
            chargedStateItems.append(stateItem)

        # Clean up any entities we learned are unexposed and charge rate limiters for confirmed sends.
        if unexposedEntityIds or chargedStateItems:
            with self.WakeCondition:
                for entityId in unexposedEntityIds:
                    # Only clear tracking if no brand-new pending update already arrived for it.
                    if entityId not in self.PendingStates:
                        self._ForgetEntityLocked(entityId)
                for stateItem in chargedStateItems:
                    if not stateItem.ChargedRateLimit and stateItem.Generation == self.EntityGenerations.get(stateItem.EntityId, 0):
                        limiter = self._GetOrCreateStateLimiterLocked(stateItem.EntityId, now)
                        limiter.OnSent(now, stateItem.WasThrottled, self.c_StateThrottleResetQuietSec)
                        stateItem.ChargedRateLimit = True

        return prepared


    # Looks up assistant exposure for an entity on the sender thread.
    # Returns (isAlexa, isGoogle), or None if the entity is disabled / not exposed to either assistant.
    # If the entity isn't in the cached registry yet, force-refreshes HomeContext at most once per batch;
    # if it's still absent (e.g. legacy non-registry entity or refresh failed), falls back to (True, True).
    def _ResolveAssistantTargets(self, entityId:str, alreadyRefreshed:bool, requireExposure:bool=False) -> Tuple[Optional[Tuple[bool, bool]], bool]:
        if self.HomeContext is None:
            return (True, True), alreadyRefreshed

        entity = self.HomeContext.GetEntityById(entityId)
        if entity is None and not alreadyRefreshed:
            entity = self.HomeContext.GetEntityById(entityId, forceRefresh=True)
            alreadyRefreshed = True

        if entity is None:
            return (None if requireExposure else (True, True)), alreadyRefreshed

        alexa, google = self._GetAssistantTargets(self.HomeContext, entity)
        if not (alexa or google):
            return None, alreadyRefreshed
        return (alexa, google), alreadyRefreshed


    def _UploadPreparedEvents(self, preparedEvents:List[PreparedEvent]) -> str:
        apiKey = self.HomewayApiKey
        if apiKey is None or len(apiKey) == 0:
            self._RequeuePreparedAfterTransportFailure(preparedEvents, time.monotonic())
            return "requeued"

        encoded = self._EncodeEventBatch(preparedEvents, apiKey)
        if encoded is None:
            return "dropped"
        body, encodedEvents = encoded

        # Persist only the IDs that survived serialization. Recover from live HA
        # state on restart instead of replaying potentially obsolete attributes.
        tracked = [e.WireEvent["EntityId"] for e in encodedEvents if e.Kind == "lifecycle" and e.WireEvent.get("IsUpdateForAlexa", True)]
        if tracked:
            self.AlexaSync.MarkPending(tracked)

        url = "https://homeway.io/api/plugin-api/statechangeevents"
        if self.DevLocalHomewayServerAddress is not None:
            url = f"http://{self.DevLocalHomewayServerAddress}/api/plugin-api/statechangeevents"
        self.Logger.debug(f"AssistantEventSender uploading {len(encodedEvents)} events ({len(body)} bytes).")

        lifecycle = all(event.Kind == "lifecycle" for event in encodedEvents)
        serverErrorAttempts = 0
        readTimeoutAttempts = 0
        retriedAfterKeyRotation = False
        serverErrorDelay = self.c_ServerErrorBackoffInitialSec

        while True:
            try:
                started = time.monotonic()
                result = HttpSessions.GetSession(url).post(
                    url,
                    data=body,
                    headers={"Content-Type": "application/json"},
                    timeout=self.c_UploadTimeoutSec
                )

                if 200 <= result.status_code < 300:
                    self.Logger.debug("Assistant upload accepted in %.2fs (%d events).", time.monotonic() - started, len(encodedEvents))
                    if tracked:
                        self.AlexaSync.Finish(tracked, "NewState" in encodedEvents[0].WireEvent)
                    self._CommitBatchSuccess(encodedEvents)
                    return "sent"

                # If our API key rotated on reconnect while this chunk was in flight, re-encode once.
                if result.status_code == 401 and not retriedAfterKeyRotation:
                    currentKey = self.HomewayApiKey
                    if currentKey is not None and len(currentKey) > 0 and currentKey != apiKey:
                        retriedAfterKeyRotation = True
                        apiKey = currentKey
                        reencoded = self._EncodeEventBatch(encodedEvents, apiKey)
                        if reencoded is None:
                            return "dropped"
                        body, encodedEvents = reencoded
                        continue

                if 400 <= result.status_code < 500 and result.status_code not in (408, 429):
                    if tracked:
                        # Remember a permanent rejection until exposure changes.
                        self.AlexaSync.Finish(tracked, "NewState" in encodedEvents[0].WireEvent)
                    self.Logger.error(f"Assistant state upload rejected with HTTP {result.status_code}, dropping chunk of {len(encodedEvents)} events.")
                    return "dropped"

                self._RecordUploadFailure(f"HTTP {result.status_code}")
                if lifecycle:
                    headers = getattr(result, "headers", None)
                    if result.status_code == 503 and headers is not None and headers.get("X-Homeway-Retry-Assistant") == "alexa":
                        # Google already received its independent sync request.
                        encodedEvents = [e for e in encodedEvents if e.WireEvent.get("IsUpdateForAlexa", True)]
                        for event in encodedEvents:
                            event.Source.Targets = (True, False)
                    return self._RetryDeviceReport(encodedEvents, self._GetRetryDelayForResponse(result, 0.0))

                # 429 or 5xx: retry this isolated chunk a bounded number of times so transient
                # deploys succeed, but keep it simple and best-effort — drop after a few tries so
                # a poison-pill 500 or long outage can never wedge the add-on forever.
                if serverErrorAttempts >= self.c_MaxServerErrorRetries:
                    self.Logger.error(f"Assistant state upload failed with HTTP {result.status_code} after {serverErrorAttempts + 1} attempts, dropping chunk of {len(encodedEvents)} events.")
                    return "dropped"

                delay = self._GetRetryDelayForResponse(result, serverErrorDelay)
                self.Logger.warning(f"Assistant state upload returned HTTP {result.status_code}, retrying chunk in {delay}s.")
                serverErrorAttempts += 1
                serverErrorDelay = min(self.c_ServerErrorBackoffMaxSec, serverErrorDelay * 2.0)
                time.sleep(delay)

                # Re-check occurrence freshness after sleeping so e.g. a 60s Retry-After never sends a stale doorbell.
                refreshed = self._FilterExpiredOccurrencesBeforeRetry(body, encodedEvents, apiKey, time.monotonic())
                if refreshed is None:
                    return "dropped"
                body, encodedEvents = refreshed

            except requests.exceptions.ReadTimeout:
                self._RecordUploadFailure("ReadTimeout")
                if lifecycle:
                    return self._RetryDeviceReport(encodedEvents, self.c_ReadTimeoutRetryDelaySec)
                # A ReadTimeout can hide a POST that the service is still sending to Alexa!
                # Keep retries isolated to this chunk, wait longer, and cap attempts strictly so we
                # never spin up a duplicate-report amplification loop.
                if readTimeoutAttempts >= self.c_MaxReadTimeoutRetries:
                    self.Logger.warning(f"Assistant state upload timed out after {readTimeoutAttempts + 1} attempts, moving on to avoid duplicate reports.")
                    return "dropped"
                readTimeoutAttempts += 1
                self.Logger.warning(f"Assistant state upload hit ReadTimeout, retrying chunk once in {self.c_ReadTimeoutRetryDelaySec}s.")
                time.sleep(self.c_ReadTimeoutRetryDelaySec)

                refreshed = self._FilterExpiredOccurrencesBeforeRetry(body, encodedEvents, apiKey, time.monotonic())
                if refreshed is None:
                    return "dropped"
                body, encodedEvents = refreshed

            except requests.exceptions.RequestException as e:
                # Transport errors can occur before or during a request.
                # Re-merge into the mailbox so newer HA changes keep coalescing while offline, and
                # back off before trying again.
                reason = type(e).__name__
                if isinstance(e, requests.exceptions.SSLError):
                    reason = "TLS certificate verification failed" if "CERTIFICATE_VERIFY_FAILED" in str(e) else "TLS connection failed"
                self._RecordUploadFailure(reason)
                self._RequeuePreparedAfterTransportFailure(encodedEvents, time.monotonic())
                return "requeued"


    def _RecordUploadFailure(self, reason:str) -> None:
        now = time.monotonic()
        if self.UploadFailedAt is None:
            self.UploadFailedAt = now
            last = "never" if self.LastSuccessfulUpload is None else f"{now - self.LastSuccessfulUpload:.0f}s ago"
            self.Logger.warning("Assistant upload failed (%s). Last successful upload: %s.", reason, last)


    def _RetryDeviceReport(self, events:List[PreparedEvent], minimumDelay:float) -> str:
        # Leave the sender free to handle other endpoints and fresh occurrences.
        now = time.monotonic()
        with self.WakeCondition:
            for event in events:
                item:PendingLifecycleEvent = event.Source
                delay = min(300.0, self.c_ServerErrorBackoffInitialSec * (2 ** min(8, item.Retries)))
                item.Retries += 1
                self._RestoreLifecycleLocked(item, now + max(minimumDelay, delay))
            self.WakeCondition.notify_all()
        return "requeued"


    def _RestoreLifecycleLocked(self, item:PendingLifecycleEvent, readyAt:float, covered:Tuple[bool, bool]=(False, False)) -> None:
        # Respect newer changes per assistant. A Google-only rename cannot cancel
        # a failed Alexa deletion, and a failed Google add can never become an Alexa add.
        full = self.PendingLifecycle.get((item.EntityId, "both"))
        if full is not None:
            if full.NewWireState is None or item.NewWireState is not None:
                return
            entity = self.HomeContext.GetEntityById(item.EntityId) if self.HomeContext is not None else None
            if self.HomeContext is None or entity is None:
                return
            covered = self._GetAssistantTargets(self.HomeContext, entity)
        if item.Targets is not None:
            alexa = item.Targets[0] and not covered[0] and (item.EntityId, "alexa") not in self.PendingLifecycle
            google = item.Targets[1] and not covered[1] and (item.EntityId, "google") not in self.PendingLifecycle
            if not (alexa or google):
                return
            if not (alexa and google):
                item.TargetScope = "alexa" if alexa else "google"
                item.Key = (item.EntityId, item.TargetScope)
                item.Targets = (alexa, google)
        self._EvictIfNeededLocked(self.PendingLifecycle)
        item.ReadyAt = readyAt
        self.PendingLifecycle[item.Key] = item


    def _FilterExpiredOccurrencesBeforeRetry(self, currentBody:bytes, encodedEvents:List[PreparedEvent], apiKey:str, now:float) -> Optional[Tuple[bytes, List[PreparedEvent]]]:
        freshEvents:List[PreparedEvent] = []
        droppedAny = False
        for prepared in encodedEvents:
            if prepared.Kind == "occurrence":
                occurrenceItem:PendingOccurrenceEvent = prepared.Source
                if (now - occurrenceItem.CreatedAt) > self.c_OccurrenceMaxAgeSec:
                    droppedAny = True
                    continue
            freshEvents.append(prepared)

        if len(freshEvents) == 0:
            return None
        if not droppedAny:
            return currentBody, encodedEvents
        return self._EncodeEventBatch(freshEvents, apiKey)


    @staticmethod
    def _GetRetryDelayForResponse(response:Any, defaultDelaySec:float) -> float:
        if response.status_code == 429:
            headers = getattr(response, "headers", None)
            if headers is not None and hasattr(headers, "get"):
                retryAfter = headers.get("Retry-After")
                if isinstance(retryAfter, str):
                    try:
                        parsed = float(retryAfter.strip())
                        if math.isfinite(parsed) and parsed > 0.0:
                            return max(1.0, min(60.0, parsed))
                    except ValueError:
                        pass
        return defaultDelaySec


    # Commits LastReportedStates after a 2xx upload and reconciles any newer updates that arrived
    # while the POST was in flight!
    # State changes remain best effort. Device report delivery has a separate retry queue.
    def _CommitBatchSuccess(self, encodedEvents:List[PreparedEvent]) -> None:
        self.LastSuccessfulUpload = time.monotonic()
        if self.UploadFailedAt is not None:
            self.Logger.info("Assistant uploads recovered after %.1fs.", self.LastSuccessfulUpload - self.UploadFailedAt)
            self.UploadFailedAt = None
        with self.WakeCondition:
            self.ConsecutiveTransportFailures = 0
            self.NextSendAllowedAt = 0.0

            for prepared in encodedEvents:
                if prepared.Kind != "state":
                    continue
                stateItem:PendingStateUpdate = prepared.Source
                entityId = stateItem.EntityId

                # Fence against removal, unexposure, rename, or re-creation that happened while
                # this HTTP request was in flight!
                if stateItem.Generation != self.EntityGenerations.get(entityId, 0):
                    continue

                if self.InFlightStates.get(entityId) is stateItem:
                    del self.InFlightStates[entityId]

                self._EvictIfNeededLocked(self.LastReportedStates)
                self.LastReportedStates[entityId] = stateItem.Latest

                # If a newer state arrived for this entity while we were uploading, update its
                # baseline to what we just uploaded — and drop it if it bounced right back!
                newerPending = self.PendingStates.get(entityId)
                if newerPending is not None:
                    if newerPending.Latest.Signature == stateItem.Latest.Signature:
                        del self.PendingStates[entityId]
                    else:
                        newerPending.Baseline = stateItem.Latest


    # Re-merges a PendingBatch when preparation threw before upload (e.g. transient HomeContext error).
    def _RequeuePendingBatchAfterFailure(self, batch:PendingBatch, now:float) -> None:
        with self.WakeCondition:
            if batch.HasStartupSync:
                self.PendingStartupSync = True

            for lifecycleItem in batch.LifecycleItems:
                self._RestoreLifecycleLocked(lifecycleItem, now)

            for occurrenceItem in reversed(batch.OccurrenceItems):
                if (now - occurrenceItem.CreatedAt) <= self.c_OccurrenceMaxAgeSec and len(self.PendingOccurrences) < self.c_MaxPendingOccurrences:
                    self.PendingOccurrences.appendleft(occurrenceItem)

            for stateItem in batch.StateItems:
                self._RequeueStateItemLocked(stateItem, now)

            self._AdvanceTransportBackoffLocked(now)
            self.WakeCondition.notify_all()


    # Re-merges an unsent chunk back into the mailbox when the server wasn't reachable.
    # Superseded entities keep their newer state in PendingStates; expired occurrences drop cleanly.
    def _RequeuePreparedAfterTransportFailure(self, preparedEvents:List[PreparedEvent], now:float) -> None:
        batch = PendingBatch()
        for prepared in preparedEvents:
            if prepared.Kind == "startup_sync":
                batch.HasStartupSync = True
            elif prepared.Kind == "lifecycle":
                batch.LifecycleItems.append(prepared.Source)
            elif prepared.Kind == "occurrence":
                batch.OccurrenceItems.append(prepared.Source)
            elif prepared.Kind == "state":
                batch.StateItems.append(prepared.Source)
        self._RequeuePendingBatchAfterFailure(batch, now)


    def _RequeueStateItemLocked(self, stateItem:PendingStateUpdate, now:float) -> None:
        entityId = stateItem.EntityId
        if self.InFlightStates.get(entityId) is stateItem:
            del self.InFlightStates[entityId]

        # Fence against removal, unexposure, rename, or re-creation that happened while we were
        # trying to send this older update!
        if stateItem.Generation != self.EntityGenerations.get(entityId, 0):
            return

        existing = self.PendingStates.get(entityId)
        if existing is None:
            self._EvictIfNeededLocked(self.PendingStates)
            stateItem.ReadyAt = now
            self.PendingStates[entityId] = stateItem
            return

        # A newer state arrived while our upload attempt failed. Keep the newer Latest state,
        # but restore the earlier Baseline that the server never actually received!
        if existing.Latest.Signature == stateItem.Baseline.Signature:
            del self.PendingStates[entityId]
            return
        existing.Baseline = stateItem.Baseline
        existing.ReadyAt = min(existing.ReadyAt, now)


    def _AdvanceTransportBackoffLocked(self, now:float) -> None:
        self.ConsecutiveTransportFailures += 1
        exponent = min(10, self.ConsecutiveTransportFailures - 1)
        delay = min(self.c_TransportBackoffMaxSec, self.c_TransportBackoffInitialSec * (2.0 ** exponent))
        self.NextSendAllowedAt = now + delay


    def _EncodeEventBatch(self, preparedEvents:List[PreparedEvent], apiKey:str) -> Optional[Tuple[bytes, List[PreparedEvent]]]:
        def encode(chunk:List[Dict[str, Any]]) -> bytes:
            return json.dumps(
                {"PluginId": self.PluginId, "ApiKey": apiKey, "Events": chunk},
                separators=(",", ":"),
                allow_nan=False
            ).encode("utf-8")

        wireList = [item.WireEvent for item in preparedEvents]
        try:
            return encode(wireList), preparedEvents
        except (TypeError, ValueError, RecursionError):
            # Probe individual events only after encoding fails so one bad NaN/object reading
            # can't keep later valid state changes from reaching the service.
            validPrepared:List[PreparedEvent] = []
            validWire:List[Dict[str, Any]] = []
            for item in preparedEvents:
                try:
                    encode([item.WireEvent])
                except (TypeError, ValueError, RecursionError):
                    continue
                validPrepared.append(item)
                validWire.append(item.WireEvent)
            self.Logger.warning(f"Dropping {len(preparedEvents) - len(validPrepared)} assistant state events that cannot be encoded as JSON.")
            if not validWire:
                return None
            return encode(validWire), validPrepared


    def _MakeWireEvent(self, entityId:str, targets:Tuple[bool, bool], newWireState:Optional[Dict[str, Any]], oldWireState:Optional[Dict[str, Any]]) -> Dict[str, Any]:
        sendEvent:Dict[str, Any] = {
            "EntityId": entityId,
            "IsUpdateForAlexa": targets[0],
            "IsUpdateForGoogle": targets[1],
        }
        if self.HaVersion is not None:
            sendEvent["HaVersion"] = self.HaVersion
        if newWireState is not None:
            sendEvent["NewState"] = newWireState
        if oldWireState is not None:
            sendEvent["OldState"] = oldWireState
        return sendEvent


    # Builds a trimmed, immutable wire state + normalized assistant signature without mutating HA's dict.
    # Returns None if required fields (attributes / friendly_name) can't be satisfied.
    def _BuildStateSnapshot(self, entityId:str, rawState:Dict[str, Any], tempUnits:str) -> Optional[StateSnapshot]:
        rawAttrs:Optional[Dict[str, Any]] = rawState.get("attributes", None)
        if not isinstance(rawAttrs, dict):
            return None

        # Assistants require a non-empty friendly_name. Match HA's fallback behavior if it's absent.
        friendlyName = rawAttrs.get("friendly_name", None)
        if not isinstance(friendlyName, str) or len(friendlyName) == 0:
            if self.HomeContext is None:
                return None
            friendlyName = self.HomeContext.MakeFriendlyNameFromEntityId(entityId)
            if friendlyName is None or len(friendlyName) == 0:
                return None

        # Project attributes down to the exact set that Homeway.Service's HaAttributes parses.
        # Deep-copy mutable nested values so nothing outside can mutate our stored snapshot.
        filteredAttrs:Dict[str, Any] = {}
        sigItems:List[Tuple[str, Any]] = []
        for key in self.c_AssistantRelevantAttributes:
            if key in rawAttrs:
                val = rawAttrs[key]
                filteredAttrs[key] = copy.deepcopy(val)
                sigItems.append((key, self._NormalizeForComparison(val)))

        filteredAttrs["friendly_name"] = friendlyName
        if "friendly_name" not in rawAttrs or rawAttrs["friendly_name"] != friendlyName:
            sigItems = [pair for pair in sigItems if pair[0] != "friendly_name"]
            sigItems.append(("friendly_name", self._NormalizeForComparison(friendlyName)))
        sigItems.sort(key=lambda pair: pair[0])

        stateValue = rawState.get("state", None)
        wireState:Dict[str, Any] = {
            "state": stateValue,
            "attributes": filteredAttrs,
        }
        signature:Tuple[Any, ...] = (stateValue, tempUnits, tuple(sigItems))
        return StateSnapshot(wireState, signature)


    # Converts nested JSON-like values into hashable, NaN-safe, bool-vs-int-safe tuples for equality checks.
    @classmethod
    def _NormalizeForComparison(cls, value:Any) -> Any:
        if isinstance(value, bool):
            # In Python `True == 1`, so tag booleans explicitly so bool/int flips still compare accurately.
            return ("b", value)
        if isinstance(value, float):
            if math.isnan(value):
                return ("f", "nan")
            return value
        if isinstance(value, (int, str)) or value is None:
            return value
        if isinstance(value, (list, tuple)):
            return tuple(cls._NormalizeForComparison(item) for item in value)
        if isinstance(value, dict):
            normalizedItems = [(str(k), cls._NormalizeForComparison(v)) for k, v in value.items()]
            normalizedItems.sort(key=lambda pair: pair[0])
            return tuple(normalizedItems)
        return repr(value)


    # Non-blocking cache-only check used on the WS thread to quickly discard known-unexposed entities.
    def _IsKnownUnexposedInCache(self, entityId:str) -> bool:
        if self.HomeContext is None:
            return False
        fullEntityDict = self.HomeContext.GetEntityById(entityId)
        if fullEntityDict is None:
            return False
        alexa, google = self._GetAssistantTargets(self.HomeContext, fullEntityDict)
        return not (alexa or google)


    @staticmethod
    def _GetAssistantTargets(homeContext:IHomeContext, entity:Dict[str, Any]) -> Tuple[bool, bool]:
        if homeContext.IsDisabled(entity):
            return False, False
        return (
            homeContext.IsExposeToAssistant(entity, checkAlexa=True),
            homeContext.IsExposeToAssistant(entity, checkGoogle=True),
        )


    def _GetOrCreateStateLimiterLocked(self, entityId:str, now:float) -> EntityRateLimiter:
        limiter = self.EntityRateLimiters.get(entityId)
        if limiter is None:
            self._EvictIfNeededLocked(self.EntityRateLimiters)
            limiter = EntityRateLimiter(
                now,
                self.c_StateBurstCapacity,
                self.c_StateTokenRefillSec,
                self.c_StateThrottleIntervalsSec
            )
            self.EntityRateLimiters[entityId] = limiter
        return limiter


    def _ForgetEntityLocked(self, entityId:str) -> None:
        # Bump the entity's generation fence so any older in-flight HTTP upload for this entity
        # will be ignored when it finishes (whether it succeeds or fails).
        self.EntityGenerationCounter += 1
        if entityId not in self.EntityGenerations:
            self._EvictGenerationsIfNeededLocked()
        self.EntityGenerations[entityId] = self.EntityGenerationCounter

        self.PendingStates.pop(entityId, None)
        self.InFlightStates.pop(entityId, None)
        self.LastReportedStates.pop(entityId, None)
        self.EntityRateLimiters.pop(entityId, None)
        self.OccurrenceRateLimiters.pop(entityId, None)


    def _EvictGenerationsIfNeededLocked(self) -> None:
        if len(self.EntityGenerations) < self.c_MaxTrackedEntities:
            return
        for candidate in list(self.EntityGenerations.keys()):
            if len(self.EntityGenerations) < self.c_MaxTrackedEntities:
                break
            if candidate not in self.InFlightStates and candidate not in self.PendingStates:
                del self.EntityGenerations[candidate]


    def _EvictIfNeededLocked(self, table:Dict[Any, Any]) -> None:
        while len(table) >= self.c_MaxTrackedEntities:
            oldestKey = next(iter(table))
            del table[oldestKey]


    def _FireHomeContextUpdateCallback(self) -> None:
        callback = self.HomeContextCallback
        if callback is not None:
            callback()


    def _TempUnitsDetector(self) -> None:
        startup = True
        while True:
            try:
                # Run right after startup, then once an hour.
                if startup is False:
                    time.sleep(60 * 60)
                else:
                    time.sleep(2.0)
                startup = False

                configApiJson = ServerInfo.GetConfigApi(self.Logger, 30.0)
                if configApiJson is None:
                    self.Logger.warning("Get config API failed.")
                    continue

                if "unit_system" not in configApiJson:
                    self.Logger.warning("Get config API missing unit_system")
                    continue
                if "temperature" not in configApiJson["unit_system"]:
                    self.Logger.warning("Get config API missing temperature")
                    continue

                tempUnit = configApiJson["unit_system"]["temperature"]
                if tempUnit == "°F":
                    self.HaTempUnits = "F"
                elif tempUnit == "°C":
                    self.HaTempUnits = "C"
                else:
                    self.Logger.warning(f"Get config API unknown temperature unit [{tempUnit}]")
            except Exception as e:
                Sentry.OnException("_TempUnitsDetector exception", e)
