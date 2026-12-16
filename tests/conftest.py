from __future__ import annotations

import itertools

import pytest

from dotsbridge.backends.mock import MockBackend
from dotsbridge.config import Config
from dotsbridge.core import Bridge
from dotsbridge.envelope import Envelope, Visibility
from dotsbridge.store import Store

OWNER = "@owner:example.org"
OWNER2 = "@second:example.org"
STRANGER = "@mallory:evil.example"

_ids = itertools.count()


class RecordingAdapter:
    protocol = "matrix"

    def __init__(self):
        self.sent: list[tuple[str, str]] = []
        self.fail = False

    async def send(self, conversation_id: str, text: str) -> None:
        if self.fail:
            raise ConnectionError("adapter down")
        self.sent.append((conversation_id, text))

    def to(self, room: str) -> list[str]:
        return [t for r, t in self.sent if r == room]


class RecordingPublisher:
    protocol = "activitypub"

    def __init__(self):
        self.published: list[tuple[str, str]] = []

    async def publish_reply(self, item: dict, text: str) -> str:
        self.published.append((item["id"], text))
        return f"https://bridge.example/notes/{item['id']}"


class Clock:
    def __init__(self):
        self.t = 1_000_000.0

    def __call__(self) -> float:
        return self.t


def env(body: str, sender: str = OWNER, room: str = "!dm:example.org", members: int = 2,
        event_id: str | None = None, visibility: Visibility = Visibility.PRIVATE) -> Envelope:
    return Envelope(protocol="matrix", sender=sender, conversation_id=room,
                    event_id=event_id or f"$ev{next(_ids)}", body=body, visibility=visibility,
                    facts={"room_members": members})


def make_config(tmp_path, **bridge) -> Config:
    raw = {
        "bridge": {"database": str(tmp_path / "db.sqlite3"), "kill_switch_file": str(tmp_path / "KILL"),
                   "retry_base_seconds": 1, "retry_max_seconds": 4, **bridge},
        "owner": {"matrix_ids": [OWNER, OWNER2]},
    }
    return Config.from_dict(raw)


@pytest.fixture
def setup(tmp_path):
    def _make(backend=None, clock=None, **bridge):
        cfg = make_config(tmp_path, **bridge)
        store = Store(cfg.bridge.database)
        backend = backend or MockBackend()
        bridge_ = Bridge(cfg, store, backend, clock=clock or Clock())
        adapter = RecordingAdapter()
        bridge_.register(adapter)
        publisher = RecordingPublisher()
        bridge_.register_publisher(publisher)
        return bridge_, adapter, publisher, backend
    return _make
