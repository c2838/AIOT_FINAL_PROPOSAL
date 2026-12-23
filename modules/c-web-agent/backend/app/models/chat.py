"""C-only chat schema. The provider contract shared with B has no unknown tool intent."""
from typing import Literal

from app.models import ChatResult, Intent

ChatIntent = Literal[Intent, "unknown"]


class ChatResponse(ChatResult):
    intent: ChatIntent
