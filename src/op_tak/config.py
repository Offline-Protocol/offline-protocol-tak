# SPDX-License-Identifier: AGPL-3.0-only
"""Gateway configuration: a TOML file, every option with a default.

``docs/CONFIGURATION.md`` documents each option; keep the two in step.
"""

from __future__ import annotations

import fnmatch
import ipaddress
import math
import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

PRIORITIES = ("low", "medium", "high", "critical")
#: Shortest rule max_age accepted (seconds).
MIN_MAX_AGE = 2.0
MODES = ("latest", "reliable")


class ConfigError(ValueError):
    """The configuration cannot run."""


_DURATION = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(ms|s|m|h|d)?\s*$")
_UNIT = {"ms": 0.001, "s": 1, "m": 60, "h": 3600, "d": 86400, None: 1}


def duration(value: Any, where: str) -> float:
    """``"5s"``, ``"10m"``, ``"250ms"``, ``"24h"`` or a number of seconds."""
    if isinstance(value, bool):
        raise ConfigError(f"{where}: expected a duration, got {value!r}")
    if isinstance(value, int | float):
        if not math.isfinite(value):
            raise ConfigError(f"{where}: {value!r} is not a duration")
        if value < 0:
            raise ConfigError(f"{where}: must not be negative")
        return float(value)
    if isinstance(value, str):
        m = _DURATION.match(value)
        if m:
            seconds = float(m.group(1)) * _UNIT[m.group(2)]
            if math.isfinite(seconds):
                return seconds
    raise ConfigError(f"{where}: {value!r} is not a duration such as \"5s\" or \"10m\"")


def host_port(value: str, where: str, default_host: str = "0.0.0.0") -> tuple[str, int]:
    if not isinstance(value, str) or not value:
        raise ConfigError(f"{where}: expected HOST:PORT")
    host, sep, port = value.rpartition(":")
    if not sep:
        host, port = default_host, value
    host = host.strip("[]") or default_host
    if not port.isdigit() or not 0 <= int(port) <= 65535:
        raise ConfigError(f"{where}: {value!r} has no valid port")
    return host, int(port)


@dataclass
class Rule:
    name: str
    types: list[str]
    mode: str = "reliable"
    priority: str = "medium"
    #: latest mode: at most one event per uid per interval (newer ones replace).
    min_interval: float = 0.0
    #: Upper bound on how long the mesh keeps trying (never past the event's stale).
    max_age: float = 3600.0
    #: Events per second for this rule across all uids (0 = no limit).
    rate: float = 0.0
    burst: int = 10

    def matches(self, etype: str) -> bool:
        return any(fnmatch.fnmatchcase(etype, pattern) for pattern in self.types)


DEFAULT_RULES: list[dict[str, Any]] = [
    {"name": "emergency", "types": ["b-a-o-*", "b-a-g"], "mode": "reliable", "priority": "critical",
     "max_age": "1h"},
    {"name": "chat", "types": ["b-t-f", "b-t-f-*"], "mode": "reliable", "priority": "high", "max_age": "24h",
     "rate": 5, "burst": 20},
    {"name": "casevac", "types": ["b-r-f-h-c"], "mode": "reliable", "priority": "high", "max_age": "24h"},
    {"name": "positions", "types": ["a-*"], "mode": "latest", "priority": "medium", "min_interval": "5s",
     "max_age": "2m", "rate": 10, "burst": 20},
    {"name": "markers", "types": ["b-m-p-*", "t-x-d-d"], "mode": "reliable", "priority": "medium",
     "max_age": "24h", "rate": 5, "burst": 20},
    {"name": "routes", "types": ["b-m-r"], "mode": "reliable", "priority": "medium", "max_age": "24h",
     "rate": 2, "burst": 10},
    {"name": "drawings", "types": ["u-d-*", "u-rb-a"], "mode": "reliable", "priority": "low",
     "max_age": "24h", "rate": 2, "burst": 10},
]


@dataclass
class GatewaySection:
    name: str = "op-tak-gateway"
    #: The gateway's own CoT uid (in flow tags and its SA). Empty = derived.
    uid: str = ""
    callsign: str = ""
    state_dir: str = "./op-tak-state"
    #: Environment variable holding the 32-byte store key (hex or base64).
    store_key_env: str = "OP_TAK_STORE_KEY"
    #: Fallback: a file holding the key, created 0600 on first run if missing.
    store_key_file: str = ""
    status_listen: str = "127.0.0.1:8088"
    log_level: str = "info"


