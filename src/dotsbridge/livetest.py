"""Owner-consented live round trip with the real Dot. Records redacted evidence only:
timings, verdicts, sizes and domains. No message bodies, no full addresses, no tokens."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import time
from pathlib import Path

from .backends.base import PermanentError, TransientError
from .cli import build_backend
from .config import Config
from .envelope import new_correlation_id
from .store import JobState, Store

PROBE = "DotsBridge live test, sent by me. Please reply in this thread with just the word PONG. No other action."


def _redact(addr: str) -> str:
    return "***@" + addr.rsplit("@", 1)[-1] if "@" in addr else ("***" if addr else "")


async def run_live_test(cfg: Config, timeout: int) -> int:
    if cfg.bridge.backend == "mock":
        print("live-test needs a real backend (gmail or slack); a mock is not evidence.")
        return 2
    store = Store(str(Path(cfg.bridge.database).with_name("livetest.sqlite3")))
    backend = build_backend(cfg)
    job = store.create_job(correlation_id=new_correlation_id(), kind="task", protocol="livetest",
                           conversation_id="livetest", origin_event_id="livetest", sender="owner",
                           body=PROBE, timeout=timeout)
    ev: dict = {
        "test": "dot-round-trip", "date": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        "backend": cfg.bridge.backend,
        "mode": cfg.gmail.mode if cfg.bridge.backend == "gmail" else "user-token",
        "owner": _redact(cfg.gmail.owner_address) if cfg.bridge.backend == "gmail" else "slack-user",
        "dot": _redact(cfg.gmail.dot_address) if cfg.bridge.backend == "gmail" else "slack-user",
        "correlation_id": job.correlation_id,
    }
    t0 = time.monotonic()
    try:
        res = await backend.submit(job)
    except (TransientError, PermanentError) as e:
        ev.update(result="submit_failed", error=type(e).__name__, detail=str(e)[:120])
        return await _write(ev, backend, store, 1)
    ev["submitted_after_s"] = round(time.monotonic() - t0, 2)
    store.update_job(job.id, state=JobState.AWAITING_REPLY, backend_ref=res.ref)
    if res.notice:
        print("ACTION NEEDED:", res.notice)
    deadline = t0 + timeout
    rejected: list[str] = []
    while time.monotonic() < deadline:
        await asyncio.sleep(15)
        try:
            replies = await backend.poll([store.job(job.id)])
        except TransientError as e:
            rejected.append(f"poll:{type(e).__name__}")
            continue
        for r in replies:
            if not r.verified:
                rejected.append(r.reason)
                continue
            ev.update(result="verified_reply", latency_s=round(time.monotonic() - t0, 1),
                      provenance=r.reason, reply_chars=len(r.body),
                      reply_contains_pong="PONG" in r.body.upper(), rejected_candidates=sorted(set(rejected)))
            return await _write(ev, backend, store, 0)
    ev.update(result="timeout", waited_s=timeout, rejected_candidates=sorted(set(rejected)))
    return await _write(ev, backend, store, 1)


async def _write(ev: dict, backend, store: Store, code: int) -> int:
    out = Path("evidence") / f"live-{ev['backend']}-{ev['date'][:10]}-{ev['correlation_id']}.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(ev, indent=2) + "\n")
    print(json.dumps(ev, indent=2))
    print(f"Redacted evidence written to {out}. Review it before committing.")
    store.close()
    await backend.close()
    return code
