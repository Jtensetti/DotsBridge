"""HTTP Signatures (draft-cavage-12, as used across the fediverse) with RSA-SHA256."""

from __future__ import annotations

import base64
import hashlib
import re
from email.utils import formatdate, parsedate_to_datetime
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa


class SignatureError(Exception):
    pass


def digest(body: bytes) -> str:
    return "SHA-256=" + base64.b64encode(hashlib.sha256(body).digest()).decode()


def http_date(ts: float | None = None) -> str:
    return formatdate(ts, usegmt=True)


def sign_request(method: str, url: str, key: rsa.RSAPrivateKey, key_id: str, body: bytes | None = None,
                 date: str | None = None) -> dict[str, str]:
    parts = urlsplit(url)
    path = parts.path + ("?" + parts.query if parts.query else "")
    headers = {"Host": parts.netloc, "Date": date or http_date()}
    names = ["(request-target)", "host", "date"]
    if body is not None:
        headers["Digest"] = digest(body)
        names.append("digest")
    lines = []
    for n in names:
        if n == "(request-target)":
            lines.append(f"(request-target): {method.lower()} {path}")
        else:
            lines.append(f"{n}: {headers[n.title()]}")
    sig = key.sign("\n".join(lines).encode(), padding.PKCS1v15(), hashes.SHA256())
    headers["Signature"] = (f'keyId="{key_id}",algorithm="rsa-sha256",headers="{" ".join(names)}",'
                            f'signature="{base64.b64encode(sig).decode()}"')
    return headers


_PARAM = re.compile(r'(\w+)="([^"]*)"')


def parse_signature(header: str) -> dict[str, str]:
    params = dict(_PARAM.findall(header or ""))
    if not {"keyId", "signature"} <= params.keys():
        raise SignatureError("malformed Signature header")
    params.setdefault("headers", "date")
    params.setdefault("algorithm", "hs2019")
    return params


def verify_request(method: str, path_qs: str, headers: dict[str, str], body: bytes, public_key_pem: str,
                   params: dict[str, str], now: float, max_skew: int) -> None:
    """Raise SignatureError unless the request is validly signed, fresh and body-bound."""
    names = params["headers"].lower().split()
    required = {"(request-target)", "host", "date"} | ({"digest"} if method.upper() == "POST" else set())
    if not required <= set(names):
        raise SignatureError(f"signature must cover {sorted(required)}")
    if params["algorithm"].lower() not in ("rsa-sha256", "hs2019"):
        raise SignatureError("unsupported algorithm")
    h = {k.lower(): v for k, v in headers.items()}
    try:
        sent = parsedate_to_datetime(h.get("date", "")).timestamp()
    except (TypeError, ValueError):
        raise SignatureError("bad Date header") from None
    if abs(now - sent) > max_skew:
        raise SignatureError("Date outside the allowed window (stale or replayed)")
    if method.upper() == "POST" and h.get("digest") != digest(body):
        raise SignatureError("Digest does not match body")
    lines = []
    for n in names:
        if n == "(request-target)":
            lines.append(f"(request-target): {method.lower()} {path_qs}")
        elif n in h:
            lines.append(f"{n}: {h[n]}")
        else:
            raise SignatureError(f"signed header {n} missing")
    try:
        key = serialization.load_pem_public_key(public_key_pem.encode())
        if not isinstance(key, rsa.RSAPublicKey):
            raise SignatureError("only RSA keys are supported")
        key.verify(base64.b64decode(params["signature"]), "\n".join(lines).encode(),
                   padding.PKCS1v15(), hashes.SHA256())
    except (InvalidSignature, ValueError) as e:
        raise SignatureError("signature verification failed") from e


def load_or_create_key(pem: str | None, path: str) -> rsa.RSAPrivateKey:
    import os
    if pem:
        return serialization.load_pem_private_key(pem.encode(), password=None)  # type: ignore[return-value]
    if os.path.exists(path):
        with open(path, "rb") as f:
            return serialization.load_pem_private_key(f.read(), password=None)  # type: ignore[return-value]
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                  serialization.NoEncryption()))
    return key


def public_pem(key: rsa.RSAPrivateKey) -> str:
    return key.public_key().public_bytes(serialization.Encoding.PEM,
                                         serialization.PublicFormat.SubjectPublicKeyInfo).decode()