@dataclass
class MeshSection:
    #: Peer-stream listener (TCP). Empty string = connect out only.
    listen: str = "0.0.0.0:7878"
    #: Peer-stream endpoints to dial: "host:port" or "off1...@host:port".
    peers: list[str] = field(default_factory=list)
    #: Find other hosts on the LAN over DNS-SD (_offlineprotocol._tcp).
    lan_discovery: bool = True
    #: Bluetooth LE (central and peripheral) through BlueZ. Untested in CI.
    ble: bool = False
    #: Optional internet relay (ws:// or wss://) for when a link exists.
    relay_url: str = ""
    relay_token_env: str = "OP_TAK_RELAY_TOKEN"
    #: off1... addresses of other gateways to forward to.
    gateways: list[str] = field(default_factory=list)
    #: Learn gateways from neighbours that answer the gateway hello.
    learn_gateways: bool = True
    #: When set, only these off1... addresses are accepted as gateways: CoT
    #: and hellos from anyone else are ignored, and nothing is sent to them.
    allowed_gateways: list[str] = field(default_factory=list)
    max_gateways: int = 64
    #: Forget a learned gateway not heard from for this long (0 = never).
    #: Gateways listed in ``gateways`` never expire.
    gateway_expiry: float = 1800.0
    #: Longest pause between the SDK's retries of a message that was sent
    #: but not acknowledged (the SDK's own default is 300 s).
    retry_max_delay: float = 30.0
    #: Send positions without acknowledgement over a live direct link.
    prefer_ephemeral: bool = True
    initial_ttl: int = 5
    app_label: str = "offline-protocol-tak"
    #: Mesh sends per second across everything (0 = no limit).
    max_events_per_second: float = 20.0
    burst: int = 40
    #: Events waiting for the global limit; the oldest low-priority one goes first.
    queue_limit: int = 500


@dataclass
class MulticastSection:
    enabled: bool = True
    #: SA traffic: positions, markers, everything that is not chat.
    group: str = "239.2.3.1:6969"
    #: GeoChat "All Chat Rooms" traffic in ATAK's mesh mode.
    chat_group: str = "224.10.10.1:17012"
    #: Extra groups to listen on (not sent to).
    extra_inputs: list[str] = field(default_factory=list)
    #: IPv4 address of the interface to use; empty = the system default.
    interface: str = ""
    ttl: int = 1
    #: What the gateway writes to the LAN: "xml" (every TAK client) or "protobuf".
    output_format: str = "xml"
    send: bool = True
    receive: bool = True


@dataclass
class TcpSection:
    enabled: bool = True
    listen: str = "0.0.0.0:8087"
    #: Offer TAK Protocol Version 1 to clients (TakControl negotiation).
    offer_protobuf: bool = True
    max_clients: int = 64
    #: Close a client that sends nothing for this long (ATAK pings every 15 s or so).
    idle_timeout: float = 300.0


@dataclass
class TlsListenSection:
    enabled: bool = False
    listen: str = "0.0.0.0:8089"
    cert: str = ""
    key: str = ""
    #: When set, clients must present a certificate signed by this CA.
    client_ca: str = ""
    offer_protobuf: bool = True
    max_clients: int = 64
    idle_timeout: float = 300.0


@dataclass
class ServerSection:
    """Upstream TAK Server (or any streaming CoT server)."""

    enabled: bool = False
    host: str = ""
    port: int = 8089
    tls: bool = True
    ca: str = ""
    cert: str = ""
    key: str = ""
    key_password_env: str = ""
    #: PKCS#12 client bundle instead of cert/key (as TAK Server issues them).
    p12: str = ""
    p12_password_env: str = "OP_TAK_P12_PASSWORD"
    verify_hostname: bool = True
    #: "both", "to_server" (mesh -> server only) or "from_server".
    direction: str = "both"
    reconnect_min: float = 2.0
    reconnect_max: float = 60.0
    #: Send protobuf after a successful TakControl negotiation.
    use_protobuf: bool = True


