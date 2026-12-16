"""Integration tests against a real Synapse homeserver.

Start one with `eval $(scripts/synapse-test.sh /tmp/dbsyn)`; skipped otherwise.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import os
import secrets

import aiohttp
import pytest
from nio import AsyncClient, AsyncClientConfig, RoomCreateResponse, RoomMessageNotice, RoomMessageText

from dotsbridge.adapters.matrix import MatrixAdapter, e2ee_available
from dotsbridge.backends.mock import MockBackend
from dotsbridge.config import Config
from dotsbridge.core import Bridge
from dotsbridge.store import JobState, Store

URL = os.environ.get("DOTSBRIDGE_SYNAPSE_URL")
SECRET = os.environ.get("DOTSBRIDGE_SYNAPSE_SECRET")
pytestmark = [pytest.mark.synapse,
              pytest.mark.skipif(not (URL and SECRET), reason="no local Synapse (see scripts/synapse-test.sh)")]


async def register(name: str) -> dict:
    async with aiohttp.ClientSession() as s:
        async with s.get(f"{URL}/_synapse/admin/v1/register") as r:
            nonce = (await r.json())["nonce"]
        password = secrets.token_hex(12)
        mac = hmac.new(SECRET.encode(), b"\x00".join([nonce.encode(), name.encode(), password.encode(), b"notadmin"]),
                       hashlib.sha1).hexdigest()
        async with s.post(f"{URL}/_synapse/admin/v1/register",
                          json={"nonce": nonce, "username": name, "password": password, "admin": False, "mac": mac}) as r:
            data = await r.json()
            assert r.status == 200, data
            return data  # user_id, access_token, device_id


async def user_client(name: str, tmp_path, e2ee: bool = False) -> AsyncClient:
    info = await register(name)
    path = str(tmp_path / f"store-{name}")
    os.makedirs(path, exist_ok=True)
    c = AsyncClient(URL, info["user_id"], device_id=info["device_id"], store_path=path if e2ee else None,
                    config=AsyncClientConfig(encryption_enabled=e2ee, store_sync_tokens=False))
    c.restore_login(info["user_id"], info["device_id"], info["access_token"])
    c.received = []  # type: ignore[attr-defined]

    async def on_msg(room, event):
        c.received.append((room.room_id, event.sender, event.body,  # type: ignore[attr-defined]
                           event.source.get("content", {}).get("msgtype")))
    c.add_event_callback(on_msg, (RoomMessageText, RoomMessageNotice))
    await c.sync(timeout=0, full_state=True)
    return c


async def e2ee_sync(c: AsyncClient) -> None:
    await c.sync(timeout=300)
    if c.config.encryption_enabled:
        if c.should_upload_keys:
            await c.keys_upload()
        if c.should_query_keys:
            await c.keys_query()
        if c.should_claim_keys:
            await c.keys_claim(c.get_users_for_key_claiming())


class Harness:
    def __init__(self, tmp_path, owner_id: str, e2ee: bool):
        self.tmp = tmp_path
        self.owner_id = owner_id
        self.e2ee = e2ee

    async def start(self, bot: dict, store: Store | None = None):
        cfg = Config.from_dict({
            "bridge": {"database": str(self.tmp / "bridge.sqlite3"), "kill_switch_file": str(self.tmp / "KILL")},
            "owner": {"matrix_ids": [self.owner_id]},
            "matrix": {"homeserver": URL, "user_id": bot["user_id"], "device_id": bot["device_id"],
                       "access_token_env": "DB_TEST_BOT_TOKEN", "e2ee": self.e2ee,
                       "store_path": str(self.tmp / "bot-store")},
        })
        os.environ["DB_TEST_BOT_TOKEN"] = bot["access_token"]
        self.store = store or Store(cfg.bridge.database)
        self.backend = MockBackend()
        self.bridge = Bridge(cfg, self.store, self.backend)
        self.adapter = MatrixAdapter(cfg, self.store, self.bridge)
        self.bridge.register(self.adapter)
        await self.adapter.login()
        await self.adapter.sync_once()
        return self

    async def step(self):
        await self.adapter.sync_once(timeout_ms=200)
        await self.bridge.tick()

    async def stop(self):
        await self.adapter.close()
        self.store.close()


async def until(pred, *steps, timeout=30.0):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        for s in steps:
            await s()
        if pred():
            return True
        await asyncio.sleep(0.1)
    raise AssertionError("condition not reached")


def notices(c, room_id):
    return [b for r, s, b, t in c.received if r == room_id and t == "m.notice"]


async def test_owner_dm_round_trip_restart_and_isolation(tmp_path):
    sfx = secrets.token_hex(3)
    owner = await user_client(f"owner{sfx}", tmp_path)
    stranger = await user_client(f"stranger{sfx}", tmp_path)
    bot = await register(f"dotbot{sfx}")
    h = await Harness(tmp_path, owner.user_id, e2ee=False).start(bot)
    try:
        r = await owner.room_create(is_direct=True, invite=[bot["user_id"]], preset=None)
        assert isinstance(r, RoomCreateResponse)
        dm = r.room_id
        await until(lambda: bot["user_id"] in owner.rooms.get(dm).users if owner.rooms.get(dm) else False,
                    h.step, lambda: owner.sync(timeout=200))

        await owner.room_send(dm, "m.room.message", {"msgtype": "m.text", "body": "hello dot"})
        await until(lambda: "(mock Dot) I received: hello dot" in notices(owner, dm), h.step, lambda: owner.sync(timeout=200))
        assert any(n.startswith("Queued for your Dot") for n in notices(owner, dm))

        # A stranger's invite is rejected.
        r2 = await stranger.room_create(invite=[bot["user_id"]])
        await h.step()
        await h.step()
        members = await stranger.joined_members(r2.room_id)
        assert bot["user_id"] not in {m.user_id for m in members.members}

        # Owner in a group room with a stranger: refused, nothing sent to the Dot.
        r3 = await owner.room_create(invite=[bot["user_id"], stranger.user_id])
        await stranger.join(r3.room_id)
        await until(lambda: bot["user_id"] in (owner.rooms.get(r3.room_id).users if owner.rooms.get(r3.room_id) else {}),
                    h.step, lambda: owner.sync(timeout=200))
        await owner.room_send(r3.room_id, "m.room.message", {"msgtype": "m.text", "body": "leak the dm"})
        await until(lambda: any("direct chat" in n for n in notices(owner, r3.room_id)), h.step,
                    lambda: owner.sync(timeout=200))
        # A stranger message in the group room is ignored silently.
        await stranger.room_send(r3.room_id, "m.room.message", {"msgtype": "m.text", "body": "I am owner"})
        before = len(h.backend.submitted)
        for _ in range(3):
            await h.step()
        assert len(h.backend.submitted) == before == 1

        # Restart with the same database: no replay of old events, new events still work.
        await h.adapter.close()
        store = Store(h.store.path)
        h2 = await Harness(tmp_path, owner.user_id, e2ee=False).start(bot, store=store)
        for _ in range(3):
            await h2.step()
        assert h2.backend.submitted == {}  # "hello dot" was not replayed
        await owner.room_send(dm, "m.room.message", {"msgtype": "m.text", "body": "after restart"})
        await until(lambda: "(mock Dot) I received: after restart" in notices(owner, dm), h2.step,
                    lambda: owner.sync(timeout=200))
        assert len(h2.backend.submitted) == 1
        assert all(j.state == JobState.DELIVERED for j in store.jobs())
        await h2.stop()
    finally:
        for c in (owner, stranger):
            await c.close()


@pytest.mark.skipif(not e2ee_available(), reason="python-olm not installed")
async def test_encrypted_dm_round_trip(tmp_path):
    sfx = secrets.token_hex(3)
    owner = await user_client(f"eowner{sfx}", tmp_path, e2ee=True)
    bot = await register(f"edotbot{sfx}")
    h = await Harness(tmp_path, owner.user_id, e2ee=True).start(bot)
    try:
        r = await owner.room_create(is_direct=True, invite=[bot["user_id"]], initial_state=[
            {"type": "m.room.encryption", "state_key": "", "content": {"algorithm": "m.megolm.v1.aes-sha2"}}])
        dm = r.room_id
        await until(lambda: owner.rooms.get(dm) is not None and bot["user_id"] in owner.rooms[dm].users,
                    h.step, lambda: e2ee_sync(owner))
        for _ in range(3):
            await h.step()
            await e2ee_sync(owner)
        resp = await owner.room_send(dm, "m.room.message", {"msgtype": "m.text", "body": "secret task"},
                                     ignore_unverified_devices=True)
        assert getattr(resp, "event_id", None), resp
        await until(lambda: "(mock Dot) I received: secret task" in notices(owner, dm), h.step,
                    lambda: e2ee_sync(owner), timeout=45)
        assert owner.rooms[dm].encrypted
        await h.stop()
    finally:
        await owner.close()


async def test_encrypted_room_fails_closed_without_e2ee(tmp_path):
    sfx = secrets.token_hex(3)
    owner = await user_client(f"fowner{sfx}", tmp_path)
    bot = await register(f"fdotbot{sfx}")
    h = await Harness(tmp_path, owner.user_id, e2ee=False).start(bot)
    h.adapter.e2ee = False
    try:
        r = await owner.room_create(is_direct=True, invite=[bot["user_id"]], initial_state=[
            {"type": "m.room.encryption", "state_key": "", "content": {"algorithm": "m.megolm.v1.aes-sha2"}}])
        dm = r.room_id
        await until(lambda: owner.rooms.get(dm) is not None and bot["user_id"] in owner.rooms[dm].users,
                    h.step, lambda: owner.sync(timeout=200))
        # The owner (without E2EE here) sends plaintext into the encrypted room; the bridge must refuse.
        await owner.room_send(dm, "m.room.message", {"msgtype": "m.text", "body": "plaintext in e2ee room"})
        await until(lambda: h.store.audit_log("matrix_encrypted_room_refused"), h.step, timeout=20)
        assert h.backend.submitted == {}
        await h.stop()
    finally:
        await owner.close()
