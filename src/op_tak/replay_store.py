# SPDX-License-Identifier: AGPL-3.0-only
"""The replay cache on disk, so a TAK client that connects after the gateway
restarted is still shown the recent SA, as TAK Server does.

The file holds CoT content, so it is sealed: AES-256-GCM under a key derived
(HKDF-SHA256) from the gateway's store key, the same key that seals the
SDK's state. A file sealed with another key, or damaged, is ignored and
replaced on the next save. Writes go to a temporary file that replaces the
old one, so a crash mid-write leaves the previous copy.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import tempfile
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from .cot import CotEvent
from .envelope import EnvelopeError, decode_event, encode_event

logger = logging.getLogger("op_tak.replay")

MAGIC = b"OPTAKR1\n"
FILE_NAME = "replay.sealed"
#: A file bigger than this is not read (1000 events of 16 KB fit easily).
MAX_FILE_BYTES = 64 * 1024 * 1024


def _key(store_key: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=b"op-tak replay cache v1").derive(store_key)


class ReplayStore:
    def __init__(self, state_dir: str | os.PathLike[str], store_key: bytes) -> None:
        self.path = Path(state_dir) / FILE_NAME
        self._aead = AESGCM(_key(store_key))

    def load(self) -> list[CotEvent]:
        try:
            if self.path.stat().st_size > MAX_FILE_BYTES:
                logger.warning("%s is too large; starting with an empty replay cache", self.path)
                return []
            blob = self.path.read_bytes()
        except FileNotFoundError:
            return []
        except OSError as exc:
            logger.warning("cannot read %s (%s); starting with an empty replay cache", self.path, exc)
            return []
        if not blob.startswith(MAGIC) or len(blob) < len(MAGIC) + 12 + 16:
            logger.warning("%s is not a replay cache; ignoring it", self.path)
            return []
        nonce, sealed = blob[len(MAGIC) : len(MAGIC) + 12], blob[len(MAGIC) + 12 :]
        try:
            items = json.loads(self._aead.decrypt(nonce, sealed, MAGIC))
        except (InvalidTag, ValueError):
            logger.warning("%s was sealed with another store key or is damaged; ignoring it", self.path)
            return []
        out: list[CotEvent] = []
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict) or not isinstance(item.get("e"), str):
                continue
            try:
                event = decode_event(item["e"])
            except EnvelopeError:
                continue
            event.wire_size = int(item.get("n", 0)) if isinstance(item.get("n"), int) else 0
            out.append(event)
        return out

    def save(self, events: list[CotEvent]) -> None:
        body = json.dumps([{"e": encode_event(e), "n": e.wire_size} for e in events], separators=(",", ":"))
        nonce = os.urandom(12)
        blob = MAGIC + nonce + self._aead.encrypt(nonce, body.encode(), MAGIC)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".replay-", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(blob)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise
