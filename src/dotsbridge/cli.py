"""Command line entry point."""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys

from .config import Config


def build_backend(cfg: Config):
    if cfg.bridge.backend == "mock":
        from .backends.mock import MockBackend
        return MockBackend(delay=2)
    if cfg.bridge.backend == "gmail":
        from .backends.gmail import GmailBackend
        return GmailBackend.from_config(cfg.gmail)
    if cfg.bridge.backend == "slack":
        from .backends.slack import SlackBackend
        return SlackBackend.from_config(cfg.slack)
    raise SystemExit(f"unknown backend {cfg.bridge.backend}")


async def run(cfg: Config) -> None:
    from .core import Bridge
    from .store import Store

    store = Store(cfg.bridge.database)
    backend = build_backend(cfg)
    bridge = Bridge(cfg, store, backend)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)

    tasks = [asyncio.create_task(bridge.run(stop))]
    if cfg.matrix.homeserver:
        from .adapters.matrix import MatrixAdapter
        matrix = MatrixAdapter(cfg, store, bridge)
        bridge.register(matrix)
        tasks.append(asyncio.create_task(matrix.run(stop)))
    if cfg.activitypub.enabled:
        from .adapters.activitypub import ActivityPubAdapter
        ap = ActivityPubAdapter(cfg, store, bridge)
        bridge.register_publisher(ap)
        tasks.append(asyncio.create_task(ap.run(stop)))
    try:
        await stop.wait()
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await backend.close()
        store.close()


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="dotsbridge")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("demo", help="run the mock end-to-end demo")
    r = sub.add_parser("run", help="run the bridge")
    r.add_argument("-c", "--config", default="config.toml")
    k = sub.add_parser("kill", help="kill switch: stop sending and publishing")
    k.add_argument("state", choices=["on", "off"])
    k.add_argument("-c", "--config", default="config.toml")
    g = sub.add_parser("gmail-auth", help="obtain a Gmail OAuth refresh token (owner consent)")
    g.add_argument("-c", "--config", default="config.toml")
    lt = sub.add_parser("live-test", help="owner-consented live Dot round trip with redacted evidence")
    lt.add_argument("-c", "--config", default="config.toml")
    lt.add_argument("--timeout", type=int, default=900)
    lt.add_argument("--yes-i-consent", action="store_true",
                    help="confirm the owner consents to sending one harmless message to their Dot")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    if args.cmd == "demo":
        from .demo import main as demo_main
        return demo_main()
    cfg = Config.load(args.config)
    if args.cmd == "run":
        asyncio.run(run(cfg))
        return 0
    if args.cmd == "kill":
        from .store import Store
        Store(cfg.bridge.database).put("kill", args.state)
        print(f"kill switch {args.state}")
        return 0
    if args.cmd == "gmail-auth":
        from .backends.gmail import oauth_consent_flow
        return oauth_consent_flow(cfg.gmail)
    if args.cmd == "live-test":
        if not args.yes_i_consent:
            print("Refusing: pass --yes-i-consent to confirm the owner authorizes one live test message.")
            return 2
        from .livetest import run_live_test
        return asyncio.run(run_live_test(cfg, args.timeout))
    return 1


if __name__ == "__main__":
    sys.exit(main())