@dataclass
class LocalSection:
    """The gateway as a local hub between its own TAK connections."""

    #: Events from one TCP/TLS client go to the other clients.
    clients_to_clients: bool = True
    #: LAN multicast goes to TCP/TLS clients (so a client on USB or VPN sees the LAN).
    multicast_to_clients: bool = True
    #: Events from TCP/TLS clients are written to the LAN multicast.
    clients_to_multicast: bool = True
    #: Events from the TAK Server go to the LAN and the clients.
    server_to_local: bool = True
    #: LAN and client events go to the TAK Server.
    local_to_server: bool = True
    #: A TAK client that connects to the TCP/TLS endpoint first gets the
    #: newest unexpired event for each uid the gateway has passed to clients,
    #: as TAK Server does with recent SA.
    replay_to_new_clients: bool = True
    #: CoT types kept for that replay (GeoChat is left out by default).
    replay_types: list[str] = field(
        default_factory=lambda: ["a-*", "b-m-p-*", "b-m-r", "u-d-*", "u-rb-a", "b-a-o-*", "b-a-g", "b-r-f-h-c"]
    )
    #: Most events kept for the replay; the oldest goes first.
    replay_max_events: int = 1000
    #: Keep the replay cache in state_dir (sealed with the store key), so a
    #: client that connects after a restart is still shown recent SA.
    replay_persist: bool = True


@dataclass
class ForwardSection:
    max_event_bytes: int = 16384
    #: An event with less life left than this is not forwarded.
    min_stale_remaining: float = 2.0
    #: How long a (uid, time) pair is remembered for duplicate suppression.
    dedup_window: float = 600.0
    dedup_max_entries: int = 100000
    #: Forward events another gateway already emitted (stamped flow tag).
    forward_foreign_gateway_traffic: bool = False
    #: Events addressed to particular people (direct or team GeoChat, a
    #: <marti><dest> list): "drop" keeps them off the mesh and off other local
    #: clients (they still go to the TAK Server, which routes them);
    #: "broadcast" delivers them to everyone on the far side.
    addressed_events: str = "drop"
    #: Which local sources feed the mesh.
    from_multicast: bool = True
    from_tcp_clients: bool = True
    from_server: bool = True
    #: Where events from the mesh go.
    to_multicast: bool = True
    to_tcp_clients: bool = True
    to_server: bool = True
    rules: list[Rule] = field(default_factory=list)


@dataclass
class Config:
    gateway: GatewaySection = field(default_factory=GatewaySection)
    mesh: MeshSection = field(default_factory=MeshSection)
    multicast: MulticastSection = field(default_factory=MulticastSection)
    tcp: TcpSection = field(default_factory=TcpSection)
    tls_listen: TlsListenSection = field(default_factory=TlsListenSection)
    server: ServerSection = field(default_factory=ServerSection)
    local: LocalSection = field(default_factory=LocalSection)
    forward: ForwardSection = field(default_factory=ForwardSection)
    source: str = "<defaults>"

    def rule_for(self, etype: str) -> Rule | None:
        for rule in self.forward.rules:
            if rule.matches(etype):
                return rule
        return None


_DURATIONS = {
    "MeshSection": {"gateway_expiry", "retry_max_delay"},
    "TcpSection": {"idle_timeout"},
    "TlsListenSection": {"idle_timeout"},
    "ServerSection": {"reconnect_min", "reconnect_max"},
    "ForwardSection": {"min_stale_remaining", "dedup_window"},
}


def _fill(obj: Any, data: dict[str, Any], where: str) -> None:
    durations = _DURATIONS.get(type(obj).__name__, set())
    for key, value in data.items():
        if key == "rules":
            continue
        if not hasattr(obj, key):
            raise ConfigError(f"{where}.{key}: unknown option")
        current = getattr(obj, key)
        if key in durations:
            value = duration(value, f"{where}.{key}")
        elif isinstance(current, bool):
            if not isinstance(value, bool):
                raise ConfigError(f"{where}.{key}: expected true or false")
        elif isinstance(current, int) and not isinstance(current, bool):
            if isinstance(value, bool) or not isinstance(value, int):
                raise ConfigError(f"{where}.{key}: expected an integer")
        elif isinstance(current, float):
            if isinstance(value, bool) or not isinstance(value, int | float):
                raise ConfigError(f"{where}.{key}: expected a number")
            if not math.isfinite(value):
                raise ConfigError(f"{where}.{key}: {value!r} is not a usable number")
            value = float(value)
        elif isinstance(current, str):
            if not isinstance(value, str):
                raise ConfigError(f"{where}.{key}: expected a string")
        elif isinstance(current, list):
            if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                raise ConfigError(f"{where}.{key}: expected a list of strings")
        setattr(obj, key, value)


