"""Recover Alexa device changes from HA after a restart or missed registry event."""

import json
import logging
import os
import threading
from typing import Any, Dict, List, Optional, Set, Tuple

from homeway.interfaces import IHomeAssistantWebSocket, IHomeContext


class AlexaSync:
    # This journal only contains identifiers. Never persist state, names or the API key.
    # The sender and home context worker share it. The HA receive thread never touches disk.
    def __init__(self, logger:logging.Logger, storageDir:Optional[str], pluginId:str, capacity:int) -> None:
        self.Logger = logger
        self.Path = os.path.join(storageDir, "alexa-endpoints.json") if storageDir else None
        self.PluginId = pluginId
        self.Capacity = capacity
        self.Lock = threading.Lock()
        self.Initialized = False
        self.Known:Set[str] = set()
        self.Pending:Set[str] = set()
        if self.Path is not None:
            try:
                with open(self.Path, encoding="utf-8") as source:
                    saved:Dict[str, Any] = json.load(source)
                if isinstance(saved, dict) and saved.get("plugin") == pluginId:
                    self.Initialized = saved.get("initialized") is True
                    self.Known = self._ReadIds(saved.get("known"))
                    self.Pending = self._ReadIds(saved.get("pending"))
            except FileNotFoundError:
                pass
            except (ValueError, OSError) as exc:
                self.Logger.warning("Cannot read Alexa endpoint history (%s).", type(exc).__name__)
        # The sender owns live retries. Restore interrupted reports from the journal.
        self.Interrupted = self.Pending.copy()


    def _ReadIds(self, values:Any) -> Set[str]:
        if not isinstance(values, list) or len(values) > self.Capacity:
            return set()
        return {v for v in values if isinstance(v, str) and 0 < len(v) <= 255 and v.count(".") == 1}


    def _SaveLocked(self) -> None:
        if self.Path is None:
            return
        try:
            with open(self.Path + ".tmp", "w", encoding="utf-8") as dest:
                json.dump({"plugin": self.PluginId, "initialized": self.Initialized, "known": sorted(self.Known), "pending": sorted(self.Pending)}, dest)
            os.replace(self.Path + ".tmp", self.Path)
        except OSError as exc:
            self.Logger.warning("Cannot save Alexa endpoint history (%s). In-memory retries remain active.", type(exc).__name__)


    def MarkPending(self, ids:List[str]) -> None:
        with self.Lock:
            self.Interrupted.difference_update(ids)
            if not self.Pending.issuperset(ids):
                self.Pending.update(ids)
                while len(self.Pending) > self.Capacity:
                    self.Pending.pop()
                self._SaveLocked()


    def Finish(self, ids:List[str], exposed:bool) -> None:
        with self.Lock:
            self.Pending.difference_update(ids)
            if exposed:
                self.Known.update(ids)
                while len(self.Known) > self.Capacity:
                    self.Known.pop()
            else:
                self.Known.difference_update(ids)
            self._SaveLocked()


    def ResumeReconciliation(self, ids:List[str]) -> bool:
        # A replacement report can lose Alexa exposure before it is sent. Recover
        # the previous unacknowledged IDs from HA just as we would after a restart.
        # They are already on disk. Request one refresh only for newly orphaned IDs.
        with self.Lock:
            interrupted = self.Pending.intersection(ids) - self.Interrupted
            self.Interrupted.update(interrupted)
            return bool(interrupted)


    def CheckRegistry(self, entities:List[Dict[str, Any]], context:IHomeContext,
                      connection:IHomeAssistantWebSocket) -> List[Tuple[str, Optional[Dict[str, Any]]]]:
        if self.Path is None:
            return []
        current:Set[str] = set()
        for entity in entities:
            if not isinstance(entity, dict) or not isinstance(entity.get("entity_id"), str):
                return []
            if not context.IsDisabled(entity) and context.IsExposeToAssistant(entity, checkAlexa=True):
                current.add(entity["entity_id"])

        # A larger registry must not cause endless re-advertisement as the
        # bounded history evicts still-exposed IDs.
        if len(current) > self.Capacity:
            self.Logger.warning("Alexa exposure exceeds the %d endpoint history limit.", self.Capacity)
            return []
        with self.Lock:
            # The first full registry establishes a baseline without advertising
            # the entire household. On subsequent refreshes, also recover newly
            # exposed IDs missed while the add-on was disconnected.
            if not self.Initialized:
                self.Known.update(sorted(current - self.Known)[:self.Capacity - len(self.Known)])
                self.Initialized = True
                self._SaveLocked()
            candidates = ((self.Known ^ current) - self.Pending) | self.Interrupted
        if not candidates:
            return []

        # Confirm every ID directly. A shorter list or a missing result key is
        # insufficient, even if HA returned success. Limit each WS message's size.
        entries:Dict[str, Any] = {}
        ids = sorted(candidates)
        for index in range(0, len(ids), 100):
            chunk = ids[index:index + 100]
            reply = connection.SendAndReceiveMsg({"type": "config/entity_registry/get_entries", "entity_ids": chunk})
            if not reply or reply.get("success") is not True or not isinstance(reply.get("result"), dict):
                return []
            if not all(key in reply["result"] for key in chunk):
                return []
            entries.update({key: reply["result"][key] for key in chunk})

        reply = connection.SendAndReceiveMsg({"type": "get_states"})
        if not reply or reply.get("success") is not True or not isinstance(reply.get("result"), list):
            return []
        states:Dict[str, Dict[str, Any]] = {}
        rows:List[Dict[str, Any]] = reply["result"]
        for state in rows:
            if not isinstance(state, dict) or not isinstance(state.get("entity_id"), str):
                return []
            states[state["entity_id"]] = state

        changes:List[Tuple[str, Optional[Dict[str, Any]]]] = []
        for key, record in entries.items():
            entry:Optional[Dict[str, Any]] = record
            if entry is None:
                if key not in states and key not in current:
                    changes.append((key, None))
            elif isinstance(entry, dict) and entry.get("entity_id") == key and isinstance(entry.get("options"), dict):
                exposed = not context.IsDisabled(entry) and context.IsExposeToAssistant(entry, checkAlexa=True)
                if exposed and key in current and key in states:
                    # Includes re-creation during downtime. Always rebuild the report from live state.
                    changes.append((key, states[key]))
                elif not exposed and key not in current:
                    changes.append((key, None))
        return changes
