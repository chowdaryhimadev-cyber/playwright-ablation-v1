from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Dict, Optional

class EventSource(str, Enum):
    USER = "user"
    AGENT = "agent"
    ENVIRONMENT = "environment"
    SYSTEM = "system"

@dataclass
class Event:
    id: int = -1
    timestamp: str = field(default_factory=lambda: datetime.now().isoformat())
    source: EventSource = EventSource.SYSTEM
    metadata: Dict[str, Any] = field(default_factory=dict)

@dataclass
class Action(Event):
    action_type: str = "base_action"
    args: Dict[str, Any] = field(default_factory=dict)

@dataclass
class Observation(Event):
    observation_type: str = "base_observation"
    content: str = ""
    cause: int = -1  # ID of the action that caused this observation

@dataclass
class FileEditAction(Action):
    """Surgical edit action for targeted symbol patching."""
    path: str = ""
    target_symbol: Optional[str] = None  # e.g. function name
    old_content: Optional[str] = None
    new_content: str = ""
    command: str = "str_replace" # str_replace, insert, symbol_replace
