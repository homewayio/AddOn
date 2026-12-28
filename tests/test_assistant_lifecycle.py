"""Exercise HA registry changes, independent upload retries and restart reconciliation."""

# pylint: disable=import-error,no-name-in-module,protected-access

import json
import logging
from pathlib import Path
import tempfile
import threading
import time
import unittest
from typing import Any, Dict
from unittest.mock import Mock, patch

import requests

from homeway_linuxhost.ha.eventhandler import EventHandler, PendingBatch
from homeway_linuxhost.ha.homecontext import HomeContext, HomeContextQueryResult
from homeway.compression import Compression
from homeway.httpsessions import HttpSessions


class AssistantLifecycleTests(unittest.TestCase):
    entity = "script.old"
    state:Dict[str, Any] = {"state": "on", "attributes": {"friendly_name": "Original"}}
    exposed = {"options": {"cloud.alexa": {"should_expose": True}}}

    def setUp(self) -> None:
        self.storage = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.addCleanup(self.storage.cleanup)
        self.start()
        session = patch.object(HttpSessions, "GetSession")
        self.post = session.start().return_value.post
        self.addCleanup(session.stop)
        self.post.return_value.status_code = 200

    def start(self, plugin:str="plugin") -> None:
        with patch.object(threading.Thread, "start"):
            self.handler = EventHandler(logging.getLogger("test_device_reports"), plugin, None, self.storage.name)
        self.handler.HomewayApiKey = "private-token"
        self.websocket = Mock()
        self.handler.RegisterHomeAssistantWebsocketCon(self.websocket)
        self.context = HomeContext(self.handler.Logger, self.websocket, self.handler)
        self.addCleanup(self.context.RegistryPool.shutdown)
        self.handler.SetHomeContextCallback(Mock())

    def registry(self, **data:Any) -> None:
        self.handler.OnEvent({"event_type": "entity_registry_updated", "data": {"entity_id": self.entity, **data}}, None)

    def take(self, delay:float=1.0) -> PendingBatch:
        with self.handler.WakeCondition:
            return self.handler._TakeReadyBatchLocked(time.monotonic() + delay)

    def sent(self) -> Dict[str, Any]:
        return json.loads(self.post.call_args.kwargs["data"])["Events"][0]

    def test_registry_only_rename_adds_only_exposed_replacement(self) -> None:
        self.registry(action="update", entity_id="script.new", old_entity_id=self.entity)
        self.context.FullEntityMap = {"script.new": self.exposed}
        self.websocket.SendAndReceiveMsg.return_value = {"success": True, "result": [{"entity_id": "script.new", **self.state}]}
        with patch.object(self.context.CacheUpdatedEvent, "wait", return_value=True):
            self.handler._ProcessRegistryUpdates(self.handler.PendingRegistryUpdates)
        self.assertEqual(set(self.handler.PendingLifecycle), {(self.entity, "both"), ("script.new", "alexa")})
        for _ in range(2):
            self.assertEqual(self.handler._ProcessBatch(self.take()), "sent")
            event = self.sent()
            self.assertEqual("NewState" in event, event["EntityId"] == "script.new")
            self.assertEqual(event["IsUpdateForGoogle"], event["EntityId"] == self.entity)
        self.registry(action="update", entity_id="script.hidden", old_entity_id="script.new")
        self.context.FullEntityMap = {"script.hidden": {"options": {}}}
        with patch.object(self.context.CacheUpdatedEvent, "wait", return_value=True):
            self.handler._ProcessRegistryUpdates({"script.hidden": {"options": {}}})
        self.assertEqual(set(self.handler.PendingLifecycle), {("script.new", "both")})

    def test_state_and_registry_removal_merge_and_exclude_doorbells(self) -> None:
        self.registry(action="remove")
        self.handler._HandleLifecycleStateChange(self.entity, None, self.state, time.monotonic())
        self.handler._HandleOccurrenceStateChange("event.bell", self.state, {**self.state, "state": "off"}, time.monotonic())
        batch = self.take()
        self.assertEqual(len(batch.LifecycleItems), 1)
        self.assertFalse(batch.OccurrenceItems)
        self.post.return_value.status_code = 503
        self.assertEqual(self.handler._ProcessBatch(batch), "requeued")
        following = self.take(0.0)
        self.assertEqual(len(following.OccurrenceItems), 1)
        self.assertFalse(following.LifecycleItems)

    def test_server_outage_and_timeouts_retain_delete_without_blocking_sender(self) -> None:
        self.registry(action="remove")
        self.post.side_effect = [Mock(status_code=503)] * 7 + [requests.ReadTimeout()] * 3 + [Mock(status_code=200)]
        with patch("time.sleep", side_effect=AssertionError("blocked the sender")), patch.object(self.handler.Logger, "info") as recovered:
            for _ in range(10):
                self.assertEqual(self.handler._ProcessBatch(self.take(301)), "requeued")
                self.assertTrue(self.take(0).IsEmpty())
            self.assertEqual(self.handler._ProcessBatch(self.take(301)), "sent")
        self.assertTrue(any("recovered" in call.args[0] for call in recovered.call_args_list))
        self.assertFalse(self.handler.PendingLifecycle)
        self.assertFalse(self.handler.AlexaSync.Pending)

    def test_recreation_supersedes_delayed_and_inflight_deletion(self) -> None:
        self.registry(action="remove")
        self.post.return_value.status_code = 503
        self.assertEqual(self.handler._ProcessBatch(self.take()), "requeued")
        self.handler._HandleLifecycleStateChange(self.entity, self.state, None, time.monotonic())
        self.assertIsNotNone(self.take().LifecycleItems[0].NewWireState)
        self.registry(action="remove")
        old = self.take()
        self.handler._HandleLifecycleStateChange(self.entity, self.state, None, time.monotonic())
        self.assertEqual(self.handler._ProcessBatch(old), "requeued")
        self.assertIsNotNone(self.take().LifecycleItems[0].NewWireState)
        self.assertTrue(self.take(301).IsEmpty())

    def test_restart_restores_only_confirmed_delete_and_forgets_after_ack(self) -> None:
        self.registry(action="remove")
        self.post.return_value.status_code = 503
        self.assertEqual(self.handler._ProcessBatch(self.take()), "requeued")
        saved = Path(self.storage.name, "alexa-endpoints.json").read_text(encoding="utf-8")
        self.assertNotIn("private-token", saved)
        self.assertNotIn("Original", saved)
        self.start()
        self.websocket.SendAndReceiveMsg.side_effect = [
            {"success": True, "result": {self.entity: None}}, {"success": True, "result": []}]
        self.handler.ReconcileAlexa([], self.handler.LifecycleVersion)
        self.post.return_value.status_code = 200
        self.assertEqual(self.handler._ProcessBatch(self.take()), "sent")
        self.assertNotIn("NewState", self.sent())
        self.assertFalse(self.sent()["IsUpdateForGoogle"])
        self.start()
        self.handler.ReconcileAlexa([], self.handler.LifecycleVersion)
        self.websocket.SendAndReceiveMsg.assert_not_called()

    def test_partial_registry_and_failure_never_prove_a_deletion(self) -> None:
        self.handler.ReconcileAlexa([{"entity_id": self.entity, **self.exposed}], self.handler.LifecycleVersion)
        self.start()
        for replies in ([None], [{"success": True, "result": {}}],
                        [{"success": True, "result": {self.entity: None}}, {"success": False}],
                        [{"success": True, "result": {self.entity: None}}, {"success": True, "result": [{"entity_id": self.entity}]}]):
            self.websocket.SendAndReceiveMsg.side_effect = replies
            self.handler.ReconcileAlexa([], self.handler.LifecycleVersion)
            self.assertFalse(self.handler.PendingLifecycle)
        self.start("another-plugin")
        self.handler.ReconcileAlexa([], self.handler.LifecycleVersion)
        self.websocket.SendAndReceiveMsg.assert_not_called()

    def test_restart_rebuilds_interrupted_update_from_live_state(self) -> None:
        self.handler.AlexaSync.MarkPending([self.entity])
        self.start()
        record = {"entity_id": self.entity, **self.exposed}
        self.context.FullEntityMap = {self.entity: record}
        self.websocket.SendAndReceiveMsg.side_effect = [
            {"success": True, "result": {self.entity: record}},
            {"success": True, "result": [{"entity_id": self.entity, **self.state}]}]
        self.handler.ReconcileAlexa([record], self.handler.LifecycleVersion)
        self.assertEqual(self.handler._ProcessBatch(self.take()), "sent")
        self.assertIn("NewState", self.sent())

    def test_deletion_during_exposure_lookup_supersedes_old_add(self) -> None:
        self.context.FullEntityMap = {self.entity: self.exposed}

        def get_states(_request:Dict[str, Any]) -> Dict[str, Any]:
            self.registry(action="remove")
            return {"success": True, "result": [{"entity_id": self.entity, **self.state}]}

        self.websocket.SendAndReceiveMsg.side_effect = get_states
        with patch.object(self.context.CacheUpdatedEvent, "wait", return_value=True):
            self.handler._ProcessRegistryUpdates({self.entity: {"options": {}}})
        self.assertEqual(set(self.handler.PendingLifecycle), {(self.entity, "both")})
        self.assertIsNone(self.take().LifecycleItems[0].NewWireState)

    def test_failed_google_add_cannot_be_retried_to_alexa(self) -> None:
        self.context.FullEntityMap = {self.entity: {"options": {"cloud.google_assistant": {"should_expose": True}}}}
        self.handler._HandleLifecycleStateChange(self.entity, self.state, None, time.monotonic())

        def post(*_args:Any, **_kwargs:Any) -> Mock:
            self.context.FullEntityMap = {self.entity: {"options": {}}}
            self.handler._QueueExposureLifecycleEvent(self.entity, "google", False, self.state)
            return Mock(status_code=503)

        self.post.side_effect = post
        self.assertEqual(self.handler._ProcessBatch(self.take()), "requeued")
        self.assertFalse(self.sent()["IsUpdateForAlexa"])
        self.assertEqual(set(self.handler.PendingLifecycle), {(self.entity, "google")})
        self.assertIsNone(self.take(301).LifecycleItems[0].NewWireState)

    def test_google_only_rename_preserves_inflight_alexa_removal(self) -> None:
        self.context.FullEntityMap = {self.entity: {"options": {"cloud.google_assistant": {"should_expose": True}}}}
        self.handler._QueueExposureLifecycleEvent(self.entity, "alexa", False, self.state)
        deletion = self.take()
        self.handler._HandleLifecycleStateChange(self.entity, self.state, {"attributes": {"friendly_name": "Before"}}, time.monotonic())
        self.post.return_value.status_code = 503
        self.assertEqual(self.handler._ProcessBatch(deletion), "requeued")
        self.assertEqual(set(self.handler.PendingLifecycle), {(self.entity, "both"), (self.entity, "alexa")})

    def test_cold_recreation_recovers_superseded_alexa_delete_without_restart(self) -> None:
        self.registry(action="remove")
        self.post.return_value.status_code = 503
        self.assertEqual(self.handler._ProcessBatch(self.take()), "requeued")
        # A live retry must keep its existing backoff and avoid further HA queries.
        self.handler.ReconcileAlexa([], self.handler.LifecycleVersion)
        self.websocket.SendAndReceiveMsg.assert_not_called()

        self.context.FullEntityMap = {}
        self.handler._HandleLifecycleStateChange(self.entity, self.state, None, time.monotonic())
        record = {"entity_id": self.entity, "options": {"cloud.google_assistant": {"should_expose": True}}}
        self.context.FullEntityMap = {self.entity: record}
        refreshed = Mock()
        self.handler.SetHomeContextCallback(refreshed)
        self.post.return_value.status_code = 200
        self.assertEqual(self.handler._ProcessBatch(self.take()), "sent")
        self.assertFalse(self.sent()["IsUpdateForAlexa"])
        self.assertTrue(self.sent()["IsUpdateForGoogle"])
        refreshed.assert_called_once_with()

        self.websocket.SendAndReceiveMsg.side_effect = [
            {"success": True, "result": {self.entity: record}},
            {"success": True, "result": [{"entity_id": self.entity, **self.state}]}]
        self.handler.ReconcileAlexa([record], self.handler.LifecycleVersion)
        self.assertEqual(self.handler._ProcessBatch(self.take()), "sent")
        self.assertNotIn("NewState", self.sent())
        self.assertTrue(self.sent()["IsUpdateForAlexa"])
        self.assertFalse(self.sent()["IsUpdateForGoogle"])
        self.assertFalse(self.handler.AlexaSync.Pending)
        self.assertTrue(self.take(301).IsEmpty())
        refreshed.assert_called_once_with()

    def test_long_entity_ids_keep_distinct_assistant_routes(self) -> None:
        prefix = "light." + "a" * (HomeContext.MaxStringLength - len("light."))
        alexa, google = prefix + "_one", prefix + "_two"
        registry = HomeContextQueryResult()
        registry.Devices = registry.Areas = registry.Floors = registry.Labels = {"success": True, "result": []}
        registry.Entities = {"success": True, "result": [
            {"id": "first", "entity_id": alexa, **self.exposed},
            {"id": "second", "entity_id": google, "options": {"cloud.google_assistant": {"should_expose": True}}}]}
        with patch.object(Compression, "Get"):
            self.assertEqual(self.context._HandleAllObjectsResult(registry), (2, 0))
        for entityId, targets in ((alexa, (True, False)), (google, (False, True))):
            self.assertEqual(self.handler._ResolveAssistantTargets(entityId, True)[0], targets)
            self.handler._HandleLifecycleStateChange(entityId, self.state, None, time.monotonic())
            self.assertEqual(self.handler._ProcessBatch(self.take()), "sent")
            event = self.sent()
            self.assertEqual(event["EntityId"], entityId)
            self.assertEqual((event["IsUpdateForAlexa"], event["IsUpdateForGoogle"]), targets)

    def test_google_sync_is_not_replayed_after_alexa_only_failure(self) -> None:
        self.registry(action="remove")
        self.post.side_effect = [Mock(status_code=503, headers={"X-Homeway-Retry-Assistant": "alexa"}), Mock(status_code=200)]
        self.assertEqual(self.handler._ProcessBatch(self.take()), "requeued")
        self.assertTrue(self.sent()["IsUpdateForGoogle"])
        self.assertEqual(self.handler._ProcessBatch(self.take(301)), "sent")
        self.assertFalse(self.sent()["IsUpdateForGoogle"])
        self.assertTrue(self.sent()["IsUpdateForAlexa"])

    def test_new_exposure_while_offline_is_sent_after_restart(self) -> None:
        self.handler.ReconcileAlexa([], self.handler.LifecycleVersion)
        self.start()
        record = {"entity_id": self.entity, **self.exposed}
        self.context.FullEntityMap = {self.entity: record}
        self.websocket.SendAndReceiveMsg.side_effect = [
            {"success": True, "result": {self.entity: record}},
            {"success": True, "result": [{"entity_id": self.entity, **self.state}]}]
        self.handler.ReconcileAlexa([record], self.handler.LifecycleVersion)
        self.assertNotIn(self.entity, self.handler.AlexaSync.Known)
        self.assertEqual(self.handler._ProcessBatch(self.take()), "sent")
        self.assertIn(self.entity, self.handler.AlexaSync.Known)

    def test_permanent_rejection_stops_retry(self) -> None:
        self.registry(action="remove")
        self.post.return_value.status_code = 422
        self.assertEqual(self.handler._ProcessBatch(self.take()), "dropped")
        self.assertFalse(self.handler.AlexaSync.Pending)
        self.assertTrue(self.take(301).IsEmpty())

    def test_journal_only_acknowledges_serialized_updates(self) -> None:
        self.context.FullEntityMap = {self.entity: self.exposed, "light.invalid": self.exposed}
        self.handler._QueueExposureLifecycleEvent(self.entity, "alexa", True, self.state)
        self.handler._QueueExposureLifecycleEvent("light.invalid", "alexa", True, {"state": float("nan")})
        self.assertEqual(self.handler._ProcessBatch(self.take()), "sent")
        self.assertEqual(self.handler.AlexaSync.Known, {self.entity})
        self.assertFalse(self.handler.AlexaSync.Pending)

    def test_registry_workers_and_unicode_limits(self) -> None:
        self.websocket.SendMsg.return_value = {"success": True, "result": []}
        for _ in range(3):
            self.assertIsNotNone(self.context._QueryAllObjects())
        self.assertEqual(self.websocket.SendMsg.call_count, 15)
        self.assertIsNone(self.context._GetResultsFromHaMsg("entity", {"success": True, "result": [1]}))
        for value in ("", "a", "\U0001f31e" * 200, "e\u0301" * 100):
            self.assertEqual(self.context._ClampString(value), value[:100])
        with patch.object(threading.Thread, "start", side_effect=RuntimeError("thread limit")):
            self.context._OnStateChangedCallback()
        self.assertTrue(self.context.WorkerGoEvent.is_set())
        self.assertFalse(self.context.IsDelayedCacheUpdateThreadRunning)
