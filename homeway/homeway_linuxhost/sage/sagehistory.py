import time
import logging
import threading
from typing import Dict, List, Optional

# Keeps the chat history for the whole home so the user can continue talking to Sage on another device.
# When HA sends us a conversation ID we keep it on the messages that came from that conversation.
class SageHistory:

    # The max number of history items to keep.
    c_MaxHistoryItems = 25

    # The max time we keep the history after the last message.
    # We give the user time to move between rooms and pick up where they left off.
    c_MaxTimeBetweenMessagesSec = 60 * 60

    def __init__(self, logger:logging.Logger):
        self.Logger = logger
        self.Lock = threading.Lock()
        self.LastMessageReceivedTimeSec = time.time()
        self.History:List[SageHistoryItem] = []


    # Sets text the user input.
    def AddUserText(self, text:str, conversationId:Optional[str]=None) -> None:
        self.Logger.debug(f"Homeway Sage - User Text - {text}")
        self._AddItem("User", text, conversationId)


    # Sets text the assistant output.
    def AddAssistantText(self, text:str, conversationId:Optional[str]=None) -> None:
        self.Logger.debug(f"Homeway Sage - Assistant Text - {text}")
        self._AddItem("Assistant", text, conversationId)


    # Returns the history as a json object.
    def GetHistoryMessagesJsonObj(self) -> List[Dict[str, str]]:
        with self.Lock:
            # The format of this json object must be kept in sync with the server.
            self.Logger.debug(f"Homeway Sage - Building chat history of {len(self.History)} messages.")
            messages:List[Dict[str, str]] = []
            for item in self.History:
                message:Dict[str, str] = {
                    "Type": item.Type,
                    "Text": item.Text
                }
                # Some clients don't send an ID. Keep the original message format for those turns.
                if item.ConversationId is not None:
                    message["ConversationId"] = item.ConversationId
                messages.append(message)
            return messages


    # Adds a history item.
    def _AddItem(self, msgType:str, text:str, conversationId:Optional[str]) -> None:
        # Validate the value.
        if msgType != "User" and msgType != "Assistant":
            self.Logger.error(f"Homeway Sage - Unknown message type - {msgType}")
            return
        if len(text) == 0:
            self.Logger.debug("Homeway Sage - Empty message text - ignoring")
            return

        with self.Lock:
            # Once the home has been quiet for a while, start the next request with fresh history.
            currentTimeSec = time.time()
            if len(self.History) > 0 and currentTimeSec - self.LastMessageReceivedTimeSec > self.c_MaxTimeBetweenMessagesSec:
                self.Logger.debug("Homeway Sage - Clearing history due to stale time.")
                self.History.clear()

            # Update the last message time.
            self.LastMessageReceivedTimeSec = currentTimeSec

            # Add it
            self.History.append(SageHistoryItem(msgType, text, conversationId))

            # Check the max history items.
            if len(self.History) > self.c_MaxHistoryItems:
                self.History.pop(0)


# Keeps track of a single history item.
class SageHistoryItem:
    def __init__(self, msgType:str, text:str, conversationId:Optional[str]=None):
        self.Type = msgType
        self.Text = text
        self.ConversationId = conversationId
