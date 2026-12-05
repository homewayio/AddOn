"""Tests for coalescing, adaptive rate limiting, lifecycle, and exposure handling in EventHandler."""

# pylint: disable=import-error,no-name-in-module,protected-access

import json
import logging
import threading
import unittest
from typing import Any, Dict, List, Optional
from unittest.mock import Mock, patch

import requests

from homeway_linuxhost.ha.eventhandler import EventHandler
from homeway_linuxhost.ha.homecontext import HomeContext
from homeway.httpsessions import HttpSessions


class AssistantStateBurstTests(unittest.TestCase):
    def setUp(self) -> None:
        with patch.object(threading.Thread, "start"):
            self.handler = EventHandler(logging.getLogger("test_assistant_state_bursts"), "plugin", None)
        self.handler.HomewayApiKey = "test-key"
        self.now = 0.0
        timer = patch("homeway_linuxhost.ha.eventhandler.time.monotonic", side_effect=lambda: self.now)
        self.clock = timer.start()
        self.addCleanup(timer.stop)

    def change(
        self,
        entity: str,
        old: Optional[str],
        new: Optional[str],
        oldName: str = "Hall",
        newName: str = "Hall",
        **attributes: Any,
    ) -> None:
        self.handler.OnEvent({"event_type": "state_changed", "data": {
            "entity_id": entity,
            "old_state": None if old is None else {"state": old, "attributes": {"friendly_name": oldName}},
            "new_state": None if new is None else {"state": new, "attributes": {"friendly_name": newName, **attributes}},
        }}, None)

    def drain_due(self) -> List[Dict[str, Any]]:
        sent: List[Dict[str, Any]] = []
        with patch.object(HttpSessions, "GetSession") as getSession:
            post = getSession.return_value.post
            post.return_value.status_code = 200
            while True:
                with self.handler.WakeCondition:
                    batch = self.handler._TakeReadyBatchLocked(self.now)
                if batch.IsEmpty():
                    break
                if self.handler._ProcessBatch(batch) == "sent":
                    payload = json.loads(post.call_args.kwargs["data"])
                    sent.extend(payload["Events"])
        return sent

    def test_coalescing_collapses_slider_burst_and_preserves_final_value(self) -> None:
        entity = "light.hall"
        # Dragging a dimmer slider emits many rapid ticks within the 250ms coalesce window.
        self.change(entity, "off", "on", brightness=10)
        for step, brightness in enumerate((40, 80, 120, 180, 220), start=1):
            self.now = step * 0.04
            self.change(entity, "on", "on", brightness=brightness)

        # Not ready yet before the 250ms window finishes.
        self.assertEqual(self.drain_due(), [])

        self.now = 0.25
        events = self.drain_due()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["OldState"]["state"], "off")
        self.assertEqual(events[0]["NewState"]["state"], "on")
        self.assertEqual(events[0]["NewState"]["attributes"]["brightness"], 220)
        self.assertEqual(self.handler.PendingStates, {})

    def test_round_trip_bounce_to_same_state_sends_nothing(self) -> None:
        entity = "binary_sensor.main_office_motion_sensor"
        # A brief off -> on -> off bounce within the coalesce window cancels out cleanly.
        self.change(entity, "off", "on")
        self.now = 0.05
        self.change(entity, "on", "off")
        self.assertNotIn(entity, self.handler.PendingStates)

        self.now = 1.0
        self.assertEqual(self.drain_due(), [])

        # Same holds after an initial reported state when throttled or coalescing.
        self.change(entity, "off", "on")
        self.now = 1.25
        self.assertEqual(len(self.drain_due()), 1)

        self.now = 1.30
        self.change(entity, "on", "off")
        self.now = 1.35
        self.change(entity, "off", "on")
        self.assertNotIn(entity, self.handler.PendingStates)

    def test_quiet_motion_sensor_stays_instant_while_flapping_sensor_escalates_and_recovers(self) -> None:
        entity = "binary_sensor.main_office_motion_sensor"
        sentEvents: List[Dict[str, Any]] = []

        # Normal quiet motion transitions spaced 20s apart never enter throttle and always fire in 250ms.
        for cycle in range(3):
            self.now = cycle * 40.0
            self.change(entity, "off", "on")
            self.now += 0.25
            sentEvents.extend(self.drain_due())
            self.now = cycle * 40.0 + 20.0
            self.change(entity, "on", "off")
            self.now += 0.25
            sentEvents.extend(self.drain_due())
        self.assertEqual(len(sentEvents), 6)
        self.assertEqual(self.handler.EntityRateLimiters[entity].ThrottleLevel, 0)

        # Rapid 86ms alternating storm (173 updates ending ON) collapses almost completely via
        # the 250ms coalesce window + A -> B -> A cancellation, preserving the final ON state.
        base = 200.0
        fastStormEvents: List[Dict[str, Any]] = []
        state = "off"
        for i in range(173):
            self.now = base + (i * 0.086)
            nextState = "on" if state == "off" else "off"
            self.change(entity, state, nextState)
            state = nextState
            fastStormEvents.extend(self.drain_due())
        self.assertEqual(state, "on")
        self.now = base + 20.0
        fastStormEvents.extend(self.drain_due())
        self.assertEqual(len(fastStormEvents), 1)
        self.assertEqual(fastStormEvents[-1]["NewState"]["state"], "on")

        # Sustained slower chatter (one change per second, slower than 250ms coalesce) drains the
        # burst tokens and escalates 15s -> 30s -> 60s while continuously hammering.
        chatterBase = 300.0
        sendTimes: List[float] = []
        sendValues: List[int] = []
        for second in range(1, 220):
            self.now = chatterBase + second
            self.change("climate.hall", str(second - 1), str(second))
            self.now += 0.25
            flushed = self.drain_due()
            for item in flushed:
                sendTimes.append(self.now)
                sendValues.append(int(item["NewState"]["state"]))

        # First 4 go immediately, then 15s, 30s, 60s, 60s...
        self.assertEqual(sendValues[:4], [1, 2, 3, 4])
        self.assertEqual(self.handler.EntityRateLimiters["climate.hall"].ThrottleLevel, 3)
        self.assertGreaterEqual(sendTimes[4] - sendTimes[3], 15.0)
        self.assertGreaterEqual(sendTimes[5] - sendTimes[4], 30.0)
        self.assertGreaterEqual(sendTimes[6] - sendTimes[5], 60.0)
        self.assertGreaterEqual(sendTimes[7] - sendTimes[6], 60.0)

        # Final settled state is delivered after chatter stops.
        self.now = chatterBase + 300.0
        finalFlushed = self.drain_due()
        self.assertEqual(len(finalFlushed), 1)
        self.assertEqual(finalFlushed[0]["NewState"]["state"], "219")

        # Once quiet for cooldown + 60s reset window, the entity returns to full instant responsiveness.
        limiter = self.handler.EntityRateLimiters["climate.hall"]
        self.now = limiter.NextAllowedAt + self.handler.c_StateThrottleResetQuietSec + 1.0
        self.change("climate.hall", "219", "220")
        self.now += self.handler.c_StateCoalesceDelaySec
        recovered = self.drain_due()
        self.assertEqual(len(recovered), 1)
        self.assertEqual(recovered[0]["NewState"]["state"], "220")
        self.assertEqual(self.handler.EntityRateLimiters["climate.hall"].ThrottleLevel, 0)

    def test_in_flight_bounce_back_drops_pending_update_on_commit(self) -> None:
        entity = "light.hall"
        self.change(entity, "off", "on")
        self.now = 0.25
        with self.handler.WakeCondition:
            batch = self.handler._TakeReadyBatchLocked(self.now)

        def post(*_: Any, **__: Any) -> Mock:
            # While the POST for "on" is in flight, HA flips off and right back on.
            self.now = 0.30
            self.change(entity, "on", "off")
            self.now = 0.35
            self.change(entity, "off", "on")
            return Mock(status_code=200)

        with patch.object(HttpSessions, "GetSession") as getSession:
            getSession.return_value.post.side_effect = post
            self.assertEqual(self.handler._ProcessBatch(batch), "sent")

        # Committing "on" recognizes the in-flight bounce ended on "on" and clears PendingStates.
        self.assertNotIn(entity, self.handler.PendingStates)

    def test_in_flight_reversal_is_preserved_after_success(self) -> None:
        entity = "light.hall"
        # First commit "off" so LastReportedStates has "off".
        self.change(entity, "on", "off")
        self.now = 0.25
        self.assertEqual(len(self.drain_due()), 1)

        # Now turn "on" and put off -> on in flight.
        self.now = 1.0
        self.change(entity, "off", "on")
        self.now = 1.25
        with self.handler.WakeCondition:
            batch = self.handler._TakeReadyBatchLocked(self.now)

        def post(*_: Any, **__: Any) -> Mock:
            # While "on" is still in flight, the light reverses back to "off".
            self.now = 1.30
            self.change(entity, "on", "off")
            return Mock(status_code=200)

        with patch.object(HttpSessions, "GetSession") as getSession:
            getSession.return_value.post.side_effect = post
            self.assertEqual(self.handler._ProcessBatch(batch), "sent")

        # The reversal back to "off" must survive the 200 OK for "on" and flush next.
        self.assertIn(entity, self.handler.PendingStates)
        self.now = 2.0
        followUp = self.drain_due()
        self.assertEqual(len(followUp), 1)
        self.assertEqual(followUp[0]["OldState"]["state"], "on")
        self.assertEqual(followUp[0]["NewState"]["state"], "off")

    def test_in_flight_work_is_fenced_across_removal_and_recreation(self) -> None:
        entity = "light.hall"
        # Case 1: in-flight 200 OK after removal and re-creation must not clobber the new entity.
        self.change(entity, "off", "on")
        self.now = 0.25
        with self.handler.WakeCondition:
            batch = self.handler._TakeReadyBatchLocked(self.now)

        def post_ok_after_recreate(*_: Any, **__: Any) -> Mock:
            self.now = 0.30
            self.change(entity, "on", None)
            self.change(entity, None, "off")
            self.change(entity, "off", "on")
            return Mock(status_code=200)

        with patch.object(HttpSessions, "GetSession") as getSession:
            getSession.return_value.post.side_effect = post_ok_after_recreate
            self.assertEqual(self.handler._ProcessBatch(batch), "sent")

        self.assertNotIn(entity, self.handler.LastReportedStates)
        self.assertIn(entity, self.handler.PendingStates)

        # Case 2: in-flight ConnectionError after removal must not resurrect pre-removal state.
        entity2 = "light.den"
        self.now = 1.0
        self.change(entity2, "off", "on")
        self.now = 1.25
        with self.handler.WakeCondition:
            batch2 = self.handler._TakeReadyBatchLocked(self.now)

        def post_fail_after_remove(*_: Any, **__: Any) -> Mock:
            self.now = 1.30
            self.change(entity2, "on", None)
            raise requests.exceptions.ConnectionError("offline")

        with patch.object(HttpSessions, "GetSession") as getSession:
            getSession.return_value.post.side_effect = post_fail_after_remove
            self.assertEqual(self.handler._ProcessBatch(batch2), "requeued")

        self.assertNotIn(entity2, self.handler.PendingStates)
        self.assertNotIn(entity2, self.handler.InFlightStates)

    def test_lifecycle_events_bypass_state_throttle_and_clear_pending_state(self) -> None:
        for entity, old, new, name in (
            ("light.add", None, "off", "Hall"),
            ("light.remove", "on", None, "Hall"),
            ("light.rename", "on", "on", "Entry"),
        ):
            with self.subTest(entity=entity):
                self.change(entity, "off", "on")
                self.assertIn(entity, self.handler.PendingStates)
                self.change(entity, old, new, newName=name)
                self.assertNotIn(entity, self.handler.PendingStates)
                self.assertIn((entity, "both"), self.handler.PendingLifecycle)

        self.now = 1.0
        events = self.drain_due()
        self.assertEqual([e["EntityId"] for e in events], ["light.add", "light.remove", "light.rename"])

    def test_exposure_removal_clears_pending_even_if_state_query_fails(self) -> None:
        entity = "light.hall"
        self.change(entity, "off", "on")
        self.assertIn(entity, self.handler.PendingStates)

        context = Mock()
        context.GetEntityById.return_value = {"exposed": False}
        context.IsDisabled.return_value = False
        context.MakeFriendlyNameFromEntityId.return_value = "hall"
        def is_exposed(obj: Dict[str, Any], **_: bool) -> bool:
            return bool(obj.get("exposed", False))
        context.IsExposeToAssistant.side_effect = is_exposed
        self.handler.SetHomeContext(context)

        websocket = Mock()
        websocket.SendAndReceiveMsg.return_value = None
        self.handler.RegisterHomeAssistantWebsocketCon(websocket)

        self.handler.OnEvent({"event_type": "entity_registry_updated", "data": {
            "entity_id": entity, "changes": {"options": {}, "exposed": True},
        }}, None)

        self.handler._ProcessRegistryUpdates(dict(self.handler.PendingRegistryUpdates))

        # Pending ordinary state is gone, AND removals still queue without depending on get_states!
        self.assertNotIn(entity, self.handler.PendingStates)
        websocket.SendAndReceiveMsg.assert_not_called()
        self.now = 1.0
        events = self.drain_due()
        self.assertEqual(len(events), 2)
        self.assertTrue(all("NewState" not in e and e["EntityId"] == entity for e in events))

    def test_rename_does_not_erase_pending_exposure_removal(self) -> None:
        entity = "light.hall"
        context = HomeContext(self.handler.Logger, Mock(), self.handler)
        self.handler.SetHomeContextCallback(Mock())
        exposed = {"should_expose": True}
        both = {"options": {"cloud.alexa": exposed, "cloud.google_assistant": exposed}}
        context.FullEntityMap = {entity: both}

        # Unexpose from Alexa while keeping Google exposed.
        self.handler.OnEvent({"event_type": "entity_registry_updated", "data": {"entity_id": entity, "changes": both}}, None)
        context.FullEntityMap = {entity: {"options": {"cloud.google_assistant": exposed}}}
        self.handler.RegisterHomeAssistantWebsocketCon(Mock())
        with patch.object(context.CacheUpdatedEvent, "wait", return_value=True):
            self.handler._ProcessRegistryUpdates(dict(self.handler.PendingRegistryUpdates))

        # Before the Alexa removal uploads, HA emits a friendly_name rename.
        self.change(entity, "on", "on", oldName="Hall", newName="Front Hall")

        self.now = 1.0
        events = self.drain_due()
        self.assertEqual(len(events), 2)
        alexaRemoval = [e for e in events if e["IsUpdateForAlexa"]]
        googleRename = [e for e in events if e["IsUpdateForGoogle"]]
        self.assertEqual(len(alexaRemoval), 1)
        self.assertNotIn("NewState", alexaRemoval[0])
        self.assertFalse(alexaRemoval[0]["IsUpdateForGoogle"])
        self.assertEqual(len(googleRename), 1)
        self.assertEqual(googleRename[0]["NewState"]["attributes"]["friendly_name"], "Front Hall")
        self.assertFalse(googleRename[0]["IsUpdateForAlexa"])

    def test_partial_exposure_change_routes_only_to_remaining_assistant(self) -> None:
        entity = "light.hall"
        context = HomeContext(self.handler.Logger, Mock(), self.handler)
        self.handler.SetHomeContextCallback(Mock())
        exposed = {"should_expose": True}
        both = {"options": {"cloud.alexa": exposed, "cloud.google_assistant": exposed}}
        context.FullEntityMap = {entity: both}

        # Queue a pending state update while exposed to both assistants.
        self.change(entity, "off", "on", brightness=33)
        self.handler.OnEvent({"event_type": "entity_registry_updated", "data": {"entity_id": entity, "changes": both}}, None)

        # User unexposes the light from Alexa only; Google remains exposed.
        context.FullEntityMap = {entity: {"options": {"cloud.google_assistant": exposed}}}

        websocket = Mock()
        self.handler.RegisterHomeAssistantWebsocketCon(websocket)
        with patch.object(context.CacheUpdatedEvent, "wait", return_value=True):
            self.handler._ProcessRegistryUpdates(dict(self.handler.PendingRegistryUpdates))

        # Pure removal doesn't need a get_states round-trip, and subsequent updates still coalesce for Google.
        websocket.SendAndReceiveMsg.assert_not_called()
        self.change(entity, "on", "on", brightness=94)

        self.now = 1.0
        events = self.drain_due()
        # Lifecycle removal goes first (Alexa only), followed by the latest state update (Google only).
        self.assertEqual(len(events), 2)
        removal = events[0]
        stateUpdate = events[1]
        self.assertNotIn("NewState", removal)
        self.assertEqual((removal["IsUpdateForAlexa"], removal["IsUpdateForGoogle"]), (True, False))
        self.assertEqual(stateUpdate["NewState"]["attributes"]["brightness"], 94)
        self.assertEqual((stateUpdate["IsUpdateForAlexa"], stateUpdate["IsUpdateForGoogle"]), (False, True))

    def test_rapid_exposure_flip_flop_cancels_out(self) -> None:
        entity = "light.hall"
        context = HomeContext(self.handler.Logger, Mock(), self.handler)
        self.handler.SetHomeContextCallback(Mock())
        exposed = {"should_expose": True}
        unexposed: Dict[str, Any] = {"options": {}}
        alexaExposed = {"options": {"cloud.alexa": exposed}}
        context.FullEntityMap = {entity: unexposed}

        # User toggles Alexa exposure on then immediately back off before the debounce fires.
        self.handler.OnEvent({"event_type": "entity_registry_updated", "data": {"entity_id": entity, "changes": unexposed}}, None)
        self.handler.OnEvent({"event_type": "entity_registry_updated", "data": {"entity_id": entity, "changes": alexaExposed}}, None)

        websocket = Mock()
        self.handler.RegisterHomeAssistantWebsocketCon(websocket)
        with patch.object(context.CacheUpdatedEvent, "wait", return_value=True):
            self.handler._ProcessRegistryUpdates(dict(self.handler.PendingRegistryUpdates))

        # Earliest old state (unexposed) matches final state (unexposed), so get_states isn't even called.
        websocket.SendAndReceiveMsg.assert_not_called()
        self.assertEqual(self.handler.PendingLifecycle, {})

    def test_occurrences_pass_through_with_runaway_cap_and_ignored_domain_lifecycle(self) -> None:
        occurrences = ("event.doorbell", "button.reset", "input_button.action")
        for entity in occurrences:
            for occurrence in range(10):
                self.change(entity, str(occurrence), str(occurrence + 1))
        # An 11th instantaneous trigger on a runaway event.* entity is capped by the safety limiter.
        self.change("event.doorbell", "10", "11")

        # Ignored domains drop ordinary state changes, but still forward lifecycle renames.
        for entity in ("person.quinn", "zone.home", "device_tracker.phone"):
            self.change(entity, "A", "B")
            self.change(entity, "A", "B", newName="New name")

        self.now = 1.0
        events = self.drain_due()
        expected = ["person.quinn", "zone.home", "device_tracker.phone"] + [entity for entity in occurrences for _ in range(10)]
        self.assertEqual([e["EntityId"] for e in events], expected)
        self.assertEqual(len(self.handler.PendingStates), 0)

    def test_doorbell_ignores_attribute_only_changes_and_splits_same_entity_presses(self) -> None:
        # Icon/attribute-only update with the exact same timestamp must NOT invent a second ring.
        self.handler.OnEvent({"event_type": "state_changed", "data": {
            "entity_id": "event.doorbell",
            "old_state": {"state": "2026-12-05T01:00:00Z", "attributes": {"friendly_name": "Doorbell", "icon": "mdi:a"}},
            "new_state": {"state": "2026-12-05T01:00:00Z", "attributes": {"friendly_name": "Doorbell", "icon": "mdi:b"}},
        }}, None)
        self.assertEqual(len(self.handler.PendingOccurrences), 0)

        # Two genuine presses of the same doorbell must go in separate batches so Google Home doesn't dedup them,
        # while two different occurrence entities can still share a batch.
        self.change("event.doorbell", "2026-12-05T01:00:00Z", "2026-12-05T01:00:01Z")
        self.change("event.doorbell", "2026-12-05T01:00:01Z", "2026-12-05T01:00:02Z")
        self.change("button.gate", "t0", "t1")

        with self.handler.WakeCondition:
            batch1 = self.handler._TakeReadyBatchLocked(self.now)
            batch2 = self.handler._TakeReadyBatchLocked(self.now)

        self.assertEqual([item.EntityId for item in batch1.OccurrenceItems], ["event.doorbell"])
        self.assertEqual([item.EntityId for item in batch2.OccurrenceItems], ["event.doorbell", "button.gate"])

    def test_pending_maps_are_bounded_by_max_tracked_entities(self) -> None:
        self.handler.c_MaxTrackedEntities = 3
        for idx in range(11):
            self.change(f"light.s{idx}", "off", "on")
            self.change(f"light.l{idx}", None, "on")
            self.handler.OnEvent({"event_type": "entity_registry_updated", "data": {
                "entity_id": f"light.r{idx}", "changes": {"options": {}},
            }}, None)

        self.assertLessEqual(len(self.handler.PendingStates), 3)
        self.assertLessEqual(len(self.handler.PendingLifecycle), 3)
        self.assertLessEqual(len(self.handler.PendingRegistryUpdates), 3)

    def test_lifecycle_add_remove_survives_long_outage_and_exposure_add_retries_get_states(self) -> None:
        # A device removal queued during an hour-long outage must NOT be pruned.
        self.change("light.old", "on", None)
        self.now = 3600.0
        with self.handler.WakeCondition:
            self.handler._PruneExpiredItemsLocked(self.now)
        events = self.drain_due()
        self.assertEqual([e["EntityId"] for e in events], ["light.old"])

        # Exposure addition retries get_states once if HA was momentarily busy.
        entity = "light.newly_exposed"
        context = HomeContext(self.handler.Logger, Mock(), self.handler)
        self.handler.SetHomeContextCallback(Mock())
        exposed = {"should_expose": True}
        context.FullEntityMap = {entity: {"options": {"cloud.alexa": exposed}}}
        self.handler.OnEvent({"event_type": "entity_registry_updated", "data": {
            "entity_id": entity, "changes": {"options": {}},
        }}, None)

        websocket = Mock()
        websocket.SendAndReceiveMsg.side_effect = [
            None,
            {"success": True, "result": [{"entity_id": entity, "state": "off", "attributes": {"friendly_name": "Desk"}}]},
        ]
        self.handler.RegisterHomeAssistantWebsocketCon(websocket)
        with patch.object(context.CacheUpdatedEvent, "wait", return_value=True), patch("homeway_linuxhost.ha.eventhandler.time.sleep"):
            self.handler._ProcessRegistryUpdates(dict(self.handler.PendingRegistryUpdates))

        self.assertEqual(websocket.SendAndReceiveMsg.call_count, 2)
        added = self.drain_due()
        self.assertEqual(len(added), 1)
        self.assertEqual(added[0]["EntityId"], entity)
        self.assertTrue(added[0]["IsUpdateForAlexa"])
        self.assertFalse(added[0]["IsUpdateForGoogle"])
        self.assertNotIn("OldState", added[0])

    def test_startup_sync_fires_once_with_top_priority_and_temp_unit_change_propagates(self) -> None:
        with patch.object(threading.Thread, "start"):
            fresh = EventHandler(logging.getLogger("test_startup_sync"), "plugin", None)
        fresh.OnEvent({"event_type": "state_changed", "data": {
            "entity_id": "climate.hall",
            "old_state": {"state": "heat", "attributes": {"friendly_name": "Hall", "temperature": 20}},
            "new_state": {"state": "heat", "attributes": {"friendly_name": "Hall", "temperature": 21}},
        }}, "2026.9.2")
        fresh.SetHomewayApiKey("first-key")
        fresh.SetHomewayApiKey("second-key")

        self.now = 1.0
        with patch.object(HttpSessions, "GetSession") as getSession:
            post = getSession.return_value.post
            post.return_value.status_code = 200
            with fresh.WakeCondition:
                batch = fresh._TakeReadyBatchLocked(self.now)
            self.assertEqual(fresh._ProcessBatch(batch), "sent")
            events = json.loads(post.call_args.kwargs["data"])["Events"]
            self.assertEqual([e["EntityId"] for e in events], ["startup_sync", "climate.hall"])
            self.assertEqual(events[1]["NewState"]["HwTempUnits"], "C")

            # Switching HA temp units to F and receiving a new reading sends OldState=C -> NewState=F.
            fresh.HaTempUnits = "F"
            fresh.OnEvent({"event_type": "state_changed", "data": {
                "entity_id": "climate.hall",
                "old_state": {"state": "heat", "attributes": {"friendly_name": "Hall", "temperature": 21}},
                "new_state": {"state": "heat", "attributes": {"friendly_name": "Hall", "temperature": 70}},
            }}, "2026.9.2")
            self.now = 2.0
            with fresh.WakeCondition:
                nextBatch = fresh._TakeReadyBatchLocked(self.now)
            self.assertEqual(fresh._ProcessBatch(nextBatch), "sent")
            nextEvents = json.loads(post.call_args.kwargs["data"])["Events"]
            self.assertEqual(nextEvents[0]["OldState"]["HwTempUnits"], "C")
            self.assertEqual(nextEvents[0]["NewState"]["HwTempUnits"], "F")


if __name__ == "__main__":
    unittest.main()
