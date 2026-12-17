"""Slack backend: talk to the Dot in the owner's own Slack DM with it.

LIVE STATUS (2026-12-17): does not work. The Dot ignores messages that the official API posts
with app attribution, even when they are posted as the owner. Kept for reference and in case
the Dot's behaviour changes. Use the Dotmail (gmail) backend.

Dots can be messaged in Slack once the owner connects Slack in the Dot's profile. The bridge
uses a Slack app that the *owner* installs in their own workspace and authorizes with OAuth
user scopes (chat:write, im:write, im:history). Messages are therefore posted as the owner,
through the official Web API, and Slack labels them as sent via the app.

Correlation: the Dot's replies in the thread of our message belong to that job. Top-level
replies in the DM belong to the most recent bridge message that precedes them. Several Dot
messages are combined once none has arrived for `settle_seconds`, so progress updates and
the final answer are delivered together. Provenance: Slack itself asserts `user`/`bot_id`
on every message, and only messages authored by the configured Dot identity are accepted.
"""

from __future__ import annotations

import time

import aiohttp

from ..config import SlackConfig, secret
from ..store import Job
from .base import PermanentError, Reply, SubmitResult, TransientError


class SlackBackend:
    name = "slack"

    def __init__(self, cfg: SlackConfig, token: str, session: aiohttp.ClientSession | None = None,
                 settle_seconds: float = 30.0, clock=time.time):
        if not cfg.dot_user_id:
            raise PermanentError("slack.dot_user_id is required")
        self.cfg = cfg
        self.token = token
        self._session = session
        self.settle = settle_seconds
        self.clock = clock
        self._channel: str | None = None

    @classmethod
    def from_config(cls, cfg: SlackConfig) -> "SlackBackend":
        token = secret(cfg.user_token_env)
        if not token:
            raise SystemExit(f"Slack user token missing: set ${cfg.user_token_env}")
        return cls(cfg, token)

    @property
    def session(self) -> aiohttp.ClientSession:
        if self._session is None:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30))
        return self._session

    async def close(self) -> None:
        if self._session:
            await self._session.close()

    async def _api(self, method: str, **params) -> dict:
        try:
            async with self.session.post(f"{self.cfg.api_base}/{method}", data=params,
                                         headers={"Authorization": f"Bearer {self.token}"}) as r:
                if r.status == 429 or r.status >= 500:
                    raise TransientError(f"Slack {method}: HTTP {r.status}")
                body = await r.json(content_type=None)
        except aiohttp.ClientError as e:
            raise TransientError(f"Slack {method}: {type(e).__name__}") from e
        if not body.get("ok"):
            err = body.get("error", "unknown")
            if err in ("ratelimited", "internal_error", "service_unavailable", "request_timeout"):
                raise TransientError(f"Slack {method}: {err}")
            raise PermanentError(f"Slack {method}: {err}")
        return body

    async def _dm(self) -> str:
        if self._channel is None:
            res = await self._api("conversations.open", users=self.cfg.dot_user_id)
            self._channel = res["channel"]["id"]
        return self._channel

    def _from_dot(self, m: dict) -> bool:
        if self.cfg.dot_bot_id and m.get("bot_id") == self.cfg.dot_bot_id:
            return True
        return m.get("user") == self.cfg.dot_user_id

    async def submit(self, job: Job) -> SubmitResult:
        channel = await self._dm()
        tag = f"(via DotsBridge · {job.correlation_id})"
        # Idempotency: look for our own message from a submit interrupted by a crash.
        hist = await self._api("conversations.history", channel=channel, limit="50",
                               oldest=str(job.created_at - 60))
        for m in hist.get("messages", []):
            if tag in m.get("text", "") and not self._from_dot(m):
                return SubmitResult(ref={"channel": channel, "ts": m["ts"]})
        res = await self._api("chat.postMessage", channel=channel, text=f"{job.body}\n\n_{tag}_",
                              unfurl_links="false", unfurl_media="false")
        return SubmitResult(ref={"channel": channel, "ts": res["ts"]})

    async def poll(self, jobs: list[Job]) -> list[Reply]:
        if not jobs:
            return []
        channel = await self._dm()
        oldest = min(float(j.backend_ref.get("ts", "0")) for j in jobs if j.backend_ref.get("ts"))
        hist = await self._api("conversations.history", channel=channel, oldest=f"{oldest:.6f}", limit="200")
        top = sorted(hist.get("messages", []), key=lambda m: float(m["ts"]))
        ours = sorted((float(j.backend_ref["ts"]), j) for j in jobs if j.backend_ref.get("ts"))
        # Bridge-posted messages (any job, including finished ones) split the timeline.
        boundaries = sorted(float(m["ts"]) for m in top if "(via DotsBridge" in m.get("text", "")
                            and not self._from_dot(m))
        replies = []
        for ts, job in ours:
            collected = []
            thread = await self._api("conversations.replies", channel=channel, ts=job.backend_ref["ts"], limit="50")
            collected += [m for m in thread.get("messages", []) if float(m["ts"]) > ts and self._from_dot(m)]
            nxt = min((b for b in boundaries if b > ts), default=float("inf"))
            collected += [m for m in top if ts < float(m["ts"]) < nxt and self._from_dot(m)
                          and m.get("thread_ts") in (None, m["ts"])]
            if not collected:
                continue
            collected.sort(key=lambda m: float(m["ts"]))
            if self.clock() - float(collected[-1]["ts"]) < self.settle:
                continue  # the Dot may still be writing
            body = "\n\n".join(m.get("text", "") for m in collected)
            replies.append(Reply(job.correlation_id, body, {"channel": channel, "ts": collected[-1]["ts"]},
                                 verified=True, reason="Slack-asserted Dot author in owner DM"))
        return replies

    async def cancel(self, job: Job) -> None:
        return None  # a posted Slack message cannot be "unsent" reliably; the owner is told
