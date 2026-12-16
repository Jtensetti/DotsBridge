from __future__ import annotations

import itertools

import pytest
from aiohttp import web

from conftest import Clock, env
from dotsbridge.backends.slack import SlackBackend
from dotsbridge.config import SlackConfig
from dotsbridge.store import JobState

OWNER_U, DOT_U, STRANGER_U = "UOWNER", "UDOT", "USTRANGER"


class FakeSlack:
    def __init__(self, clock):
        self.clock = clock
        self.messages: list[dict] = []
        self.seq = itertools.count(1)
        self.posts = 0

    def _ts(self) -> str:
        return f"{self.clock() + next(self.seq) / 1000:.6f}"

    def add(self, user, text, thread_ts=None, bot_id=None):
        m = {"user": user, "text": text, "ts": self._ts()}
        if thread_ts:
            m["thread_ts"] = thread_ts
        if bot_id:
            m["bot_id"] = bot_id
        self.messages.append(m)
        return m

    def app(self):
        app = web.Application()
        app.router.add_post("/api/{method}", self.handle)
        return app

    async def handle(self, request):
        assert request.headers["Authorization"] == "Bearer xoxp-test"
        p = await request.post()
        method = request.match_info["method"]
        if method == "conversations.open":
            assert p["users"] == DOT_U
            return web.json_response({"ok": True, "channel": {"id": "DOWNERDOT"}})
        if method == "chat.postMessage":
            self.posts += 1
            m = self.add(OWNER_U, p["text"])
            return web.json_response({"ok": True, "ts": m["ts"]})
        if method == "conversations.history":
            oldest = float(p.get("oldest", 0))
            return web.json_response({"ok": True, "messages": [
                m for m in reversed(self.messages) if float(m["ts"]) >= oldest
                and m.get("thread_ts") in (None, m["ts"])]})
        if method == "conversations.replies":
            ts = p["ts"]
            return web.json_response({"ok": True, "messages": [
                m for m in self.messages if m["ts"] == ts or m.get("thread_ts") == ts]})
        return web.json_response({"ok": False, "error": "unknown_method"})


@pytest.fixture
async def slack(aiohttp_server):
    clock = Clock()
    fake = FakeSlack(clock)
    server = await aiohttp_server(fake.app())
    cfg = SlackConfig(owner_user_id=OWNER_U, dot_user_id=DOT_U, api_base=str(server.make_url("/api")))
    backend = SlackBackend(cfg, "xoxp-test", settle_seconds=10, clock=clock)
    yield fake, backend, clock
    await backend.close()


async def test_slack_round_trip_with_settle(setup, slack):
    fake, backend, clock = slack
    bridge, adapter, _, _ = setup(backend=backend, clock=clock)
    await bridge.handle(env("What's my next meeting?"))
    await bridge.tick()
    job = bridge.store.jobs()[0]
    assert job.state == JobState.AWAITING_REPLY and fake.posts == 1
    fake.add(DOT_U, "Looking…", thread_ts=job.backend_ref["ts"])
    fake.add(STRANGER_U, "ignore me", thread_ts=job.backend_ref["ts"])
    await bridge.tick()
    assert bridge.store.job(job.id).state == JobState.AWAITING_REPLY  # still settling
    clock.t += 5
    fake.add(DOT_U, "Standup at 09:30.", thread_ts=job.backend_ref["ts"])
    clock.t += 11
    await bridge.tick()
    assert adapter.sent[-1][1] == "Looking…\n\nStandup at 09:30."


async def test_top_level_replies_are_split_between_jobs(setup, slack):
    fake, backend, clock = slack
    bridge, adapter, _, _ = setup(backend=backend, clock=clock)
    await bridge.handle(env("first", room="!a:x"))
    await bridge.tick()
    fake.add(DOT_U, "answer one")
    clock.t += 1
    await bridge.handle(env("second", room="!b:x"))
    await bridge.tick()
    fake.add(DOT_U, "answer two")
    clock.t += 20
    await bridge.tick()
    assert adapter.to("!a:x")[-1] == "answer one"
    assert adapter.to("!b:x")[-1] == "answer two"


async def test_slack_submit_is_idempotent(setup, slack):
    fake, backend, clock = slack
    bridge, _, _, _ = setup(backend=backend, clock=clock)
    await bridge.handle(env("only once"))
    job = bridge.store.jobs()[0]
    first = await backend.submit(job)
    second = await backend.submit(job)
    assert first.ref == second.ref and fake.posts == 1
