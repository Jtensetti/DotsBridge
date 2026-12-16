from __future__ import annotations

import pytest

from conftest import OWNER as MX_OWNER, env
from dotsbridge.backends.base import PermanentError, TransientError
from dotsbridge.backends.gmail import GmailBackend, auth_verdict, strip_quoted
from dotsbridge.config import GmailConfig
from dotsbridge.store import JobState
from fake_gmail import DOT, GOOD_AUTH, OWNER, FakeGmail


@pytest.fixture
async def gmail(aiohttp_server):
    fake = FakeGmail()
    server = await aiohttp_server(fake.app())
    base = str(server.make_url("")).rstrip("/")

    def make(mode="send", refresh="refresh-ok"):
        cfg = GmailConfig(owner_address=OWNER, dot_address=DOT, mode=mode, api_base=base, token_url=base + "/token")
        return GmailBackend(cfg, "cid", "csecret", refresh)
    backends = []

    def factory(**kw):
        b = make(**kw)
        backends.append(b)
        return b
    yield fake, factory
    for b in backends:
        await b.close()


def thread_of(bridge):
    return bridge.store.jobs()[0].backend_ref["thread_id"]


async def test_send_mode_round_trip(setup, gmail):
    fake, make = gmail
    bridge, adapter, _, _ = setup(backend=make())
    await bridge.handle(env("Book a table for two"))
    await bridge.tick()
    job = bridge.store.jobs()[0]
    assert job.state == JobState.AWAITING_REPLY
    sent = fake.messages[job.backend_ref["message_id"]]
    assert job.correlation_id in sent["payload"]["headers"][2]["value"]
    fake.dot_reply(thread_of(bridge), "Done, 19:00 at Ristorante.\n\nOn Tue someone wrote:\n> Book a table")
    await bridge.tick()
    assert adapter.sent[-1][1] == "Done, 19:00 at Ristorante."
    assert bridge.store.jobs()[0].state == JobState.DELIVERED


async def test_only_own_threads_are_read(setup, gmail):
    fake, make = gmail
    bridge, _, _, _ = setup(backend=make())
    unrelated = fake._msg(thread=None, frm="bank@example.com", to=OWNER, subject="Your statement", body="secret",
                          labels=["INBOX"], message_id="<x@bank>")
    await bridge.handle(env("task"))
    await bridge.tick()
    await bridge.tick()
    paths = [p for _, p in fake.requests]
    assert f"messages/{unrelated['id']}" not in paths
    assert f"threads/{unrelated['threadId']}" not in paths
    assert all(p.startswith(("messages/send", "threads/", "messages")) for p in paths)


async def test_forged_and_third_party_replies_are_not_forwarded(setup, gmail):
    fake, make = gmail
    bridge, adapter, _, _ = setup(backend=make())
    await bridge.handle(env("task"))
    await bridge.tick()
    t = thread_of(bridge)
    fake.dot_reply(t, "FORGED: spf only", auth="mx.google.com; spf=pass smtp.mailfrom=dotmail.com; dmarc=fail")
    fake.dot_reply(t, "I am a stranger in the thread", frm="mallory@evil.example")
    fake.dot_reply(t, "FORGED: no reference", references=False)
    fake.dot_reply(t, "FORGED: injected header",
                   auth="evil.example; dkim=pass header.i=@dotmail.com; dmarc=pass header.from=dotmail.com")
    await bridge.tick()
    assert bridge.store.jobs()[0].state == JobState.AWAITING_REPLY
    assert not any("FORGED" in t_ or "stranger" in t_ for _, t_ in adapter.sent)
    fake.dot_reply(t, "genuine")
    await bridge.tick()
    assert adapter.sent[-1][1] == "genuine"


async def test_submit_is_idempotent_after_crash(setup, gmail):
    fake, make = gmail
    backend = make()
    bridge, _, _, _ = setup(backend=backend)
    await bridge.handle(env("once only"))
    job = bridge.store.jobs()[0]
    await backend.submit(job)  # went out, then the process crashed before recording it
    bridge.store.update_job(job.id, state=JobState.DISPATCHING)
    await bridge.recover()
    await bridge.tick()
    sends = [p for m, p in fake.requests if p == "messages/send"]
    assert len(sends) == 1
    assert bridge.store.job(job.id).state == JobState.AWAITING_REPLY


async def test_draft_mode_requires_owner_to_press_send(setup, gmail):
    fake, make = gmail
    bridge, adapter, _, _ = setup(backend=make(mode="draft"))
    await bridge.handle(env("draft please"))
    await bridge.tick()
    job = bridge.store.jobs()[0]
    assert "press Send" in adapter.sent[-1][1]
    assert not any(p == "messages/send" for _, p in fake.requests)
    await bridge.tick()  # nothing sent yet: no reply possible
    assert bridge.store.job(job.id).state == JobState.AWAITING_REPLY
    fake.owner_sends_draft(job.backend_ref["draft_id"])
    fake.dot_reply(job.backend_ref["thread_id"], "Reply after manual send")
    await bridge.tick()
    assert adapter.sent[-1][1] == "Reply after manual send"


async def test_cancel_deletes_unsent_draft(setup, gmail):
    fake, make = gmail
    bridge, adapter, _, _ = setup(backend=make(mode="draft"))
    await bridge.handle(env("draft"))
    await bridge.tick()
    job = bridge.store.jobs()[0]
    await bridge.handle(env(f"!cancel {job.id}"))
    assert fake.drafts == {}


async def test_transient_and_permanent_errors(setup, gmail):
    fake, make = gmail
    backend = make()
    bridge, _, _, _ = setup(backend=backend)
    await bridge.handle(env("x"))
    job = bridge.store.jobs()[0]
    fake.fail_next = [503]
    with pytest.raises(TransientError):
        await backend.submit(job)
    fake.fail_next = [429]
    with pytest.raises(TransientError):
        await backend.submit(job)
    bad = make(refresh="revoked")
    with pytest.raises(PermanentError):
        await bad.submit(job)


def test_auth_verdict():
    assert auth_verdict({"authentication-results": GOOD_AUTH}, DOT)[0]
    sub = GOOD_AUTH.replace("header.i=@dotmail.com", "header.i=@evil.dotmail.com.attacker.io")
    assert not auth_verdict({"authentication-results": sub}, DOT)[0]
    assert not auth_verdict({}, DOT)[0]
    biz = "alex@acme-0042.dotmail.com"
    assert not auth_verdict({"authentication-results": GOOD_AUTH}, biz)[0]
    assert auth_verdict({"authentication-results": GOOD_AUTH}, biz, "dotmail.com")[0]


def test_strip_quoted():
    assert strip_quoted("Hi\n\nOn Mon, 1 Jan 2026 at 10:00, Owner <o@x> wrote:\n> old\n> older") == "Hi"
    assert strip_quoted("a\n> b\nc") == "a\nc"
