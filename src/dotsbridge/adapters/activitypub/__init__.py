"""ActivityPub adapter: a disclosed AI actor whose public interactions are owner-approved.

- WebFinger, NodeInfo, actor (type Service), inbox (actor and shared), outbox, followers count.
- Inbound POSTs must carry a valid HTTP signature covering (request-target), host, date and
  digest; the signing key must belong to the activity's actor; Date must be fresh; activity IDs
  and signatures are de-duplicated (replay protection).
- Follow is accepted (configurable); Undo(Follow) removes the follower.
- Create(Note) that mentions the actor or replies to one of its notes becomes an *untrusted
  item* for the owner. Nothing is sent to the Dot or published without explicit owner approval.
- Remote fetches go through SafeFetcher (https only, public IPs only, no redirects, bounded).
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import json
import logging
import re
import secrets
import time
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from aiohttp import web

from ...config import Config, secret
from ...store import Store
from .httpsig import SignatureError, load_or_create_key, parse_signature, public_pem, sign_request, verify_request
from .safefetch import FetchError, SafeFetcher

if TYPE_CHECKING:
    from ...core import Bridge

log = logging.getLogger("dotsbridge.activitypub")
AS_PUBLIC = "https://www.w3.org/ns/activitystreams#Public"
AS_CONTEXT = ["https://www.w3.org/ns/activitystreams", "https://w3id.org/security/v1"]
AP_TYPES = ("application/activity+json", 'application/ld+json; profile="https://www.w3.org/ns/activitystreams"')

SCHEMA = """
CREATE TABLE IF NOT EXISTS ap_followers (actor TEXT PRIMARY KEY, inbox TEXT NOT NULL, since REAL NOT NULL);
CREATE TABLE IF NOT EXISTS ap_notes (id TEXT PRIMARY KEY, json TEXT NOT NULL, published REAL NOT NULL,
  public INTEGER NOT NULL);
