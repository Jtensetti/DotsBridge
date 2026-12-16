"""Owner-only Matrix adapter built on matrix-nio (client-server API + sync).

Security properties:
- Only invites from configured owner MXIDs are accepted; all others are rejected.
- Tasks are only taken from rooms whose joined members are exactly {bridge, owner}.
- Own events and m.notice messages are ignored (loop prevention); event IDs are de-duplicated
  by the core and the sync token is persisted, so restarts neither replay nor skip events.
- The first start skips room backlog: only messages sent after the bridge joined are tasks.
- Encrypted rooms are handled with nio's Olm/Megolm support when `matrix.e2ee = true` and
  python-olm is installed; otherwise they fail closed (the bridge leaves and tells nobody
  anything over an unencrypted channel). Owner devices are trusted on first use; devices of
  any other user are never trusted.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from nio import (AsyncClient, AsyncClientConfig, InviteMemberEvent, JoinedMembersResponse, MatrixRoom,
                 MegolmEvent, RoomMessageText, SyncResponse)

from ..config import Config, secret
from ..envelope import Envelope, Visibility
from ..store import Store

if TYPE_CHECKING:
    from ..core import Bridge

log = logging.getLogger("dotsbridge.matrix")
MAX_OUT = 30_000


def e2ee_available() -> bool:
    try:
        import olm  # noqa: F401
        return True
    except ImportError:
        return False


class MatrixAdapter:
    protocol = "matrix"

    def __init__(self, config: Config, store: Store, bridge: "Bridge", client: AsyncClient | None = None):
        self.cfg = config
        self.mx = config.matrix
        self.store = store
        self.bridge = bridge
        self.owners = set(config.owner.matrix_ids)
        self.e2ee = self.mx.e2ee and e2ee_available()
        if self.mx.e2ee and not self.e2ee:
            log.error("matrix.e2ee=true but python-olm is not installed: encrypted rooms will fail closed")
        self.client = client or AsyncClient(
            self.mx.homeserver, self.mx.user_id, device_id=self.mx.device_id,
            store_path=self.mx.store_path if self.e2ee else None,
            config=AsyncClientConfig(encryption_enabled=self.e2ee, store_sync_tokens=False,
                                     pickle_key=secret(self.mx.store_key_env) or "DEFAULT_KEY"),
        )
        self.client.add_event_callback(self._on_invite, InviteMemberEvent)
        self.client.add_event_callback(self._on_message, RoomMessageText)
        self.client.add_event_callback(self._on_undecryptable, MegolmEvent)
        self._started = False

    # ------------------------------------------------------------------ lifecycle
    async def login(self) -> None:
        token = secret(self.mx.access_token_env)
        if not token:
            raise RuntimeError(f"Matrix access token missing: set ${self.mx.access_token_env}")
        if self.e2ee:
            import os
            os.makedirs(self.mx.store_path, exist_ok=True)
        self.client.restore_login(self.mx.user_id, self.mx.device_id, token)

    async def run(self, stop: asyncio.Event) -> None:
        await self.login()
        token = self.store.get("matrix:next_batch")
        if token is None:
            # First start: establish a sync position and skip existing backlog.
            resp = await self.client.sync(timeout=0, full_state=True)
            if not isinstance(resp, SyncResponse):
                raise RuntimeError(f"initial sync failed: {resp}")
            token = resp.next_batch
            self.store.put("matrix:next_batch", token)
            self.store.audit("matrix_backlog_skipped")
        self._started = True
        backoff = 1.0
        while not stop.is_set():
            resp = await self.client.sync(timeout=30_000, since=token, full_state=False)
            if not isinstance(resp, SyncResponse):
                log.warning("sync failed: %s", resp)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60)
                continue
            backoff = 1.0
            token = resp.next_batch
            self.store.put("matrix:next_batch", token)
            if self.e2ee:
                await self._e2ee_maintenance()

    async def sync_once(self, timeout_ms: int = 0) -> None:
        """Single sync step (used by tests and tools)."""
        token = self.store.get("matrix:next_batch")
        resp = await self.client.sync(timeout=timeout_ms, since=token, full_state=token is None)
        if isinstance(resp, SyncResponse):
            self.store.put("matrix:next_batch", resp.next_batch)
            if self.e2ee:
                await self._e2ee_maintenance()
        self._started = True

    async def close(self) -> None:
        await self.client.close()

    async def _e2ee_maintenance(self) -> None:
        c = self.client
        if c.should_upload_keys:
            await c.keys_upload()
        if c.should_query_keys:
            await c.keys_query()
        if c.should_claim_keys:
            await c.keys_claim(c.get_users_for_key_claiming())
        # Trust-on-first-use for the owners' devices only.
        for owner in self.owners:
            for device in c.device_store.active_user_devices(owner):
                if not device.verified and not device.blacklisted:
                    c.verify_device(device)
                    self.store.audit("matrix_owner_device_trusted", user=owner, device=device.id)

    # ------------------------------------------------------------------- inbound
    async def _on_invite(self, room: MatrixRoom, event: InviteMemberEvent) -> None:
        if event.state_key != self.client.user_id or event.membership != "invite":
            return
        if event.sender in self.owners:
            await self.client.join(room.room_id)
            self.store.audit("matrix_invite_accepted", room=room.room_id)
        else:
            await self.client.room_leave(room.room_id)
            self.store.audit("matrix_invite_rejected")

    async def _on_message(self, room: MatrixRoom, event: RoomMessageText) -> None:
        if event.sender == self.client.user_id:
            return
        if event.source.get("content", {}).get("msgtype") == "m.notice":
            return  # bots (including other bridges) talk in notices; never act on them
        if event.source.get("content", {}).get("m.relates_to", {}).get("rel_type") == "m.replace":
            return  # edits are not new tasks
        if event.sender not in self.owners:
            # Not an owner: still record the event ID so a later room change cannot replay it.
            self.store.mark_seen(self.protocol, event.event_id)
            return
        if room.encrypted and not self.e2ee:
            await self._fail_closed(room)
            return
        members = await self._verified_members(room.room_id)
        env = Envelope(
            protocol=self.protocol, sender=event.sender, conversation_id=room.room_id,
            event_id=event.event_id, body=event.body or "", visibility=Visibility.PRIVATE,
            timestamp=event.server_timestamp / 1000,
            facts={"room_members": len(members) if members is not None and members >= {self.client.user_id, event.sender} else -1,
                   "encrypted": room.encrypted},
        )
        await self.bridge.handle(env)

    async def _on_undecryptable(self, room: MatrixRoom, event: MegolmEvent) -> None:
        self.store.audit("matrix_undecryptable", room=room.room_id)
        if event.sender in self.owners and self.e2ee:
            try:
                await self.client.request_room_key(event)
            except Exception as e:  # noqa: BLE001
                log.info("room key request failed: %s", e)

    async def _verified_members(self, room_id: str) -> set[str] | None:
        """Ask the homeserver (not the local cache) who is joined."""
        resp = await self.client.joined_members(room_id)
        if not isinstance(resp, JoinedMembersResponse):
            return None
        return {m.user_id for m in resp.members}

    async def _fail_closed(self, room: MatrixRoom) -> None:
        self.store.audit("matrix_encrypted_room_refused", room=room.room_id)
        log.warning("encrypted room %s refused: E2EE not enabled; leaving", room.room_id)
        await self.client.room_leave(room.room_id)

    # ------------------------------------------------------------------ outbound
    async def send(self, conversation_id: str, text: str) -> None:
        if len(text) > MAX_OUT:
            text = text[:MAX_OUT] + "\n[…truncated]"
        room = self.client.rooms.get(conversation_id)
        if room is not None and room.encrypted and not self.e2ee:
            raise RuntimeError("refusing to send into an encrypted room without E2EE")
        resp = await self.client.room_send(
            conversation_id, "m.room.message", {"msgtype": "m.notice", "body": text},
            ignore_unverified_devices=False if room is None else self._owner_only_room(room),
        )
        if getattr(resp, "event_id", None) is None:
            raise RuntimeError(f"Matrix send failed: {resp}")

    def _owner_only_room(self, room: MatrixRoom) -> bool:
        # Allow sending despite unverified devices only when every other member is an owner
        # (whose devices we trust on first use). Never in shared rooms.
        others = set(room.users) - {self.client.user_id}
        return bool(others) and others <= self.owners
