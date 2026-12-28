# SPDX-License-Identifier: AGPL-3.0-only
"""A small read-only HTTP endpoint: ``/health`` and ``/status`` (JSON).

Bound to loopback by default. It reports addresses, counters and the
gateway peer set, never message content or keys.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import Callable
from typing import Any

from .config import host_port

logger = logging.getLogger("op_tak.status")


class StatusServer:
    def __init__(self, listen: str, status: Callable[[], dict[str, Any]]) -> None:
        self.listen = listen
        self._status = status
        self._server: asyncio.base_events.Server | None = None
        self.port: int | None = None

    async def start(self) -> None:
        host, port = host_port(self.listen, "gateway.status_listen", default_host="127.0.0.1")
        self._server = await asyncio.start_server(self._handle, host, port)
        self.port = self._server.sockets[0].getsockname()[1]
        logger.info("status endpoint on http://%s:%s/status", host, self.port)

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            line = await asyncio.wait_for(reader.readline(), 5)
            while True:
                header = await asyncio.wait_for(reader.readline(), 5)
                if header in (b"\r\n", b"\n", b""):
                    break
            parts = line.decode("latin-1").split()
            path = parts[1] if len(parts) >= 2 else "/"
            if parts and parts[0] != "GET":
                code, body, ctype = 405, b"method not allowed\n", "text/plain"
            elif path == "/health":
                code, body, ctype = 200, b"ok\n", "text/plain"
            elif path in ("/status", "/"):
                body = json.dumps(self._status(), indent=2, default=str).encode()
                code, ctype = 200, "application/json"
            else:
                code, body, ctype = 404, b"not found\n", "text/plain"
            reason = {200: "OK", 404: "Not Found", 405: "Method Not Allowed"}[code]
            writer.write(
                f"HTTP/1.1 {code} {reason}\r\nContent-Type: {ctype}\r\nContent-Length: {len(body)}\r\n"
                "Connection: close\r\n\r\n".encode() + body
            )
            await writer.drain()
        except Exception as exc:
            logger.debug("status request failed: %s", exc)
        finally:
            with contextlib.suppress(Exception):
                writer.close()

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._server.wait_closed(), 5)
