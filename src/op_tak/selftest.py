# SPDX-License-Identifier: AGPL-3.0-only
"""Two gateways in one process, joined only by the Offline Protocol mesh on
loopback, with a TAK stream client on each side.

Used by ``op-tak-gateway selftest`` (a smoke test for an installed build or
a release binary) and by the end-to-end tests.
"""

from __future__ import annotations

import asyncio
import contextlib
import shutil
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .codec import decode_stream_item, encode_for_stream
from .config import Config, from_dict
from .cot import CotEvent, make_event
from .framing import StreamDecoder
from .gateway import Gateway


def gateway_config(state: Path, name: str, peers: list[str], extra: dict[str, Any] | None = None) -> Config:
    data: dict[str, Any] = {
        "gateway": {"name": name, "state_dir": str(state), "store_key_env": "", "status_listen": ""},
        "mesh": {"listen": "127.0.0.1:0", "peers": peers, "lan_discovery": False},
        "multicast": {"enabled": False},
        "tcp": {"enabled": True, "listen": "127.0.0.1:0"},
    }
    for section, values in (extra or {}).items():
        data.setdefault(section, {}).update(values)
    return from_dict(data, f"<selftest {name}>")


@dataclass
class TakClient:
    """A minimal streaming CoT client (what ATAK does on a TCP server connection)."""

    reader: asyncio.StreamReader
    writer: asyncio.StreamWriter
    received: list[CotEvent] = field(default_factory=list)
    protobuf: bool = False
    _task: asyncio.Task[None] | None = None

    @classmethod
    async def connect(cls, port: int, host: str = "127.0.0.1") -> TakClient:
        reader, writer = await asyncio.open_connection(host, port)
        client = cls(reader, writer)
        client._task = asyncio.ensure_future(client._read())
        return client

    async def _read(self) -> None:
        decoder = StreamDecoder()
        while True:
            data = await self.reader.read(65536)
            if not data:
                return
            for kind, body in decoder.feed(data):
                event = decode_stream_item(kind, body)
                if event is not None and not event.type.startswith("t-x-"):
                    self.received.append(event)

    def send(self, event: CotEvent) -> None:
        self.writer.write(encode_for_stream(event, self.protobuf))

    async def wait_for(self, predicate, timeout: float) -> CotEvent:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for event in self.received:
                if predicate(event):
                    return event
            await asyncio.sleep(0.05)
        raise TimeoutError(f"no matching event within {timeout:g} s; got {[e.uid for e in self.received]}")

    async def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
        self.writer.close()


class Pair:
    """Gateway A and gateway B, B dialling A over loopback."""

    def __init__(self, extra_a: dict[str, Any] | None = None, extra_b: dict[str, Any] | None = None):
        self.root = Path(tempfile.mkdtemp(prefix="optak-"))
        self.extra_a = extra_a
        self.extra_b = extra_b
        self.a: Gateway | None = None
        self.b: Gateway | None = None

    async def start(self, link_timeout: float = 30.0) -> None:
        self.a = Gateway(gateway_config(self.root / "a", "alpha", [], self.extra_a))
        await self.a.start()
        port = self.a.mesh.listen_port  # type: ignore[attr-defined]
        self.b = Gateway(gateway_config(self.root / "b", "bravo", [f"127.0.0.1:{port}"], self.extra_b))
        await self.b.start()
        deadline = time.monotonic() + link_timeout
        while time.monotonic() < deadline:
            if self._knows(self.a, self.b) and self._knows(self.b, self.a):
                return
            await asyncio.sleep(0.1)
        raise TimeoutError(
            "the two gateways did not find each other over the mesh: "
            f"a={self.a.mesh.status()} b={self.b.mesh.status()}"
        )

    @staticmethod
    def _knows(x: Gateway, y: Gateway) -> bool:
        status = x.mesh.status()
        return any(g["address"] == y.mesh.address and g["proved"] for g in status["gateways"])

    async def stop(self) -> None:
        for gw in (self.b, self.a):
            if gw is not None:
                with contextlib.suppress(Exception):
                    await gw.stop()
        shutil.rmtree(self.root, ignore_errors=True)


CHAT_DETAIL = (
    '<__chat parent="RootContactGroup" groupOwner="false" messageId="{mid}" chatroom="All Chat Rooms" '
    'id="All Chat Rooms" senderCallsign="ALPHA-1"><chatgrp uid0="SELFTEST-ALPHA" uid1="All Chat Rooms" '
    'id="All Chat Rooms"/></__chat><link uid="SELFTEST-ALPHA" type="a-f-G-U-C" relation="p-p"/>'
    '<remarks source="BAO.F.ATAK.SELFTEST-ALPHA" to="All Chat Rooms" time="{t}">{text}</remarks>'
)


async def run_selftest(timeout: float = 60.0) -> dict[str, Any]:
    pair = Pair()
    result: dict[str, Any] = {"ok": False}
    t0 = time.monotonic()
    try:
        await pair.start()
        result["linked_s"] = round(time.monotonic() - t0, 2)
        assert pair.a and pair.b
        ca = await TakClient.connect(pair.a.tcp.port)  # type: ignore[union-attr]
        cb = await TakClient.connect(pair.b.tcp.port)  # type: ignore[union-attr]
        pos = make_event(
            "SELFTEST-ALPHA", "a-f-G-U-C", 38.8895, -77.0352, stale_s=120, how="m-g",
            detail_xml='<contact callsign="ALPHA-1" endpoint="*:-1:stcp"/><__group name="Cyan" role="Team Member"/>',
        )
        ca.send(pos)
        got = await cb.wait_for(lambda e: e.uid == pos.uid, timeout)
        result["position_s"] = round(time.monotonic() - t0, 2)
        result["position_ok"] = abs(got.lat - pos.lat) < 1e-9 and 'callsign="ALPHA-1"' in (got.detail_xml or "")
        from .cot import format_time

        chat = make_event(
            "GeoChat.SELFTEST-ALPHA.All Chat Rooms.selftest-1", "b-t-f", 38.8895, -77.0352, stale_s=600,
            how="h-g-i-g-o",
        )
        chat.detail_xml = CHAT_DETAIL.format(mid="selftest-1", t=format_time(chat.time_ms), text="selftest hello")
        ca.send(chat)
        got_chat = await cb.wait_for(lambda e: e.uid == chat.uid, timeout)
        result["chat_s"] = round(time.monotonic() - t0, 2)
        result["chat_ok"] = "selftest hello" in (got_chat.detail_xml or "")
        result["mesh_a"] = pair.a.mesh.address
        result["mesh_b"] = pair.b.mesh.address
        result["ok"] = bool(result["position_ok"] and result["chat_ok"])
        await ca.close()
        await cb.close()
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        await pair.stop()
    return result
