"""Dotmail backend through the owner's own Gmail account (official Gmail API, OAuth).

The owner's ChatGPT sign-in address must be this Gmail address: Dots only accept email tasks
from the owner. The bridge never spoofs a sender: Gmail sends the message as the authenticated
owner, so SPF/DKIM/DMARC are Gmail's own.

Reads are limited to threads the bridge itself created. Within such a thread, a message counts
as the Dot's reply only if:
  * the From address is exactly the configured Dot address,
  * Gmail's Authentication-Results show dkim=pass for the Dot's domain and dmarc=pass,
  * it references our outgoing message (In-Reply-To/References), and
  * it is newer than our message.
Anything else (other people replying in the thread, forged From) is never forwarded.

Modes: "draft" (default; the owner presses Send in Gmail, i.e. an explicit owner approval per
task) or "send" (only after the live test showed Dotmail accepts API-sent mail).
"""

from __future__ import annotations

import base64
import email.utils
import html
import re
import time
from email.message import EmailMessage

import aiohttp

from ..config import GmailConfig, secret
from ..store import Job
from .base import PermanentError, Reply, SubmitResult, TransientError

SCOPES = ["https://www.googleapis.com/auth/gmail.compose", "https://www.googleapis.com/auth/gmail.readonly"]


def _addr(header: str) -> str:
    return email.utils.parseaddr(header or "")[1].strip().lower()


def _domain(address: str) -> str:
    return address.rsplit("@", 1)[-1].lower()


def auth_verdict(headers: dict[str, str], dot_address: str, auth_domain: str = "") -> tuple[bool, str]:
    """Check Gmail's own Authentication-Results for a message claiming to be from the Dot."""
    domain = (auth_domain or _domain(dot_address)).lower()
    results = headers.get("authentication-results", "")
    if not results.lower().lstrip().startswith("mx.google.com"):
        return False, "no Gmail Authentication-Results"
    low = results.lower()
    dkim_ok = any(
        m.group(2).lstrip("@").split("@")[-1] == domain or m.group(2).lstrip("@") == domain
        for m in re.finditer(r"dkim=pass\s+header\.(i|d)=([^\s;]+)", low)
    )
    if not dkim_ok:
        return False, "dkim does not pass for the Dot's domain"
    if not re.search(r"dmarc=pass\b[^;]*header\.from=" + re.escape(domain) + r"\b", low):
        return False, "dmarc does not pass for the Dot's domain"
    return True, "dkim+dmarc pass"


def strip_quoted(text: str) -> str:
    """Drop the quoted original from a reply (">" lines and the "On ... wrote:" tail)."""
    out = []
    lines = text.splitlines()
    for i, line in enumerate(lines):
        joined = line + " " + (lines[i + 1] if i + 1 < len(lines) else "")
        if re.match(r"^\s*On .{3,200} wrote:\s*$", line) or re.match(r"^-{2,}\s*Original Message", line, re.I) \
                or (re.match(r"^\s*On \S", line) and re.match(r"^\s*On .{3,300} wrote:\s*$", joined)):
            break
        if line.lstrip().startswith(">"):
            continue
        out.append(line)
    return "\n".join(out).strip()


def _decode(data: str) -> str:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", "replace")


def plain_body(payload: dict) -> str:
    """Prefer text/plain; fall back to crudely stripped text/html. No attachments in the MVP."""
    def walk(part):
        yield part
        for p in part.get("parts", []) or []:
            yield from walk(p)
    plain = html_ = None
    for part in walk(payload):
        if part.get("filename"):
            continue
        data = (part.get("body") or {}).get("data")
        if not data:
            continue
        if part.get("mimeType") == "text/plain" and plain is None:
            plain = _decode(data)
        elif part.get("mimeType") == "text/html" and html_ is None:
            html_ = _decode(data)
    if plain is not None:
        return plain
    if html_ is not None:
        return html.unescape(re.sub(r"<[^>]+>", " ", re.sub(r"(?is)<(script|style).*?</\1>", "", html_)))
    return ""