"""


def html_to_text(content: str) -> str:
    text = re.sub(r"(?i)<br\s*/?>|</p>", "\n", content or "")
    text = re.sub(r"<[^>]+>", "", text)
    return html.unescape(text).strip()


def _ids(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (str, dict)):
        value = [value]
    return [v if isinstance(v, str) else v.get("id", "") for v in value if v]


class ActivityPubAdapter:
    protocol = "activitypub"

    def __init__(self, config: Config, store: Store, bridge: "Bridge | None", clock=time.time,
                 fetcher: SafeFetcher | None = None):
        self.cfg = config.activitypub
        self.store = store
        self.bridge = bridge
        self.clock = clock
        self.base = f"{self.cfg.scheme}://{self.cfg.domain}"
        self.actor_id = f"{self.base}/users/{self.cfg.username}"
        self.key_id = self.actor_id + "#main-key"
        self.key = load_or_create_key(secret(self.cfg.private_key_env), self.cfg.private_key_file)
        self.fetcher = fetcher or SafeFetcher(allow_private=self.cfg.allow_private_networks)
        self.store.db.executescript(SCHEMA)
        self._tasks: set[asyncio.Task] = set()

    # ------------------------------------------------------------------ documents
    def actor(self) -> dict:
        u = self.actor_id
        return {
            "@context": AS_CONTEXT, "id": u, "type": "Service", "preferredUsername": self.cfg.username,
            "name": self.cfg.display_name,
            "summary": "<p>Automated account: an AI assistant (an OpenAI Dot) bridged by DotsBridge. "
                       "It never acts on mentions by itself; its owner reviews every reply before it is posted.</p>",
            "inbox": u + "/inbox", "outbox": u + "/outbox", "followers": u + "/followers",
            "endpoints": {"sharedInbox": self.base + "/inbox"},
            "manuallyApprovesFollowers": not self.cfg.auto_accept_follows, "discoverable": False,
            "indexable": False,
            "attachment": [{"type": "PropertyValue", "name": "AI", "value": "Automated AI assistant"}],
            "publicKey": {"id": self.key_id, "owner": u, "publicKeyPem": public_pem(self.key)},
        }

    def app(self) -> web.Application:
        app = web.Application(client_max_size=self.cfg.max_body_bytes)
        r = app.router
        u = f"/users/{self.cfg.username}"
        r.add_get("/.well-known/webfinger", self.webfinger)
        r.add_get("/.well-known/nodeinfo", self.nodeinfo_links)
        r.add_get("/nodeinfo/2.0", self.nodeinfo)
        r.add_get(u, self.get_actor)
        r.add_get(u + "/outbox", self.outbox)
        r.add_get(u + "/followers", self.followers)
        r.add_get("/notes/{nid}", self.get_note)
        r.add_post(u + "/inbox", self.inbox)
        r.add_post("/inbox", self.inbox)
        return app

    @staticmethod
    def _json(data: dict, status: int = 200, ctype: str = "application/activity+json") -> web.Response:
        return web.Response(body=json.dumps(data), status=status, content_type=ctype.split(";")[0])

    async def webfinger(self, request: web.Request) -> web.Response:
        res = request.query.get("resource", "")
        if res not in (f"acct:{self.cfg.username}@{self.cfg.domain}", self.actor_id):
            return web.json_response({"error": "not found"}, status=404)
        return self._json({"subject": f"acct:{self.cfg.username}@{self.cfg.domain}", "aliases": [self.actor_id],
                           "links": [{"rel": "self", "type": "application/activity+json", "href": self.actor_id}]},
                          ctype="application/jrd+json")

    async def nodeinfo_links(self, request):
        return web.json_response({"links": [{"rel": "http://nodeinfo.diaspora.software/ns/schema/2.0",
                                             "href": self.base + "/nodeinfo/2.0"}]})

    async def nodeinfo(self, request):
        from ... import __version__
        return web.json_response({
            "version": "2.0", "software": {"name": "dotsbridge", "version": __version__},
            "protocols": ["activitypub"], "services": {"inbound": [], "outbound": []},
            "openRegistrations": False, "usage": {"users": {"total": 1}, "localPosts": self._note_count()},
            "metadata": {"automated": True, "ai_disclosure": "Bridged AI assistant; replies are owner-approved"}})

    async def get_actor(self, request):
        return self._json(self.actor())

    def _note_count(self) -> int:
        return self.store.db.execute("SELECT COUNT(*) FROM ap_notes WHERE public=1").fetchone()[0]

    async def outbox(self, request):
        rows = self.store.db.execute("SELECT json FROM ap_notes WHERE public=1 ORDER BY published DESC LIMIT 20")
        items = [self._create_for(json.loads(r[0])) for r in rows]
        return self._json({"@context": AS_CONTEXT[0], "id": self.actor_id + "/outbox", "type": "OrderedCollection",
                           "totalItems": self._note_count(), "orderedItems": items})

    async def followers(self, request):
        n = self.store.db.execute("SELECT COUNT(*) FROM ap_followers").fetchone()[0]
        return self._json({"@context": AS_CONTEXT[0], "id": self.actor_id + "/followers",
                           "type": "OrderedCollection", "totalItems": n})

    async def get_note(self, request):
        nid = f"{self.base}/notes/{request.match_info['nid']}"
        row = self.store.db.execute("SELECT json FROM ap_notes WHERE id=? AND public=1", (nid,)).fetchone()
        if not row:
            return web.json_response({"error": "not found"}, status=404)
        return self._json(json.loads(row[0]))

    # --------------------------------------------------------------------- inbox
    async def inbox(self, request: web.Request) -> web.Response:
        body = await request.read()
        if len(body) > self.cfg.max_body_bytes:
            return web.Response(status=413)
        try:
            activity = json.loads(body)
            assert isinstance(activity, dict)
        except (ValueError, AssertionError):
            return web.Response(status=400, text="bad json")
        try:
            actor = await self._verify(request, body, activity)
        except (SignatureError, FetchError) as e:
            self.store.audit("ap_inbox_rejected", reason=str(e)[:100])
            return web.Response(status=401, text="signature rejected")
        aid = activity.get("id")
        if not isinstance(aid, str) or not self._same_origin(aid, actor["id"]):
            return web.Response(status=400, text="activity id must be on the actor's origin")
        if not self.store.mark_seen("ap-activity", aid):
            return web.Response(status=202)  # duplicate delivery
        try:
            await self._dispatch(activity, actor)
        except Exception:  # noqa: BLE001
            log.exception("inbox handling failed")
            return web.Response(status=500)
        return web.Response(status=202)

    async def _verify(self, request: web.Request, body: bytes, activity: dict) -> dict:
        params = parse_signature(request.headers.get("Signature", ""))
        sig_hash = hashlib.sha256(params["signature"].encode()).hexdigest()
        key_url = params["keyId"]
        claimed = activity.get("actor")
        claimed = claimed.get("id") if isinstance(claimed, dict) else claimed
        if not isinstance(claimed, str) or not self._same_origin(claimed, key_url):
            raise SignatureError("key is not on the activity actor's origin")
        doc = await self.fetch_signed(key_url.split("#", 1)[0])
        if "publicKeyPem" in doc:  # a standalone key document (e.g. GoToSocial's /main-key)
            pk = doc
            actor = doc if doc.get("id") == claimed else await self.fetch_signed(claimed)
        else:  # the actor document itself (e.g. Mastodon's actor#main-key)
            actor = doc
            pk = actor.get("publicKey") or {}
            if isinstance(pk, list):
                pk = next((k for k in pk if isinstance(k, dict) and k.get("id") == key_url), {})
        if pk.get("id") != key_url or pk.get("owner") != claimed or actor.get("id") != claimed:
            raise SignatureError("key owner mismatch")
        verify_request(request.method, request.path_qs, dict(request.headers), body, pk.get("publicKeyPem", ""),
                       params, now=self.clock(), max_skew=self.cfg.signature_max_skew_seconds)
        if not self.store.mark_seen("ap-signature", sig_hash):
            raise SignatureError("replayed signature")
        return actor

    @staticmethod
    def _same_origin(a: str, b: str) -> bool:
        pa, pb = urlsplit(a), urlsplit(b)
        return (pa.scheme, pa.netloc) == (pb.scheme, pb.netloc)

    async def _dispatch(self, activity: dict, actor: dict) -> None:
        kind = activity.get("type")
        obj = activity.get("object")
        if kind == "Follow" and _ids(obj) == [self.actor_id]:
            inbox = actor.get("inbox")
            if not isinstance(inbox, str):
                return
            self.store.audit("ap_follow", accepted=self.cfg.auto_accept_follows)
            if self.cfg.auto_accept_follows:
                self.store.db.execute("INSERT OR REPLACE INTO ap_followers(actor, inbox, since) VALUES (?,?,?)",
                                      (actor["id"], inbox, self.clock()))
                accept = {"@context": AS_CONTEXT[0], "id": f"{self.base}/activities/{secrets.token_hex(8)}",
                          "type": "Accept", "actor": self.actor_id, "object": activity}
                self._background(self.deliver(inbox, accept))
        elif kind == "Undo" and isinstance(obj, dict) and obj.get("type") == "Follow":
            if obj.get("actor") in (actor["id"], {"id": actor["id"]}):
                self.store.db.execute("DELETE FROM ap_followers WHERE actor=?", (actor["id"],))
        elif kind == "Create" and isinstance(obj, dict) and obj.get("type") == "Note":
            await self._on_note(activity, obj, actor)
        else:
            self.store.audit("ap_ignored", type=str(kind)[:40])

    async def _on_note(self, activity: dict, note: dict, actor: dict) -> None:
        if note.get("attributedTo") not in (actor["id"], {"id": actor["id"]}):
            self.store.audit("ap_note_rejected", reason="attributedTo mismatch")
            return
        if not isinstance(note.get("id"), str) or not self._same_origin(note["id"], actor["id"]):
            self.store.audit("ap_note_rejected", reason="note id origin")
            return
        recipients = set(_ids(note.get("to")) + _ids(note.get("cc")))
        mentioned = any(t.get("type") == "Mention" and t.get("href") == self.actor_id
                        for t in note.get("tag", []) or [] if isinstance(t, dict))
        reply_to_us = isinstance(note.get("inReplyTo"), str) and note["inReplyTo"].startswith(self.base + "/notes/")
        if not (self.actor_id in recipients or mentioned or reply_to_us):
            return  # not addressed to us
        public = AS_PUBLIC in recipients or "as:Public" in recipients or "Public" in recipients
        handle = f"@{actor.get('preferredUsername', '?')}@{urlsplit(actor['id']).netloc}"
        if self.bridge is None:
            return
        await self.bridge.handle_untrusted(
            protocol=self.protocol, source=f"{handle} ({actor['id']})", event_id=note["id"],
            body=html_to_text(str(note.get("content", ""))),
            meta={"note": note["id"], "actor": actor["id"], "inbox": actor.get("inbox"), "handle": handle,
                  "public": public})

    # ------------------------------------------------------------------ outbound
    async def fetch_signed(self, url: str) -> dict:
        headers = sign_request("GET", url, self.key, self.key_id)
        headers.pop("Host", None)
        return await self.fetcher.get_json(url, headers)

    async def deliver(self, inbox: str, activity: dict, attempts: int = 3) -> bool:
        body = json.dumps(activity).encode()
        for i in range(attempts):
            headers = sign_request("POST", inbox, self.key, self.key_id, body=body)
            headers.pop("Host", None)
            headers["Content-Type"] = "application/activity+json"
            try:
                status, _ = await self.fetcher.request("POST", inbox, headers, body)
                if status < 300:
                    self.store.audit("ap_delivered", type=activity.get("type"), status=status)
                    return True
                if 400 <= status < 500 and status != 429:
                    break
            except FetchError as e:
                log.info("delivery to %s failed: %s", inbox, e)
            await asyncio.sleep(2 ** i)
        self.store.audit("ap_delivery_failed", type=activity.get("type"))
        return False

    def _create_for(self, note: dict) -> dict:
        return {"@context": AS_CONTEXT[0], "id": note["id"] + "/activity", "type": "Create", "actor": self.actor_id,
                "published": note["published"], "to": note["to"], "cc": note.get("cc", []), "object": note}

    async def publish_reply(self, item: dict, text: str) -> str:
        """Called by the core only after the owner's explicit !publish."""
        meta = item["meta"]
        inbox = meta.get("inbox")
        if not inbox:
            raise RuntimeError("no inbox for the original author")
        nid = f"{self.base}/notes/{secrets.token_hex(8)}"
        public = bool(meta.get("public"))
        content = (f'<p><span class="h-card"><a href="{html.escape(meta["actor"])}" class="u-url mention">'
                   f'{html.escape(meta.get("handle", ""))}</a></span> '
                   + "<br>".join(html.escape(line) for line in text.splitlines()) + "</p>")
        note = {
            "@context": AS_CONTEXT[0], "id": nid, "type": "Note", "attributedTo": self.actor_id,
            "inReplyTo": meta["note"], "content": content,
            "published": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.clock())),
            "to": [meta["actor"]] + ([AS_PUBLIC] if public else []),
            "cc": [self.actor_id + "/followers"] if public else [],
            "tag": [{"type": "Mention", "href": meta["actor"], "name": meta.get("handle", "")}],
        }
        self.store.db.execute("INSERT INTO ap_notes(id, json, published, public) VALUES (?,?,?,?)",
                              (nid, json.dumps(note), self.clock(), int(public)))
        if not await self.deliver(inbox, self._create_for(note)):
            raise RuntimeError("delivery to the author's inbox failed")
        return nid

    # ------------------------------------------------------------------ lifecycle
    def _background(self, coro) -> None:
        t = asyncio.create_task(coro)
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)

    async def run(self, stop: asyncio.Event) -> None:
        runner = web.AppRunner(self.app())
        await runner.setup()
        site = web.TCPSite(runner, self.cfg.listen_host, self.cfg.listen_port)
        await site.start()
        log.info("ActivityPub listening on %s:%s as %s", self.cfg.listen_host, self.cfg.listen_port, self.actor_id)
        try:
            await stop.wait()
        finally:
            await runner.cleanup()
            await self.fetcher.close()
