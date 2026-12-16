"""Cross-check HTTP signatures against an independent implementation (bovine, MIT)."""

from __future__ import annotations

import json
import time
import warnings

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from dotsbridge.adapters.activitypub.httpsig import (digest, http_date, parse_signature, public_pem, sign_request,
                                                     verify_request)

bovine_sig = pytest.importorskip("bovine.crypto.http_signature")
warnings.filterwarnings("ignore", category=DeprecationWarning)


@pytest.fixture(scope="module")
def key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def test_bovine_verifies_our_signature(key):
    body = json.dumps({"type": "Create"}).encode()
    url = "https://remote.example/users/bob/inbox"
    h = sign_request("POST", url, key, "https://bridge.example/users/dot#main-key", body=body)
    params = parse_signature(h["Signature"])
    sig = bovine_sig.HttpSignature()
    for name in params["headers"].split():
        if name == "(request-target)":
            sig.with_field(name, "post /users/bob/inbox")
        else:
            sig.with_field(name, h[name.title()])
    assert sig.verify(public_pem(key), params["signature"])
    assert h["Digest"] == digest(body)


def test_we_verify_bovine_signature(key):
    body = b'{"type":"Follow"}'
    date = http_date()
    headers = {"host": "bridge.example", "date": date, "digest": digest(body)}
    sig = (bovine_sig.HttpSignature().with_field("(request-target)", "post /inbox")
           .with_field("host", headers["host"]).with_field("date", date).with_field("digest", headers["digest"]))
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    headers["signature"] = sig.build_signature("https://remote.example/users/bob#main-key", pem)
    verify_request("POST", "/inbox", headers, body, public_pem(key), parse_signature(headers["signature"]),
                   now=time.time(), max_skew=300)
