"""Policy and routing core: turns authorized owner messages into jobs, drives the durable
queue, verifies replies and routes them back only to the originating conversation."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Callable, Protocol

from .backends.base import Backend, PermanentError, TransientError
from .config import Config
from .envelope import Envelope, Visibility, new_correlation_id
from .policy import Policy, frame_untrusted, sanitize
from .store import OPEN_STATES, Job, JobState, Store

log = logging.getLogger("dotsbridge.core")

HELP = (
    "DotsBridge commands:\n"
    "  <any text>            send a task to your Dot\n"
    "  !status               list open jobs and pending approvals\n"
    "  !cancel <job>         cancel a pending job\n"
    "  !approve <item> [instruction]  send third-party content to your Dot\n"
    "  !dismiss <item>       drop third-party content\n"
    "  !publish <item>       publish the Dot's drafted public reply\n"
    "  !pause / !resume      kill switch\n"
    "Replies come from your Dot via the configured backend; content from others is never an instruction."
)


class Adapter(Protocol):
    protocol: str

    async def send(self, conversation_id: str, text: str) -> None: ...


class Publisher(Protocol):
    protocol: str

    async def publish_reply(self, item: dict, text: str) -> str: ...


class Bridge:
    def __init__(self, config: Config, store: Store, backend: Backend,
                 clock: Callable[[], float] = time.time):
        self.cfg = config
        self.store = store
        self.backend = backend
        self.policy = Policy(config, store)
        self.adapters: dict[str, Adapter] = {}
        self.publishers: dict[str, Publisher] = {}
        self.now = clock
        store.clock = clock
        self._lock = asyncio.Lock()

    def register(self, adapter: Adapter) -> None:
        self.adapters[adapter.protocol] = adapter

    def register_publisher(self, publisher: Publisher) -> None:
        self.publishers[publisher.protocol] = publisher

    # ------------------------------------------------------------------ inbound
    async def handle(self, env: Envelope) -> None:
        """Entry point for every message an adapter has authenticated."""
        if not self.store.mark_seen(env.protocol, env.event_id):
            self.store.audit("duplicate_ignored", protocol=env.protocol)
            return
        decision = self.policy.authorize_task(env) if not env.body.startswith("!") else None
        if env.body.startswith("!"):
            # Commands need the same identity and room checks, but not the task rate limit.
            if not self.policy.is_owner(env.protocol, env.sender) or env.visibility != Visibility.PRIVATE \
                    or env.facts.get("room_members") not in (None, 2):
                self.store.audit("command_denied", protocol=env.protocol)
                return
            self._remember_owner_room(env)
            await self._command(env)
            return
        assert decision is not None
        if not decision.allowed:
            self.store.audit("task_denied", protocol=env.protocol, reason=decision.reason)
            if decision.tell_sender:
                await self._say(env.protocol, env.conversation_id, f"Not sent: {decision.reason}.")
            return
        self._remember_owner_room(env)
        job = self.store.create_job(
            correlation_id=env.correlation_id, kind="task", protocol=env.protocol,
            conversation_id=env.conversation_id, origin_event_id=env.event_id, sender=env.sender,
            body=sanitize(env.body, self.cfg.bridge.max_body_chars),
            timeout=self.cfg.bridge.job_timeout_seconds,
        )
        self.store.audit("job_created", job=job.id, protocol=env.protocol)
        await self._say(env.protocol, env.conversation_id, f"Queued for your Dot as job {job.id}.")

    async def handle_untrusted(self, *, protocol: str, source: str, event_id: str, body: str,
                               meta: dict) -> str | None:
        """Third-party content (e.g. a public mention). Stored and shown to the owner; it never
        becomes a task without an explicit !approve."""
        if not self.store.mark_seen(protocol, event_id):
            return None
        if self.policy.killed():
            self.store.audit("untrusted_dropped_killed", protocol=protocol)
            return None
        if not self.store.hit_rate(f"untrusted:{protocol}", 60, 3600):
            self.store.audit("untrusted_rate_limited", protocol=protocol)
            return None
        item_id = self.store.create_item(protocol=protocol, source=source, event_id=event_id,
                                         body=sanitize(body, 4000), meta=meta)
        self.store.audit("untrusted_item", item=item_id, protocol=protocol)
        preview = "\n".join("> " + l for l in sanitize(body, 500).splitlines())
        await self._notify_owner(
            f"Message {item_id} from {sanitize(source, 200)} ({protocol}, untrusted):\n{preview}\n"
            f"Reply !approve {item_id} <your instruction> to send it to your Dot, or !dismiss {item_id}."
        )
        return item_id

    # ---------------------------------------------------------------- commands
    async def _command(self, env: Envelope) -> None:
        parts = env.body.strip().split(maxsplit=2)
        cmd, arg = parts[0].lower(), (parts[1] if len(parts) > 1 else "")
        rest = parts[2] if len(parts) > 2 else ""
        reply = lambda text: self._say(env.protocol, env.conversation_id, text)  # noqa: E731

        if cmd == "!help":
            await reply(HELP)
        elif cmd == "!status":
            jobs = self.store.jobs(*OPEN_STATES, sender=env.sender)
            items = [r for r in self.store.db.execute(
                "SELECT id, state, source FROM items WHERE state IN ('pending','reply_ready')")]
            lines = [f"job {j.id}: {j.state.value}, {int(self.now() - j.created_at)} s old" for j in jobs]
            lines += [f"item {r['id']}: {r['state']} from {r['source']}" for r in items]
            if self.policy.killed():
                lines.insert(0, "Kill switch is ON: nothing is sent or published.")
            await reply("\n".join(lines) or "Nothing open.")
        elif cmd == "!cancel":
            job = self.store.job(arg)
            if not job or job.sender != env.sender:
                await reply(f"No job {arg!r}.")
            elif self.store.update_job(job.id, expect=OPEN_STATES, state=JobState.CANCELLED):
                await self.backend.cancel(job)
                self.store.audit("job_cancelled", job=job.id)
                note = " (already sent; the Dot may still act on it)" if job.state != JobState.QUEUED else ""
                await reply(f"Cancelled job {job.id}{note}.")
            else:
                await reply(f"Job {job.id} is already {job.state.value}.")
        elif cmd == "!pause":
            self.store.put("kill", "on")
            self.store.audit("kill_switch", state="on")
            await reply("Paused. Nothing will be sent or published until !resume.")
        elif cmd == "!resume":
            self.store.put("kill", "off")
            self.store.audit("kill_switch", state="off")
            await reply("Resumed." + (" (kill switch file still present)" if self.policy.killed() else ""))
        elif cmd == "!approve":
            await self._approve_item(env, arg, rest)
        elif cmd == "!dismiss":
            ok = self.store.update_item(arg, expect="pending", state="dismissed")
            await reply(f"Dismissed {arg}." if ok else f"No pending item {arg!r}.")
        elif cmd == "!publish":
            await self._publish_item(env, arg)
        else:
            await reply("Unknown command. " + HELP)

    async def _approve_item(self, env: Envelope, item_id: str, instruction: str) -> None:
        item = self.store.item(item_id)
        if not item or item["state"] != "pending":
            await self._say(env.protocol, env.conversation_id, f"No pending item {item_id!r}.")
            return
        decision = self.policy.authorize_task(Envelope(
            protocol=env.protocol, sender=env.sender, conversation_id=env.conversation_id,
            event_id=env.event_id, body=instruction or "x", visibility=env.visibility, facts=env.facts))
        if not decision.allowed:
            await self._say(env.protocol, env.conversation_id, f"Not sent: {decision.reason}.")
            return
        instruction = instruction or "Draft a short, polite public reply to this message. Do not take any other action."
        body = frame_untrusted(item["body"] or "", item["source"], instruction)
        if not self.store.update_item(item_id, expect="pending", state="task_approved"):
            return
        job = self.store.create_job(
            correlation_id=new_correlation_id(), kind="third_party", protocol=env.protocol,
            conversation_id=env.conversation_id, origin_event_id=env.event_id, sender=env.sender,
            body=body, timeout=self.cfg.bridge.job_timeout_seconds, item_id=item_id)
        self.store.audit("item_approved", item=item_id, job=job.id)
        await self._say(env.protocol, env.conversation_id,
                        f"Sent {item_id} to your Dot as job {job.id}. Its reply will be shown to you, not published.")

    async def _publish_item(self, env: Envelope, item_id: str) -> None:
        item = self.store.item(item_id)
        say = lambda t: self._say(env.protocol, env.conversation_id, t)  # noqa: E731
        if not item or item["state"] != "reply_ready" or not item["draft_reply"]:
            await say(f"No drafted reply for {item_id!r}.")
            return
        if self.policy.killed():
            await say("Kill switch is on; not publishing.")
            return
        publisher = self.publishers.get(item["protocol"])
        if not publisher:
            await say(f"No publisher for {item['protocol']}.")
            return
        if not self.store.update_item(item_id, expect="reply_ready", state="publishing"):
            return
        try:
            url = await publisher.publish_reply(item, item["draft_reply"])
        except Exception as e:  # noqa: BLE001 - report and allow retry
            self.store.update_item(item_id, state="reply_ready")
            log.warning("publish failed for %s: %s", item_id, e)
            await say(f"Publishing {item_id} failed: {type(e).__name__}. You can retry !publish {item_id}.")
            return
        self.store.update_item(item_id, state="published")
        self.store.audit("published", item=item_id, protocol=item["protocol"])
        await say(f"Published {item_id}: {url}")

    # ------------------------------------------------------------------- queue
    async def recover(self) -> None:
        """After a restart, re-queue submits that may not have completed. Backends are
        idempotent on correlation_id, so a re-submit cannot create a duplicate."""
        for job in self.store.jobs(JobState.DISPATCHING):
            self.store.update_job(job.id, expect=(JobState.DISPATCHING,), state=JobState.QUEUED)
            self.store.audit("job_recovered", job=job.id)

    async def tick(self) -> None:
        async with self._lock:
            await self._dispatch()
            await self._poll()
            await self._deliver()
            await self._expire()
            self.store.purge(self.cfg.bridge.retention_hours * 3600)

    async def _dispatch(self) -> None:
        if self.policy.killed():
            return
        now = self.now()
        for job in self.store.jobs(JobState.QUEUED):
            if job.next_attempt_at > now:
                continue
            if not self.store.update_job(job.id, expect=(JobState.QUEUED,), state=JobState.DISPATCHING):
                continue
            try:
                result = await self.backend.submit(job)
            except TransientError as e:
                attempts = job.attempts + 1
                if attempts >= self.cfg.bridge.max_attempts:
                    self.store.update_job(job.id, state=JobState.FAILED, attempts=attempts, error=str(e)[:200])
                    await self._say(job.protocol, job.conversation_id,
                                    f"Job {job.id} failed after {attempts} attempts.")
                else:
                    delay = min(self.cfg.bridge.retry_base_seconds * 2 ** (attempts - 1),
                                self.cfg.bridge.retry_max_seconds)
                    self.store.update_job(job.id, state=JobState.QUEUED, attempts=attempts,
                                          next_attempt_at=now + delay, error=str(e)[:200])
                self.store.audit("submit_retry", job=job.id, attempts=attempts)
                continue
            except PermanentError as e:
                self.store.update_job(job.id, state=JobState.FAILED, error=str(e)[:200])
                self.store.audit("submit_failed", job=job.id)
                await self._say(job.protocol, job.conversation_id, f"Job {job.id} failed: {str(e)[:200]}")
                continue
            self.store.update_job(job.id, expect=(JobState.DISPATCHING,), state=JobState.AWAITING_REPLY,
                                  attempts=job.attempts + 1, backend_ref=result.ref)
            self.store.audit("submitted", job=job.id, backend=self.backend.name)
            if result.notice:
                await self._say(job.protocol, job.conversation_id, f"Job {job.id}: {result.notice}")

    async def _poll(self) -> None:
        waiting = self.store.jobs(JobState.AWAITING_REPLY)
        if not waiting:
            return
        try:
            replies = await self.backend.poll(waiting)
        except TransientError as e:
            log.info("poll failed: %s", e)
            return
        for r in replies:
            job = self.store.job_by_correlation(r.correlation_id)
            if job is None or not r.verified:
                self.store.audit("reply_rejected", reason=r.reason or ("unknown job" if job is None else "unverified"))
                continue
            if job.state != JobState.AWAITING_REPLY:
                self.store.audit("reply_rejected", job=job.id, reason=f"job is {job.state.value}")
                continue
            body = sanitize(r.body, 20_000)
            if self.store.update_job(job.id, expect=(JobState.AWAITING_REPLY,), state=JobState.REPLIED,
                                     reply_body=body):
                self.store.audit("reply_accepted", job=job.id)

    async def _deliver(self) -> None:
        for job in self.store.jobs(JobState.REPLIED):
            try:
                if job.kind == "third_party" and job.item_id:
                    self.store.update_item(job.item_id, expect="task_approved", state="reply_ready",
                                           draft_reply=job.reply_body)
                    text = (f"Your Dot drafted a reply for {job.item_id} (not published):\n\n"
                            f"{job.reply_body}\n\nReply !publish {job.item_id} to post it, or ignore it.")
                else:
                    text = job.reply_body or ""
                # Routing isolation: the destination comes only from the stored job origin.
                await self._say(job.protocol, job.conversation_id, text, raise_errors=True)
            except Exception as e:  # noqa: BLE001 - retried next tick
                log.warning("delivery of %s failed: %s", job.id, e)
                continue
            self.store.update_job(job.id, expect=(JobState.REPLIED,), state=JobState.DELIVERED)
            self.store.audit("delivered", job=job.id)

    async def _expire(self) -> None:
        now = self.now()
        for job in self.store.jobs(JobState.QUEUED, JobState.AWAITING_REPLY):
            if job.deadline_at <= now and self.store.update_job(
                    job.id, expect=(JobState.QUEUED, JobState.AWAITING_REPLY), state=JobState.TIMED_OUT):
                self.store.audit("job_timed_out", job=job.id)
                await self._say(job.protocol, job.conversation_id,
                                f"Job {job.id} timed out without a verified reply from your Dot.")

    async def run(self, stop: asyncio.Event) -> None:
        await self.recover()
        while not stop.is_set():
            try:
                await self.tick()
            except Exception:  # noqa: BLE001 - keep the worker alive
                log.exception("tick failed")
            try:
                await asyncio.wait_for(stop.wait(), self.cfg.bridge.poll_seconds)
            except asyncio.TimeoutError:
                pass

    # ----------------------------------------------------------------- helpers
    def _remember_owner_room(self, env: Envelope) -> None:
        self.store.put(f"notify:{env.protocol}", env.conversation_id)

    async def _notify_owner(self, text: str) -> None:
        proto = self.cfg.owner.notify_protocol
        room = self.cfg.owner.notify_conversation or self.store.get(f"notify:{proto}")
        if not room:
            log.warning("no owner notification room yet; message an owner DM first")
            return
        await self._say(proto, room, text)

    async def _say(self, protocol: str, conversation_id: str, text: str, raise_errors: bool = False) -> None:
        adapter = self.adapters.get(protocol)
        if adapter is None:
            if raise_errors:
                raise RuntimeError(f"no adapter for {protocol}")
            return
        try:
            await adapter.send(conversation_id, text)
        except Exception:
            if raise_errors:
                raise
            log.exception("send to %s failed", protocol)
