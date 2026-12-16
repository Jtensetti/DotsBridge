"""Minimal in-memory fake of the Gmail API endpoints DotsBridge uses. Test-only."""

from __future__ import annotations

import base64
import email
import itertools

from aiohttp import web

OWNER = "owner@gmail.com"
DOT = "alex@dotmail.com"
GOOD_AUTH = ("mx.google.com; dkim=pass header.i=@dotmail.com header.s=s1 header.b=abc; "
             "spf=pass (google.com: domain of alex@dotmail.com designates 1.2.3.4 as permitted sender) "
             "smtp.mailfrom=alex@dotmail.com; dmarc=pass (p=REJECT sp=REJECT dis=NONE) header.from=dotmail.com")


def b64(s: str) -> str:
    return base64.urlsafe_b64encode(s.encode()).decode().rstrip("=")


class FakeGmail:
    def __init__(self):
        self.ids = itertools.count(1)
        self.messages: dict[str, dict] = {}
        self.drafts: dict[str, str] = {}  # draft id -> message id
        self.requests: list[tuple[str, str]] = []
        self.fail_next: list[int] = []
        self.token_requests = 0

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_post("/token", self.token)
        app.router.add_route("*", "/gmail/v1/users/me/{rest:.*}", self.api)
        return app

    async def token(self, request):
        self.token_requests += 1
        data = await request.post()
        if data.get("refresh_token") != "refresh-ok":
            return web.json_response({"error": "invalid_grant"}, status=400)
        return web.json_response({"access_token": "access-ok", "expires_in": 3600})

    def _msg(self, *, thread, frm, to, subject, body, labels, message_id, in_reply_to="", auth=None, date=0):
        mid = f"m{next(self.ids)}"
        headers = [{"name": "From", "value": frm}, {"name": "To", "value": to}, {"name": "Subject", "value": subject},
                   {"name": "Message-ID", "value": message_id}]
        if in_reply_to:
            headers += [{"name": "In-Reply-To", "value": in_reply_to}, {"name": "References", "value": in_reply_to}]
        if auth is not None:
            headers.append({"name": "Authentication-Results", "value": auth})
        self.messages[mid] = {"id": mid, "threadId": thread or mid, "labelIds": labels,
                              "internalDate": str(date or 1000 + len(self.messages)),
                              "payload": {"mimeType": "text/plain", "headers": headers, "body": {"data": b64(body)}}}
        return self.messages[mid]

    def _from_raw(self, raw: str, labels: list[str]) -> dict:
        parsed = email.message_from_bytes(base64.urlsafe_b64decode(raw + "==="))
        return self._msg(thread=None, frm=parsed["From"], to=parsed["To"], subject=parsed["Subject"],
                         body=parsed.get_payload(), labels=labels, message_id=f"<{next(self.ids)}@mail.gmail.com>")

    def dot_reply(self, thread_id: str, body: str, *, frm=DOT, auth=GOOD_AUTH, references=True):
        ours = next(m for m in self.messages.values() if m["threadId"] == thread_id)
        our_id = next(h["value"] for h in ours["payload"]["headers"] if h["name"] == "Message-ID")
        return self._msg(thread=thread_id, frm=frm, to=OWNER, subject="Re: x", body=body, labels=["INBOX"],
                         message_id=f"<{next(self.ids)}@dotmail.com>", in_reply_to=our_id if references else "",
                         auth=auth, date=10**12)

    def owner_sends_draft(self, draft_id: str) -> None:
        m = self.messages[self.drafts.pop(draft_id)]
        m["labelIds"] = ["SENT"]

    def _headers(self, m):
        return {h["name"].lower(): h["value"] for h in m["payload"]["headers"]}

    async def api(self, request):
        rest = request.match_info["rest"]
        self.requests.append((request.method, rest))
        if request.headers.get("Authorization") != "Bearer access-ok":
            return web.json_response({"error": {"message": "unauthorized"}}, status=401)
        if self.fail_next:
            return web.json_response({"error": {"message": "fail"}}, status=self.fail_next.pop(0))
        if rest == "messages/send" and request.method == "POST":
            m = self._from_raw((await request.json())["raw"], ["SENT"])
            return web.json_response({"id": m["id"], "threadId": m["threadId"]})
        if rest == "drafts" and request.method == "POST":
            m = self._from_raw((await request.json())["message"]["raw"], ["DRAFT"])
            did = f"d{next(self.ids)}"
            self.drafts[did] = m["id"]
            return web.json_response({"id": did, "message": {"id": m["id"], "threadId": m["threadId"]}})
        if rest == "drafts" and request.method == "GET":
            q = request.query.get("q", "")
            token = q.split('"')[1] if '"' in q else ""
            hits = [{"id": d} for d, mid in self.drafts.items() if token in self._headers(self.messages[mid])["subject"]]
            return web.json_response({"drafts": hits} if hits else {})
        if rest.startswith("drafts/"):
            did = rest.split("/")[1]
            if request.method == "DELETE":
                self.drafts.pop(did, None)
                return web.Response(status=204)
            return web.json_response({"id": did, "message": self.messages[self.drafts[did]]})
        if rest == "messages" and request.method == "GET":
            q = request.query.get("q", "")
            assert "in:sent" in q and '"db-' in q, f"unexpected inbox search {q!r}"
            token = q.split('"')[1]
            hits = [{"id": m["id"]} for m in self.messages.values()
                    if "SENT" in m["labelIds"] and token in self._headers(m)["subject"]]
            return web.json_response({"messages": hits} if hits else {})
        if rest.startswith("messages/"):
            return web.json_response(self.messages[rest.split("/")[1]])
        if rest.startswith("threads/"):
            tid = rest.split("/")[1]
            msgs = sorted((m for m in self.messages.values() if m["threadId"] == tid), key=lambda m: int(m["internalDate"]))
            return web.json_response({"id": tid, "messages": msgs})
        return web.json_response({"error": {"message": "not found"}}, status=404)