class GmailBackend:
    name = "gmail"

    def __init__(self, cfg: GmailConfig, client_id: str, client_secret: str, refresh_token: str,
                 session: aiohttp.ClientSession | None = None):
        if not (cfg.owner_address and cfg.dot_address):
            raise PermanentError("gmail.owner_address and gmail.dot_address are required")
        self.cfg = cfg
        self.client_id, self.client_secret, self.refresh_token = client_id, client_secret, refresh_token
        self._session = session
        self._token: str | None = None
        self._token_exp = 0.0

    @classmethod
    def from_config(cls, cfg: GmailConfig) -> "GmailBackend":
        vals = [secret(cfg.client_id_env), secret(cfg.client_secret_env), secret(cfg.refresh_token_env)]
        if not all(vals):
            raise SystemExit("Gmail credentials missing: run `dotsbridge gmail-auth` and set the env vars")
        return cls(cfg, *vals)  # type: ignore[arg-type]

    @property
    def session(self) -> aiohttp.ClientSession:
        if self._session is None:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30))
        return self._session

    async def close(self) -> None:
        if self._session:
            await self._session.close()

    # ------------------------------------------------------------------ HTTP
    async def _access_token(self) -> str:
        if self._token and time.time() < self._token_exp - 60:
            return self._token
        data = {"client_id": self.client_id, "client_secret": self.client_secret,
                "refresh_token": self.refresh_token, "grant_type": "refresh_token"}
        try:
            async with self.session.post(self.cfg.token_url, data=data) as r:
                body = await r.json(content_type=None)
                if r.status >= 500:
                    raise TransientError(f"token endpoint {r.status}")
                if r.status != 200:
                    raise PermanentError(f"OAuth refresh rejected ({r.status}); re-run gmail-auth")
        except aiohttp.ClientError as e:
            raise TransientError(f"token endpoint: {type(e).__name__}") from e
        self._token = body["access_token"]
        self._token_exp = time.time() + int(body.get("expires_in", 3600))
        return self._token

    async def _api(self, method: str, path: str, **kw) -> dict:
        for attempt in (1, 2):
            headers = {"Authorization": f"Bearer {await self._access_token()}"}
            try:
                async with self.session.request(method, self.cfg.api_base + path, headers=headers, **kw) as r:
                    if r.status == 401 and attempt == 1:
                        self._token = None
                        continue
                    if r.status == 429 or r.status >= 500:
                        raise TransientError(f"Gmail {r.status}")
                    if r.status == 204:
                        return {}
                    body = await r.json(content_type=None)
                    if r.status >= 400:
                        msg = (body.get("error") or {}).get("message", "") if isinstance(body, dict) else ""
                        raise PermanentError(f"Gmail {r.status}: {msg[:200]}")
                    return body
            except aiohttp.ClientError as e:
                raise TransientError(f"Gmail: {type(e).__name__}") from e
        raise PermanentError("Gmail authorization failed")

    # -------------------------------------------------------------- backend
    def _subject(self, job: Job) -> str:
        return f"{self.cfg.subject_prefix} {job.correlation_id}"

    def _compose(self, job: Job) -> str:
        msg = EmailMessage()
        msg["From"] = self.cfg.owner_address
        msg["To"] = self.cfg.dot_address
        msg["Subject"] = self._subject(job)
        msg["X-DotsBridge-Correlation"] = job.correlation_id
        msg.set_content(
            f"{job.body}\n\n--\nSent by me through DotsBridge (correlation {job.correlation_id}). "
            "Please reply in this thread, only to me."
        )
        return base64.urlsafe_b64encode(msg.as_bytes()).decode()

    async def _find_existing(self, job: Job) -> dict | None:
        """Idempotency: was this job already sent or drafted (e.g. before a crash)?"""
        q = f'subject:"{job.correlation_id}"'
        if self.cfg.mode == "draft":
            res = await self._api("GET", "/gmail/v1/users/me/drafts", params={"q": q, "maxResults": "5"})
            for d in res.get("drafts", []):
                full = await self._api("GET", f"/gmail/v1/users/me/drafts/{d['id']}", params={"format": "metadata"})
                if self._subject(job) in _headers(full["message"]).get("subject", ""):
                    return {"draft_id": d["id"], "thread_id": full["message"]["threadId"]}
        res = await self._api("GET", "/gmail/v1/users/me/messages",
                              params={"q": q + " in:sent", "maxResults": "5"})
        for m in res.get("messages", []):
            meta = await self._api("GET", f"/gmail/v1/users/me/messages/{m['id']}", params={"format": "metadata"})
            if self._subject(job) in _headers(meta).get("subject", ""):
                return {"message_id": m["id"], "thread_id": meta["threadId"]}
        return None

    async def submit(self, job: Job) -> SubmitResult:
        existing = await self._find_existing(job)
        if existing:
            return SubmitResult(ref=existing)
        raw = self._compose(job)
        if self.cfg.mode == "draft":
            d = await self._api("POST", "/gmail/v1/users/me/drafts", json={"message": {"raw": raw}})
            return SubmitResult(
                ref={"draft_id": d["id"], "thread_id": d["message"]["threadId"]},
                notice=f"a draft to your Dot is waiting in your Gmail (subject \"{self._subject(job)}\"). "
                       "Open it and press Send to approve.")
        m = await self._api("POST", "/gmail/v1/users/me/messages/send", json={"raw": raw})
        return SubmitResult(ref={"message_id": m["id"], "thread_id": m["threadId"]})

    async def poll(self, jobs: list[Job]) -> list[Reply]:
        replies: list[Reply] = []
        for job in jobs:
            thread_id = job.backend_ref.get("thread_id")
            if not thread_id:
                continue
            thread = await self._api("GET", f"/gmail/v1/users/me/threads/{thread_id}", params={"format": "full"})
            r = self._reply_in_thread(job, thread)
            if r:
                replies.append(r)
        return replies

    def _reply_in_thread(self, job: Job, thread: dict) -> Reply | None:
        ours = None
        rejected: Reply | None = None
        for msg in thread.get("messages", []):
            h = _headers(msg)
            if ours is None:
                if "SENT" in msg.get("labelIds", []) and self._subject(job) in h.get("subject", "") \
                        and _addr(h.get("from", "")) == self.cfg.owner_address.lower():
                    ours = (h.get("message-id", ""), int(msg.get("internalDate", 0)))
                continue
            if _addr(h.get("from", "")) != self.cfg.dot_address.lower():
                continue  # third parties replying in the thread are never forwarded
            refs = h.get("in-reply-to", "") + " " + h.get("references", "")
            if ours[0] and ours[0] not in refs:
                rejected = Reply(job.correlation_id, "", verified=False, reason="does not reference our message")
                continue
            if int(msg.get("internalDate", 0)) < ours[1]:
                continue
            ok, reason = auth_verdict(h, self.cfg.dot_address, self.cfg.dot_auth_domain)
            if not ok:
                rejected = Reply(job.correlation_id, "", verified=False, reason=reason)
                continue
            body = strip_quoted(plain_body(msg.get("payload", {})))
            return Reply(job.correlation_id, body, {"message_id": msg["id"], "thread_id": thread.get("id")},
                         verified=True, reason=reason)
        return rejected

    async def cancel(self, job: Job) -> None:
        draft = job.backend_ref.get("draft_id")
        if draft:
            try:
                await self._api("DELETE", f"/gmail/v1/users/me/drafts/{draft}")
            except PermanentError:
                pass  # already sent or deleted by the owner