def _rule(data: dict[str, Any], where: str) -> Rule:
    if not isinstance(data, dict):
        raise ConfigError(f"{where}: expected a table")
    known = {"name", "types", "mode", "priority", "min_interval", "max_age", "rate", "burst"}
    for key in data:
        if key not in known:
            raise ConfigError(f"{where}.{key}: unknown option")
    name = data.get("name")
    types = data.get("types")
    if not isinstance(name, str) or not name:
        raise ConfigError(f"{where}.name: required")
    if isinstance(types, str):
        types = [types]
    if not isinstance(types, list) or not types or not all(isinstance(t, str) and t for t in types):
        raise ConfigError(f"{where}.types: expected a list of CoT type patterns such as \"a-*\"")
    mode = data.get("mode", "reliable")
    if mode not in MODES:
        raise ConfigError(f"{where}.mode: {mode!r} is not one of {', '.join(MODES)}")
    priority = data.get("priority", "medium")
    if priority not in PRIORITIES:
        raise ConfigError(f"{where}.priority: {priority!r} is not one of {', '.join(PRIORITIES)}")
    rate = data.get("rate", 0)
    burst = data.get("burst", 10)
    if isinstance(rate, bool) or not isinstance(rate, int | float) or not math.isfinite(rate) or rate < 0:
        raise ConfigError(f"{where}.rate: expected events per second (0 = no limit)")
    if isinstance(burst, bool) or not isinstance(burst, int) or burst < 1:
        raise ConfigError(f"{where}.burst: expected a positive integer")
    max_age = duration(data.get("max_age", "1h"), f"{where}.max_age")
    if max_age < MIN_MAX_AGE:
        # The mesh needs more than a second of life left to send an event.
        raise ConfigError(f"{where}.max_age: must be at least {MIN_MAX_AGE:g}s, or nothing is ever sent")
    return Rule(
        name=name,
        types=list(types),
        mode=mode,
        priority=priority,
        min_interval=duration(data.get("min_interval", 0), f"{where}.min_interval"),
        max_age=max_age,
        rate=float(rate),
        burst=burst,
    )


def from_dict(data: dict[str, Any], source: str = "<dict>") -> Config:
    cfg = Config(source=source)
    sections = {
        "gateway": cfg.gateway,
        "mesh": cfg.mesh,
        "multicast": cfg.multicast,
        "tcp": cfg.tcp,
        "tls_listen": cfg.tls_listen,
        "server": cfg.server,
        "local": cfg.local,
        "forward": cfg.forward,
    }
    for key, value in data.items():
        if key not in sections:
            raise ConfigError(f"[{key}]: unknown section")
        if not isinstance(value, dict):
            raise ConfigError(f"[{key}]: expected a table")
        _fill(sections[key], value, key)
    rules_data = data.get("forward", {}).get("rules")
    if rules_data is None:
        cfg.forward.rules = [_rule(r, f"default rule {r['name']}") for r in DEFAULT_RULES]
    else:
        if not isinstance(rules_data, list):
            raise ConfigError("forward.rules: expected an array of tables ([[forward.rules]])")
        cfg.forward.rules = [_rule(r, f"forward.rules[{i}]") for i, r in enumerate(rules_data)]
        names = [r.name for r in cfg.forward.rules]
        for i, name in enumerate(names):
            if name in names[:i]:
                raise ConfigError(f"forward.rules[{i}].name: {name!r} is used by an earlier rule")
    validate(cfg)
    return cfg


