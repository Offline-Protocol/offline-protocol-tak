"""``op-tak-gateway``: run the gateway, check a configuration, print the mesh
address, or run the built-in self-test."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import secrets
import signal
import sys

from . import __version__
from .config import ConfigError, load


def _setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # The SDK is chatty at info.
    logging.getLogger("offline_protocol_sdk").setLevel(max(logging.WARNING, logging.getLogger().level))


async def _run(cfg) -> int:
    from .gateway import Gateway

    gateway = Gateway(cfg)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError, RuntimeError):
            loop.add_signal_handler(sig, stop.set)
    await gateway.start()
    print(f"op-tak-gateway {__version__} running; mesh address {gateway.mesh.address}", flush=True)
    try:
        await stop.wait()
    finally:
        await gateway.stop()
    return 0


async def _address(cfg) -> int:
    """Open the engine over the configured state and print its address."""
    from pathlib import Path

    from offline_protocol_sdk import ProtocolManager

    from .mesh import SdkMesh, load_store_key

    state = Path(cfg.gateway.state_dir)
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    protocol_config = SdkMesh(cfg, cfg.gateway.uid, cfg.gateway.callsign, lambda *a: None)._protocol_config()
    pm = ProtocolManager(
        protocol_config, None, store_key=load_store_key(cfg), mls_root=state / "mls", state_root=state / "state"
    )
    await pm.start()
    print(pm.local_address)
    await pm.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="op-tak-gateway",
        description="Carry TAK Cursor-on-Target traffic over the Offline Protocol mesh.",
    )
    parser.add_argument("--version", action="version", version=f"op-tak-gateway {__version__}")
    sub = parser.add_subparsers(dest="command")
    p_run = sub.add_parser("run", help="run the gateway")
    p_run.add_argument("-c", "--config", help="TOML configuration file")
    p_check = sub.add_parser("check-config", help="validate a configuration and print it")
    p_check.add_argument("-c", "--config", help="TOML configuration file")
    p_addr = sub.add_parser("address", help="print this gateway's off1... mesh address")
    p_addr.add_argument("-c", "--config", help="TOML configuration file")
    sub.add_parser("keygen", help="print a new random store key (64 hex digits)")
    p_self = sub.add_parser("selftest", help="run two gateways over loopback and pass a position and a chat")
    p_self.add_argument("--timeout", type=float, default=60.0)
    args = parser.parse_args(argv)

    if args.command is None:
        parser.print_help()
        return 2
    if args.command == "keygen":
        print(secrets.token_bytes(32).hex())
        return 0
    if args.command == "selftest":
        _setup_logging("warning")
        logging.getLogger("op_tak.mesh").setLevel(logging.ERROR)
        from .selftest import run_selftest

        result = asyncio.run(run_selftest(args.timeout))
        print(json.dumps(result, indent=2))
        return 0 if result.get("ok") else 1
    try:
        cfg = load(args.config)
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2
    if args.command == "check-config":
        from dataclasses import asdict

        print(json.dumps(asdict(cfg), indent=2, default=str))
        print(f"configuration OK: {cfg.source}", file=sys.stderr)
        return 0
    _setup_logging(cfg.gateway.log_level)
    if args.command == "address":
        return asyncio.run(_address(cfg))
    try:
        return asyncio.run(_run(cfg))
    except KeyboardInterrupt:
        return 0
    except (OSError, ValueError, RuntimeError) as exc:
        logging.getLogger("op_tak").error("gateway stopped: %s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
