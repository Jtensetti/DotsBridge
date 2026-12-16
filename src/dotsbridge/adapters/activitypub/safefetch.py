"""SSRF-resistant HTTP client for federation.

The address check runs inside the resolver used for the actual connection, so a DNS answer
that changes between check and connect (DNS rebinding) cannot reach private networks.
Redirects are not followed; responses are size- and time-bounded.
"""

from __future__ import annotations

import ipaddress
import json
import socket
from urllib.parse import urlsplit

import aiohttp
from aiohttp.abc import AbstractResolver
from aiohttp.resolver import ThreadedResolver


class FetchError(Exception):
    pass


def ip_allowed(ip: str) -> bool:
    addr = ipaddress.ip_address(ip)
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    return addr.is_global and not addr.is_multicast


class PublicOnlyResolver(AbstractResolver):
    def __init__(self):
        self._inner = ThreadedResolver()

    async def resolve(self, host: str, port: int = 0, family: int = socket.AF_INET):
        hosts = await self._inner.resolve(host, port, family)
        allowed = [h for h in hosts if ip_allowed(h["host"])]
        if not allowed:
            raise OSError(f"refusing non-public address for {host}")
        return allowed

    async def close(self) -> None:
        await self._inner.close()


class SafeFetcher:
    def __init__(self, allow_private: bool = False, max_bytes: int = 1_000_000, timeout: float = 10.0):
        self.allow_private = allow_private
        self.max_bytes = max_bytes
        self.timeout = aiohttp.ClientTimeout(total=timeout)
        self._session: aiohttp.ClientSession | None = None

    @property
    def session(self) -> aiohttp.ClientSession:
        if self._session is None:
            resolver = ThreadedResolver() if self.allow_private else PublicOnlyResolver()
            self._session = aiohttp.ClientSession(timeout=self.timeout,
                                                  connector=aiohttp.TCPConnector(resolver=resolver, ssl=True))
        return self._session

    def check_url(self, url: str) -> None:
        parts = urlsplit(url)
        if parts.scheme != "https" and not (self.allow_private and parts.scheme == "http"):
            raise FetchError("only https URLs are fetched")
        if not parts.hostname or parts.username or parts.password:
            raise FetchError("bad URL")
        try:
            if not self.allow_private and not ip_allowed(parts.hostname):
                raise FetchError("non-public IP literal")
        except ValueError:
            pass  # a hostname; checked by the resolver at connect time

    async def request(self, method: str, url: str, headers: dict, data: bytes | None = None) -> tuple[int, bytes]:
        self.check_url(url)
        try:
            async with self.session.request(method, url, headers=headers, data=data, allow_redirects=False) as r:
                body = await r.content.read(self.max_bytes + 1)
                if len(body) > self.max_bytes:
                    raise FetchError("response too large")
                return r.status, body
        except (aiohttp.ClientError, OSError, TimeoutError) as e:
            raise FetchError(f"{type(e).__name__}: {e}"[:200]) from e

    async def get_json(self, url: str, headers: dict) -> dict:
        status, body = await self.request("GET", url, {"Accept": "application/activity+json", **headers})
        if status != 200:
            raise FetchError(f"HTTP {status}")
        try:
            data = json.loads(body)
        except ValueError as e:
            raise FetchError("invalid JSON") from e
        if not isinstance(data, dict):
            raise FetchError("JSON is not an object")
        return data

    async def close(self) -> None:
        if self._session:
            await self._session.close()