def load(path: str | os.PathLike[str] | None) -> Config:
    if path is None:
        return from_dict({}, "<defaults>")
    p = Path(path)
    try:
        with p.open("rb") as fh:
            data = tomllib.load(fh)
    except FileNotFoundError:
        raise ConfigError(f"{p}: no such file") from None
    except OSError as exc:
        raise ConfigError(f"{p}: cannot read it ({exc.strerror or exc})") from None
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{p}: {exc}") from None
    cfg = from_dict(data, str(p))
    # Relative paths in the file are relative to the file.
    base = p.resolve().parent
    for section, keys in (
        (cfg.gateway, ("state_dir", "store_key_file")),
        (cfg.tls_listen, ("cert", "key", "client_ca")),
        (cfg.server, ("ca", "cert", "key", "p12")),
    ):
        for key in keys:
            value = getattr(section, key)
            if value and not os.path.isabs(value):
                setattr(section, key, str(base / value))
    return cfg


def _multicast_group(value: str, where: str) -> None:
    host, _ = host_port(value, where)
    try:
        ok = ipaddress.IPv4Address(host).is_multicast
    except ValueError:
        ok = False
    if not ok:
        raise ConfigError(f"{where}: {host!r} is not an IPv4 multicast group (224.0.0.0 to 239.255.255.255)")


def _listeners(cfg: Config) -> list[tuple[str, str]]:
    out = []
    if cfg.mesh.listen:
        out.append(("mesh.listen", cfg.mesh.listen))
    if cfg.tcp.enabled:
        out.append(("tcp.listen", cfg.tcp.listen))
    if cfg.tls_listen.enabled:
        out.append(("tls_listen.listen", cfg.tls_listen.listen))
    if cfg.gateway.status_listen:
        out.append(("gateway.status_listen", cfg.gateway.status_listen))
    return out


