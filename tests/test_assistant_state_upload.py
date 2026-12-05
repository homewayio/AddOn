"""Tests for chunking, retries, poison-pill protection, and offline coalescing during uploads."""

# pylint: disable=import-error,no-name-in-module,protected-access

import json
import logging
import threading
import unittest
from typing import Any, Dict, List
from unittest.mock import Mock, patch

import requests

from homeway_linuxhost.ha.eventhandler import EventHandler, PreparedEvent
from homeway.httpsessions import HttpSessions
from homeway.sentry import Sentry


class AssistantStateUploadTests(unittest.TestCase):
    def setUp(self) -> None:
        with patch.object(threading.Thread, "start"):
            self.handler = EventHandler(logging.getLogger("test_state_upload"), "test-plugin", None)
        self.handler.HomewayApiKey = "test-key"
        self.now = 0.0
        timer = patch("homeway_linuxhost.ha.eventhandler.time.monotonic", side_effect=lambda: self.now)
        self.clock = timer.start()
        self.addCleanup(timer.stop)

    def change(self, entity: str, old: str = "off", new: str = "on", **attributes: Any) -> None:
        self.handler.OnEvent({"event_type": "state_changed", "data": {
            "entity_id": entity,
            "old_state": {"state": old, "attributes": {"friendly_name": entity}},
            "new_state": {"state": new, "attributes": {"friendly_name": entity, **attributes}},
        }}, None)

    def test_chunks_are_capped_at_20_and_retries_stay_isolated_to_one_chunk(self) -> None:
        for index in range(45):
            self.change(f"light.{index}")
        self.now = 1.0

        attempts: List[bytes] = []
        results = iter([200, 429, 503, 200, 200])

        def post(url: str, *, data: bytes, headers: Dict[str, str], timeout: float) -> Mock:
            self.assertTrue(url.endswith("/api/plugin-api/statechangeevents"))
            self.assertEqual(headers["Content-Type"], "application/json")
            self.assertEqual(timeout, 30.0)
            attempts.append(data)
            status = next(results)
            if status == 429:
                # A brand-new event arriving during a retry must stay out of the retried chunk.
                self.change("light.new")
                self.now = 2.0
            return Mock(status_code=status, headers={})

        with patch.object(HttpSessions, "GetSession") as getSession, patch("homeway_linuxhost.ha.eventhandler.time.sleep") as sleep:
            getSession.return_value.post.side_effect = post
            while True:
                with self.handler.WakeCondition:
                    batch = self.handler._TakeReadyBatchLocked(self.now)
                if batch.IsEmpty():
                    break
                self.assertEqual(self.handler._ProcessBatch(batch), "sent")

        self.assertEqual([call.args[0] for call in sleep.call_args_list], [2.0, 4.0])
        self.assertEqual(attempts[1:4], [attempts[1]] * 3)
        chunks = [json.loads(body)["Events"] for body in (attempts[0], attempts[1], attempts[4])]
        self.assertEqual([len(chunk) for chunk in chunks], [20, 20, 6])
        self.assertEqual(
            [event["EntityId"] for chunk in chunks for event in chunk],
            [f"light.{index}" for index in range(45)] + ["light.new"],
        )

    def test_read_timeout_retries_at_most_once_to_avoid_amplification(self) -> None:
        self.change("light.hall")
        self.now = 1.0
        with self.handler.WakeCondition:
            batch = self.handler._TakeReadyBatchLocked(self.now)

        with patch.object(HttpSessions, "GetSession") as getSession, patch("homeway_linuxhost.ha.eventhandler.time.sleep") as sleep:
            post = getSession.return_value.post
            post.side_effect = requests.exceptions.ReadTimeout()
            self.assertEqual(self.handler._ProcessBatch(batch), "dropped")
            # Initial attempt + 1 retry = 2 total calls, then move on.
            self.assertEqual(post.call_count, 2)
            self.assertEqual([call.args[0] for call in sleep.call_args_list], [self.handler.c_ReadTimeoutRetryDelaySec])

    def test_server_500_poison_pill_is_dropped_after_bounded_retries(self) -> None:
        self.change("light.poison")
        self.now = 1.0
        with self.handler.WakeCondition:
            batch = self.handler._TakeReadyBatchLocked(self.now)

        with patch.object(HttpSessions, "GetSession") as getSession, patch("homeway_linuxhost.ha.eventhandler.time.sleep") as sleep:
            post = getSession.return_value.post
            post.return_value = Mock(status_code=500, headers={})
            self.assertEqual(self.handler._ProcessBatch(batch), "dropped")
            self.assertEqual(post.call_count, self.handler.c_MaxServerErrorRetries + 1)
            self.assertEqual([call.args[0] for call in sleep.call_args_list], [2.0, 4.0, 8.0, 16.0, 30.0])

    def test_connection_error_remerges_latest_state_and_expires_old_doorbells(self) -> None:
        self.change("light.hall", "off", "on", brightness=50)
        self.change("event.doorbell", "t0", "t1")
        self.now = 1.0
        with self.handler.WakeCondition:
            batch = self.handler._TakeReadyBatchLocked(self.now)

        def fail_offline(*_: Any, **__: Any) -> Mock:
            # While the connect attempt is failing, the light updates to brightness 200.
            self.change("light.hall", "on", "on", brightness=200)
            raise requests.exceptions.ConnectionError("offline")

        with patch.object(HttpSessions, "GetSession") as getSession:
            getSession.return_value.post.side_effect = fail_offline
            self.assertEqual(self.handler._ProcessBatch(batch), "requeued")

        # The newer brightness=200 in PendingStates must NOT be overwritten by the older brightness=50.
        self.assertEqual(self.handler.PendingStates["light.hall"].Latest.WireState["attributes"]["brightness"], 200)
        self.assertGreater(self.handler.NextSendAllowedAt, self.now)

        # Simulate a 60-second outage: the old doorbell expires (>30s), while the current light state uploads cleanly.
        self.now = 65.0
        with self.handler.WakeCondition:
            self.handler._PruneExpiredItemsLocked(self.now)
            retryBatch = self.handler._TakeReadyBatchLocked(self.now)

        with patch.object(HttpSessions, "GetSession") as getSession:
            post = getSession.return_value.post
            post.return_value.status_code = 200
            self.assertEqual(self.handler._ProcessBatch(retryBatch), "sent")
            events = json.loads(post.call_args.kwargs["data"])["Events"]
            self.assertEqual([e["EntityId"] for e in events], ["light.hall"])
            self.assertEqual(events[0]["NewState"]["attributes"]["brightness"], 200)
            self.assertEqual(events[0]["OldState"]["state"], "off")

    def test_401_retries_once_when_api_key_rotates_and_drops_permanent_4xx(self) -> None:
        self.change("light.rotate")
        self.change("light.bad")
        self.now = 1.0

        with self.handler.WakeCondition:
            batch = self.handler._TakeReadyBatchLocked(self.now)

        def post_with_rotation(*_: Any, **kwargs: Any) -> Mock:
            body = json.loads(kwargs["data"])
            if body["ApiKey"] == "test-key":
                self.handler.SetHomewayApiKey("rotated-key")
                return Mock(status_code=401, headers={})
            return Mock(status_code=200, headers={})

        with patch.object(HttpSessions, "GetSession") as getSession, patch("homeway_linuxhost.ha.eventhandler.time.sleep") as sleep:
            post = getSession.return_value.post
            post.side_effect = post_with_rotation
            self.assertEqual(self.handler._ProcessBatch(batch), "sent")
            self.assertEqual(post.call_count, 2)
            sleep.assert_not_called()

        # Without a key rotation, 400 drops immediately with zero retries.
        self.change("light.rejected")
        self.now = 2.0
        with self.handler.WakeCondition:
            badBatch = self.handler._TakeReadyBatchLocked(self.now)
        with patch.object(HttpSessions, "GetSession") as getSession, patch("homeway_linuxhost.ha.eventhandler.time.sleep") as sleep:
            post = getSession.return_value.post
            post.return_value = Mock(status_code=400, headers={})
            self.assertEqual(self.handler._ProcessBatch(badBatch), "dropped")
            post.assert_called_once()
            sleep.assert_not_called()

    def test_invalid_json_event_does_not_block_valid_events(self) -> None:
        before = PreparedEvent("lifecycle", {"EntityId": "light.before"}, None)
        invalid = PreparedEvent("lifecycle", {"EntityId": "light.invalid", "NewState": {"value": float("nan")}}, None)
        after = PreparedEvent("lifecycle", {"EntityId": "light.after"}, None)

        with patch.object(HttpSessions, "GetSession") as getSession:
            post = getSession.return_value.post
            post.return_value.status_code = 200
            self.assertEqual(self.handler._UploadPreparedEvents([before, invalid, after]), "sent")
            self.assertEqual(self.handler._UploadPreparedEvents([invalid]), "dropped")
            post.assert_called_once()
            self.assertEqual(
                json.loads(post.call_args.kwargs["data"])["Events"],
                [before.WireEvent, after.WireEvent],
            )

    def test_429_respects_retry_after_header(self) -> None:
        self.change("light.rate_limited")
        self.now = 1.0
        with self.handler.WakeCondition:
            batch = self.handler._TakeReadyBatchLocked(self.now)

        with patch.object(HttpSessions, "GetSession") as getSession, patch("homeway_linuxhost.ha.eventhandler.time.sleep") as sleep:
            post = getSession.return_value.post
            post.side_effect = [Mock(status_code=429, headers={"Retry-After": "12"}), Mock(status_code=200, headers={})]
            self.assertEqual(self.handler._ProcessBatch(batch), "sent")
            self.assertEqual([call.args[0] for call in sleep.call_args_list], [12.0])

    def test_occurrence_expired_during_retry_sleep_is_dropped_before_resend(self) -> None:
        self.now = 2.0
        self.change("event.doorbell", "t0", "t1")
        self.change("light.hall", "off", "on")
        self.now = 2.5
        with self.handler.WakeCondition:
            batch = self.handler._TakeReadyBatchLocked(self.now)

        def advance_clock(delay: float) -> None:
            self.now += delay

        with patch.object(HttpSessions, "GetSession") as getSession, patch(
            "homeway_linuxhost.ha.eventhandler.time.sleep", side_effect=advance_clock
        ):
            post = getSession.return_value.post
            post.side_effect = [Mock(status_code=429, headers={"Retry-After": "60"}), Mock(status_code=200, headers={})]
            self.assertEqual(self.handler._ProcessBatch(batch), "sent")
            self.assertEqual(post.call_count, 2)
            firstAttempt = json.loads(post.call_args_list[0].kwargs["data"])["Events"]
            secondAttempt = json.loads(post.call_args_list[1].kwargs["data"])["Events"]
            self.assertEqual([e["EntityId"] for e in firstAttempt], ["event.doorbell", "light.hall"])
            # After sleeping 60s, the stale doorbell is stripped while the current light state still uploads.
            self.assertEqual([e["EntityId"] for e in secondAttempt], ["light.hall"])

    def test_failed_exposure_lookup_requeues_without_sending(self) -> None:
        self.change("light.hall")
        self.now = 1.0
        with self.handler.WakeCondition:
            batch = self.handler._TakeReadyBatchLocked(self.now)

        context = Mock()
        context.GetEntityById.side_effect = TimeoutError()
        self.handler.HomeContext = context

        with patch.object(HttpSessions, "GetSession") as getSession, patch.object(Sentry, "OnException"):
            self.assertEqual(self.handler._ProcessBatch(batch), "requeued")
            getSession.assert_not_called()
            self.assertIn("light.hall", self.handler.PendingStates)


if __name__ == "__main__":
    unittest.main()
