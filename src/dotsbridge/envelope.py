"""Normalized message envelope shared by every protocol adapter."""

from __future__ import annotations

import secrets
import time
from dataclasses import dataclass, field
from enum import StrEnum


class Visibility(StrEnum):
    PRIVATE = "private"  # one-to-one with the owner
    DIRECT = "direct"  # addressed to the bot, not public
    PUBLIC = "public"


def new_correlation_id() -> str:
    return "db-" + secrets.token_hex(8)


@dataclass(frozen=True, slots=True)
class Envelope:
    protocol: str  # "matrix", "activitypub", ...
    sender: str  # authenticated sender ID as verified by the adapter
    conversation_id: str  # room ID / thread / actor inbox
    event_id: str  # protocol-unique event ID, used for de-duplication
    body: str
    visibility: Visibility = Visibility.PRIVATE
    timestamp: float = field(default_factory=time.time)
    correlation_id: str = field(default_factory=new_correlation_id)
    # Adapter-verified facts, e.g. {"room_members": 2, "encrypted": False}
    facts: dict = field(default_factory=dict)
