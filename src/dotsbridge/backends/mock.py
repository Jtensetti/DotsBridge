"""In-process mock Dot. Used for the demo and tests; never evidence of live support."""

from __future__ import annotations

import time

from ..store import Job
from .base import PermanentError, Reply, SubmitResult, TransientError


class MockBackend:
    name = "mock"

    def __init__(self, delay: float = 0.0, fail_first: int = 0, permanent_fail: bool = False):
        self.delay = delay
        self.fail_first = fail_first
        self.permanent_fail = permanent_fail
        self.submitted: dict[str, tuple[float, str]] = {}  # correlation_id -> (time, body)
        self.submit_calls = 0
        self.cancelled: set[str] = set()
        self.injected: list[Reply] = []  # test hook: forged or out-of-band replies

    async def submit(self, job: Job) -> SubmitResult:
        self.submit_calls += 1
        if self.permanent_fail:
            raise PermanentError("mock backend configured to reject")
        if self.fail_first > 0:
            self.fail_first -= 1
            raise TransientError("mock transient failure")
        # Idempotent: a retried submit after a crash does not create a second message.
        self.submitted.setdefault(job.correlation_id, (time.monotonic(), job.body or ""))
        return SubmitResult(ref={"mock_id": job.correlation_id})

    async def poll(self, jobs: list[Job]) -> list[Reply]:
        out: list[Reply] = []
        now = time.monotonic()
        for job in jobs:
            entry = self.submitted.get(job.correlation_id)
            if entry and now - entry[0] >= self.delay and job.correlation_id not in self.cancelled:
                body = entry[1]
                first = body.strip().splitlines()[0] if body.strip() else ""
                out.append(Reply(job.correlation_id, f"(mock Dot) I received: {first[:200]}",
                                 {"mock_id": job.correlation_id}, verified=True))
        out.extend(self.injected)
        self.injected = []
        return out

    async def cancel(self, job: Job) -> None:
        self.cancelled.add(job.correlation_id)

    async def close(self) -> None:
        pass
