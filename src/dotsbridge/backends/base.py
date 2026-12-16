"""Agent backend interface.

A backend delivers a job to an agent (the real Dot via Dotmail or Slack, a mock, or a future
local model) and reports verified replies. External identities (Matrix bot, ActivityPub actor)
never depend on which backend is configured.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

from ..store import Job


class TransientError(Exception):
    """Retry later (network error, 5xx, provider rate limit)."""


class PermanentError(Exception):
    """Do not retry (bad configuration, rejected request)."""


@dataclass(frozen=True)
class SubmitResult:
    ref: dict  # backend reference stored on the job (thread ID, message ID, ...)
    notice: str | None = None  # optional message for the owner, e.g. "draft created"


@dataclass(frozen=True)
class Reply:
    correlation_id: str
    body: str
    ref: dict = field(default_factory=dict)
    # Provenance as verified by the backend: sender identity matched, authentication passed,
    # and the reply belongs to the conversation/thread the backend opened for this job.
    verified: bool = False
    reason: str = ""


class Backend(Protocol):
    name: str

    async def submit(self, job: Job) -> SubmitResult:
        """Send the job. Must be idempotent on job.correlation_id (it may be retried after a crash)."""

    async def poll(self, jobs: list[Job]) -> list[Reply]:
        """Return replies for the given awaiting jobs only. Never return unrelated messages."""

    async def cancel(self, job: Job) -> None:
        """Best effort; a Dot may still act on a message it already received."""

    async def close(self) -> None: ...