def validate(cfg: Config) -> None:
    for (name_a, a), (name_b, b) in [
        (x, y) for i, x in enumerate(_listeners(cfg)) for y in _listeners(cfg)[i + 1 :]
    ]:
        host_a, port_a = host_port(a, name_a, "127.0.0.1" if name_a == "gateway.status_listen" else "0.0.0.0")
        host_b, port_b = host_port(b, name_b, "127.0.0.1" if name_b == "gateway.status_listen" else "0.0.0.0")
        wild = {"0.0.0.0", "::"}
        if port_a and port_a == port_b and (host_a == host_b or host_a in wild or host_b in wild):
            raise ConfigError(f"{name_b}: port {port_b} is already taken by {name_a}")
    for section in ("tcp", "tls_listen"):
        listener = getattr(cfg, section)
        if listener.enabled and listener.max_clients < 1:
            raise ConfigError(f"{section}.max_clients: must be at least 1 (or set enabled = false)")
        if listener.enabled and listener.idle_timeout <= 0:
            raise ConfigError(f"{section}.idle_timeout: must be more than 0, such as \"300s\"")
    if cfg.mesh.max_events_per_second < 0:
        raise ConfigError("mesh.max_events_per_second: must not be negative (0 = no limit)")
    if cfg.mesh.burst < 1:
        raise ConfigError("mesh.burst: must be at least 1")
    if cfg.mesh.listen:
        host_port(cfg.mesh.listen, "mesh.listen")
    for i, peer in enumerate(cfg.mesh.peers):
        endpoint = peer.split("@", 1)[-1]
        host_port(endpoint, f"mesh.peers[{i}]", default_host="")
    for key in ("gateways", "allowed_gateways"):
        for i, gw in enumerate(getattr(cfg.mesh, key)):
            if not gw.startswith("off1"):
                raise ConfigError(f"mesh.{key}[{i}]: {gw!r} is not an off1... address")
    if cfg.mesh.allowed_gateways:
        outside = [g for g in cfg.mesh.gateways if g not in cfg.mesh.allowed_gateways]
        if outside:
            raise ConfigError(f"mesh.gateways lists {outside[0]}, which mesh.allowed_gateways does not allow")
    if cfg.mesh.relay_url and not cfg.mesh.relay_url.startswith(("ws://", "wss://")):
        raise ConfigError("mesh.relay_url: expected a ws:// or wss:// URL")
    if cfg.mesh.max_gateways < 1:
        raise ConfigError("mesh.max_gateways: must be at least 1")
    if not (1 <= cfg.mesh.initial_ttl <= 16):
        raise ConfigError("mesh.initial_ttl: must be between 1 and 16")
    if cfg.mesh.queue_limit < 1:
        raise ConfigError("mesh.queue_limit: must be at least 1")
    if 0 < cfg.mesh.gateway_expiry < 120:
        raise ConfigError("mesh.gateway_expiry: use 0 (never) or at least 2m")
    if not (1 <= cfg.mesh.retry_max_delay <= 3600):
        raise ConfigError("mesh.retry_max_delay: must be between 1s and 1h")
    if cfg.local.replay_max_events < 0:
        raise ConfigError("local.replay_max_events: must not be negative")
    if cfg.multicast.enabled:
        for key in ("group", "chat_group"):
            value = getattr(cfg.multicast, key)
            if value:
                _multicast_group(value, f"multicast.{key}")
        for i, value in enumerate(cfg.multicast.extra_inputs):
            _multicast_group(value, f"multicast.extra_inputs[{i}]")
        if cfg.multicast.interface:
            try:
                ipaddress.IPv4Address(cfg.multicast.interface)
            except ValueError:
                raise ConfigError(
                    f"multicast.interface: {cfg.multicast.interface!r} is not an IPv4 address; give the "
                    "address of the interface the TAK devices are on, not its name"
                ) from None
        if cfg.multicast.output_format not in ("xml", "protobuf"):
            raise ConfigError("multicast.output_format: expected \"xml\" or \"protobuf\"")
        if not (0 <= cfg.multicast.ttl <= 255):
            raise ConfigError("multicast.ttl: must be between 0 and 255")
    if cfg.tcp.enabled:
        host_port(cfg.tcp.listen, "tcp.listen")
    if cfg.tls_listen.enabled:
        host_port(cfg.tls_listen.listen, "tls_listen.listen")
        if not cfg.tls_listen.cert or not cfg.tls_listen.key:
            raise ConfigError("tls_listen: cert and key are required when enabled")
    if cfg.server.enabled:
        if not cfg.server.host:
            raise ConfigError("server.host: required when the server link is enabled")
        if not 1 <= cfg.server.port <= 65535:
            raise ConfigError("server.port: out of range")
        if cfg.server.direction not in ("both", "to_server", "from_server"):
            raise ConfigError("server.direction: expected both, to_server or from_server")
        if cfg.server.tls and cfg.server.p12 and (cfg.server.cert or cfg.server.key):
            raise ConfigError("server: give either p12 or cert/key, not both")
        if cfg.server.cert and not cfg.server.key:
            raise ConfigError("server.key: required with server.cert")
        if cfg.server.reconnect_min <= 0 or cfg.server.reconnect_max < cfg.server.reconnect_min:
            raise ConfigError("server.reconnect_min/max: need 0 < min <= max")
    if cfg.forward.addressed_events not in ("drop", "broadcast"):
        raise ConfigError("forward.addressed_events: expected \"drop\" or \"broadcast\"")
    if cfg.forward.max_event_bytes < 256:
        raise ConfigError("forward.max_event_bytes: must be at least 256")
    if cfg.forward.max_event_bytes > 200_000:
        raise ConfigError("forward.max_event_bytes: the mesh takes at most about 200000 bytes per event")
    if cfg.forward.dedup_max_entries < 100:
        raise ConfigError("forward.dedup_max_entries: must be at least 100")
    if cfg.gateway.log_level.lower() not in ("debug", "info", "warning", "error"):
        raise ConfigError("gateway.log_level: expected debug, info, warning or error")
    if cfg.gateway.status_listen:
        host_port(cfg.gateway.status_listen, "gateway.status_listen", default_host="127.0.0.1")


def config_warnings(cfg: Config) -> list[str]:
    """Settings that run but that an operator should know about."""
    out: list[str] = []
    if not cfg.forward.rules:
        out.append("forward.rules is empty: nothing crosses the mesh; the gateway only bridges its own clients.")
    m = cfg.mesh
    if not m.allowed_gateways and (m.listen or m.lan_discovery or m.peers or m.ble or m.relay_url):
        out.append(
            "mesh.allowed_gateways is empty: any Offline Protocol gateway that reaches this one "
            "(over the mesh listener, LAN discovery, Bluetooth or a relay) and sends it a hello will "
            "receive the SA and chat it forwards. List your own gateways' off1... addresses to restrict it."
        )
    return out
