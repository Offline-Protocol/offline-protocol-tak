# SPDX-License-Identifier: AGPL-3.0-only
"""``op-tak-gateway``: run the gateway, check a configuration, print the mesh
address, run the built-in self-test, or send and watch test CoT."""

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
from .config import ConfigError, config_warnings, load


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
    try:
        print(f"op-tak-gateway {__version__} running; mesh address {gateway.mesh.address}", flush=True)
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
    try:
        await pm.start()
        print(pm.local_address)
    finally:
        await pm.close()
    return 0


def _endpoint(text: str) -> tuple[str, int]:
    host, _, port = text.rpartition(":")
    return host or "127.0.0.1", int(port)


async def _send(args) -> int:
    """Send one test position or All Chat Rooms message to a TAK streaming
    endpoint (this gateway's, or any TAK Server's TCP input)."""
    from .cot import format_time, make_event
    from .selftest import CHAT_DETAIL, TakClient

    host, port = _endpoint(args.to)
    client = await TakClient.connect(port, host)
    uid = args.uid or f"op-tak-test-{secrets.token_hex(3)}"
    if args.chat is not None:
        event = make_event(f"GeoChat.{uid}.All Chat Rooms.{secrets.token_hex(4)}", "b-t-f", args.lat, args.lon,
                           stale_s=600, how="h-g-i-g-o")
        event.detail_xml = (
            CHAT_DETAIL.replace("SELFTEST-ALPHA", uid).replace("ALPHA-1", args.callsign)
            .format(mid=secrets.token_hex(8), t=format_time(event.time_ms), text=_xml_text(args.chat))
        )
    else:
        event = make_event(uid, "a-f-G-U-C", args.lat, args.lon, stale_s=300, how="h-e",
                           detail_xml=f'<contact callsign="{_xml_text(args.callsign)}"/>')
    client.send(event)
    await client.writer.drain()
    await asyncio.sleep(0.3)
    await client.close()
    print(f"sent {event.type} uid={event.uid} to {host}:{port}")
    return 0


def _xml_text(text: str) -> str:
    from xml.sax.saxutils import escape

    return escape(text, {'"': "&quot;"})


async def _watch(args) -> int:
    """Connect to a TAK streaming endpoint and print one line per event."""
    from .selftest import TakClient

    host, port = _endpoint(args.to)
    client = await TakClient.connect(port, host)
    print(f"watching {host}:{port} (Ctrl-C to stop)", flush=True)
    seen = 0
    try:
        while client._task is not None and not client._task.done():
            while seen < len(client.received):
                e = client.received[seen]
                seen += 1
                text = ""
                if e.type == "b-t-f" and e.detail_xml and "<remarks" in e.detail_xml:
                    remarks = e.detail_element().find("remarks")
                    text = f' text="{(remarks.text or "") if remarks is not None else ""}"'
                print(f"{e.type} uid={e.uid} lat={e.lat:.5f} lon={e.lon:.5f}{text}", flush=True)
            await asyncio.sleep(0.1)
    finally:
        await client.close()
    print("connection closed", file=sys.stderr)
    return 1


def example_names() -> list[str]:
    from importlib.resources import files

    folder = files("op_tak") / "examples"
    return sorted(f.name[: -len(".toml")] for f in folder.iterdir() if f.name.endswith(".toml"))


def example_text(name: str) -> str:
    from importlib.resources import files

    name = name.removesuffix(".toml")
    if name not in example_names():
        raise KeyError(name)
    return (files("op_tak") / "examples" / f"{name}.toml").read_text(encoding="utf-8")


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
    p_example = sub.add_parser("example", help="print a bundled example configuration (no name: list them)")
    p_example.add_argument("name", nargs="?")
    p_self = sub.add_parser("selftest", help="run two gateways over loopback and pass a position and a chat")
    p_self.add_argument("--timeout", type=float, default=60.0)
    p_send = sub.add_parser("send", help="send a test position (or --chat TEXT) to a TAK TCP endpoint")
    p_send.add_argument("--to", default="127.0.0.1:8087", help="host:port (default 127.0.0.1:8087)")
    p_send.add_argument("--uid")
    p_send.add_argument("--callsign", default="OP-TAK-TEST")
    p_send.add_argument("--lat", type=float, default=38.8895)
    p_send.add_argument("--lon", type=float, default=-77.0352)
    p_send.add_argument("--chat", metavar="TEXT", help="send an All Chat Rooms GeoChat instead of a position")
    p_watch = sub.add_parser("watch", help="print the CoT a TAK TCP endpoint sends")
    p_watch.add_argument("--to", default="127.0.0.1:8087", help="host:port (default 127.0.0.1:8087)")
    args = parser.parse_args(argv)

    if args.command is None:
        parser.print_help()
        return 2
    if args.command == "keygen":
        print(secrets.token_bytes(32).hex())
        return 0
    if args.command == "example":
        if not args.name:
            print("\n".join(example_names()))
            return 0
        try:
            sys.stdout.write(example_text(args.name))
        except KeyError:
            print(f"no example named {args.name!r}; choose one of: {', '.join(example_names())}", file=sys.stderr)
            return 2
        return 0
    if args.command in ("send", "watch"):
        try:
            return asyncio.run(_send(args) if args.command == "send" else _watch(args))
        except KeyboardInterrupt:
            return 0
        except OSError as exc:
            print(f"cannot reach {args.to}: {exc}", file=sys.stderr)
            return 1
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
        for warning in config_warnings(cfg):
            print(f"warning: {warning}", file=sys.stderr)
        print(f"configuration OK: {cfg.source}", file=sys.stderr)
        return 0
    _setup_logging(cfg.gateway.log_level)
    if args.command == "run":
        for warning in config_warnings(cfg):
            logging.getLogger("op_tak").warning("%s", warning)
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