def _headers(msg: dict) -> dict[str, str]:
    """First occurrence wins. Gmail prepends its own Authentication-Results at the top; a sender
    can append a fake one further down, which must never override Gmail's verdict."""
    out: dict[str, str] = {}
    for h in (msg.get("payload") or {}).get("headers", []):
        out.setdefault(h["name"].lower(), h["value"])
    return out


def oauth_consent_flow(cfg: GmailConfig) -> int:
    """Loopback OAuth consent (PKCE + state). Writes the refresh token to a 0600 file."""
    import hashlib
    import http.server
    import json
    import os
    import secrets
    import urllib.parse
    import urllib.request

    client_id, client_secret = secret(cfg.client_id_env), secret(cfg.client_secret_env)
    if not (client_id and client_secret):
        print(f"Set ${cfg.client_id_env} and ${cfg.client_secret_env} (a Desktop OAuth client) first.")
        return 2
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(16)
    result: dict = {}

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            result.update({k: v[0] for k, v in q.items()})
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"DotsBridge: you can close this tab.")

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    redirect = f"http://127.0.0.1:{srv.server_port}/"
    url = "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode({
        "client_id": client_id, "redirect_uri": redirect, "response_type": "code", "scope": " ".join(SCOPES),
        "access_type": "offline", "prompt": "consent", "state": state, "code_challenge": challenge,
        "code_challenge_method": "S256", "login_hint": cfg.owner_address})
    print("Open this URL as the owner, and approve access for", cfg.owner_address, "\n", url)
    while "code" not in result and "error" not in result:
        srv.handle_request()
    if result.get("state") != state or "code" not in result:
        print("Consent failed or state mismatch:", result.get("error", "state"))
        return 1
    data = urllib.parse.urlencode({"code": result["code"], "client_id": client_id, "client_secret": client_secret,
                                   "redirect_uri": redirect, "grant_type": "authorization_code",
                                   "code_verifier": verifier}).encode()
    with urllib.request.urlopen(cfg.token_url, data=data, timeout=30) as r:  # noqa: S310 - fixed Google URL
        tok = json.loads(r.read())
    path = "data/gmail-refresh-token"
    os.makedirs("data", exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(tok["refresh_token"])
    print(f"Saved. Set {cfg.refresh_token_env}_FILE={os.path.abspath(path)} (never commit this file).")
    return 0
