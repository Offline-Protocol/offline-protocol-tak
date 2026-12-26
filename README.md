# offline-protocol-tak

When TAK users are split across places with no shared network, their
devices stop seeing each other: positions freeze, chat stops, markers drawn
on one side never appear on the other. This gateway fixes that. Put one on
each side, give them any link the Offline Protocol mesh can use (a LAN, a
point-to-point radio's Ethernet port, a chain of other mesh devices, and
optionally Bluetooth LE or an internet relay when one exists), and ATAK,
iTAK, WinTAK and TAK Server on each side see the other side's
Cursor-on-Target traffic.

No plugin is needed on the TAK devices. The gateway speaks to them the way
they already talk to each other: SA multicast on the local Wi-Fi, a TCP or
TLS streaming endpoint they can add as a server, and an optional uplink to a
TAK Server.

It is for teams that run TAK where connectivity comes and goes: field
teams on separate Wi-Fi islands, vehicles that drive in and out of range, a
command post that needs the field picture on its TAK Server, and integrators
who build kits or appliances around TAK.

## Contents

- [How it works](#how-it-works)
- [Quickstart (about 10 minutes)](#quickstart-about-10-minutes)
- [Install](#install)
- [Connect TAK clients](#connect-tak-clients)
- [Configuration summary](#configuration-summary)
- [Limits](#limits)
- [Security model](#security-model)
- [What is tested](#what-is-tested)
- [Not yet tested](#not-yet-tested)
- [Guides](#guides)
- [License](#license)

## How it works

```mermaid
flowchart LR
  subgraph SiteA[Site A: own Wi-Fi, no link to B]
    A1[ATAK phones] -- SA multicast 239.2.3.1:6969<br/>chat 224.10.10.1:17012 --- GA
    A2[WinTAK / iTAK] -- TCP 8087 or TLS 8089 --- GA
    GA[Gateway A]
  end
  subgraph SiteB[Site B]
    GB[Gateway B]
    GB --- B1[ATAK phones]
    GB -- TLS client cert --- TS[TAK Server]
  end
  GA <-- Offline Protocol mesh<br/>MLS end-to-end encrypted<br/>multi-hop, store and forward --> GB
```

Each gateway:

1. Hears CoT from its side: SA and GeoChat multicast, TAK clients connected
   to its streaming endpoint, and (if configured) a TAK Server. XML and TAK
   Protocol Version 1 (protobuf, mesh and stream framing) are both accepted.
2. Decides what is worth sending: a type allowlist (positions, chat,
   emergencies, markers, routes, drawings by default), duplicate suppression
   by uid and time, stale events dropped, size limits, per-type rate limits,
   and the newest position per user replacing older ones that have not left
   yet.
3. Sends each event to every other gateway it knows by its `off1...` mesh
   address. The Offline Protocol SDK encrypts it end to end (MLS), carries it
   across whatever devices are in between, and holds it while no path exists
   (until the event goes stale).
4. On the other side, writes the event to that side's multicast groups, its
   connected TAK clients and its TAK Server, stamped so no gateway sends it
   back.

Gateways find each other on a LAN with DNS-SD, or from a list of peer
endpoints, and learn gateways further away from each other's greetings.
[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) has the full message flow.

## Quickstart (about 10 minutes)

Two gateways on one computer, joined only by the mesh, with a test client
on each side. Linux or macOS with Python 3.11 or later. The example
configs are in `examples/configs` in this repository and in the release
archives.

```bash
# 1. Install (from a release asset; see Install below for the other options)
python3 -m venv ~/op-tak && . ~/op-tak/bin/activate
pip install offline_protocol_tak-0.1.0-py3-none-any.whl

# 2. Check the install: two gateways in one process pass a position and a chat
op-tak-gateway selftest

# 3. Start side A and side B in two terminals
op-tak-gateway run -c examples/configs/lab-loopback-a.toml
op-tak-gateway run -c examples/configs/lab-loopback-b.toml
```

Side A serves TAK clients on `127.0.0.1:8087` and side B on
`127.0.0.1:8097`. Multicast is off in these two configs, so the only path
between them is the mesh on `127.0.0.1:7878`. Without `OP_TAK_STORE_KEY`
set, each gateway creates a store key file in its state directory and logs
a warning; that is fine for a trial (see [Security model](#security-model)).

```bash
# 4. Check that A has found B over the mesh ("proved": true)
curl -s http://127.0.0.1:8088/status | grep '"proved"'

# 5. Watch side B the way a TAK client would
op-tak-gateway watch --to 127.0.0.1:8097

# 6. In another terminal, send a position and a chat into side A
op-tak-gateway send --to 127.0.0.1:8087 --callsign QS-1 --uid QUICKSTART-1
op-tak-gateway send --to 127.0.0.1:8087 --chat "hello from side A"
```

Both events print in the `watch` window on side B. CI runs these exact steps
against the wheel and both binaries (`packaging/quickstart-check.sh`). To try
it with real TAK clients, point ATAK or WinTAK at side A's endpoint (see
[Connect TAK clients](#connect-tak-clients)) and another at side B's.

For real deployments start from
[examples/configs/minimal.toml](examples/configs/minimal.toml) and the
recipes in [docs/INTEGRATION.md](docs/INTEGRATION.md).

## Install

| Option | When to use it | How |
|--------|----------------|-----|
| Standalone binary | A Linux box (x86_64 or arm64, glibc 2.35 or later) with no Python to manage | Download `op-tak-gateway-0.1.0-linux-<arch>.tar.gz` from the release, unpack, run `./op-tak-gateway selftest` |
| Python wheel | Any Linux or macOS host with Python 3.11+ | `pip install offline_protocol_tak-0.1.0-py3-none-any.whl` (pulls `offline-protocol-sdk` 0.36.0 from PyPI) |
| Container | Docker or Podman hosts | `docker build -f docker/Dockerfile -t offline-protocol-tak .`, run with `--network host` so multicast reaches the phones' Wi-Fi |
| From source | Development | `pip install -e '.[dev]'` |

Releases are attached to this repository's GitHub Releases. Nothing is
published to PyPI or a container registry yet.

The SDK's Linux wheels need glibc 2.34 or later (Debian 12, Ubuntu 22.04,
Raspberry Pi OS bookworm and newer). There is no wheel for musl (Alpine).

For a service install with systemd, see
[deploy/systemd/op-tak-gateway.service](deploy/systemd/op-tak-gateway.service)
and [docs/INTEGRATION.md](docs/INTEGRATION.md#run-it-as-a-service).

## Connect TAK clients

Phones on the same Wi-Fi as the gateway need nothing: ATAK and iTAK send
and receive SA multicast (239.2.3.1:6969) and All Chat Rooms
(224.10.10.1:17012) by default, and so does the gateway.

To connect a client over TCP instead (WinTAK on another network, a phone on
USB tethering or a VPN, any client where multicast does not reach):

- ATAK: Settings, Network Preferences, TAK Servers, Add. Address: the
  gateway's IP. Port: `8087`. Protocol: TCP.
- WinTAK: Settings, Network, Manage Server Connections, add a streaming
  connection to the gateway's IP, port `8087`, TCP.
- iTAK: Settings, Network, Servers, add the gateway's IP and port `8087`
  with TCP (or `8089` with SSL if you enabled the TLS endpoint).

The endpoint offers TAK Protocol Version 1 to clients that ask for it
(TakControl negotiation, as TAK Server does) and speaks XML to the rest.

## Configuration summary

One TOML file, every option optional. The ones you are most likely to set:

| Option | Default | What it does |
|--------|---------|--------------|
| `gateway.state_dir` | `./op-tak-state` | Where the gateway's mesh identity and queues live. Keep it across upgrades |
| `gateway.store_key_env` | `OP_TAK_STORE_KEY` | Environment variable with the 32-byte key that seals that state |
| `mesh.listen` | `0.0.0.0:7878` | Peer-stream listener other gateways dial |
| `mesh.peers` | `[]` | Peer-stream endpoints to dial (`host:port`) |
| `mesh.lan_discovery` | `true` | Find other gateways on the LAN over DNS-SD |
| `mesh.gateways` | `[]` | `off1...` addresses of gateways that are not in range |
| `multicast.interface` | system default | IPv4 address of the interface the phones are on |
| `tcp.listen` | `0.0.0.0:8087` | Streaming endpoint for TAK clients |
| `server.enabled` | `false` | Uplink to a TAK Server (TLS, client certificate or PKCS#12) |
| `forward.rules` | positions, chat, emergency, casevac, markers, routes, drawings | What crosses the mesh, how often, at what priority |

Every option, with defaults and examples: [docs/CONFIGURATION.md](docs/CONFIGURATION.md).
Check a file with `op-tak-gateway check-config -c gateway.toml`.

## Limits

- **Bandwidth.** A Bluetooth LE hop carries a few kilobytes per second at
  best, shared by everything on that hop. On the mesh, an ATAK position
  report is about 340 bytes and a GeoChat about 350 bytes before the SDK's
  own framing and encryption (compressed TAK protobuf, down from 700 to 1000
  bytes of XML). With the default rule of one position per user every 5
  seconds, 10 users cost roughly 1 KB/s per receiving gateway including SDK
  overhead. On radio links, raise `min_interval` and lower the rule rates
  (see [examples/configs/field-kit.toml](examples/configs/field-kit.toml)).
  Each event is sent once per other gateway, so traffic grows with the
  number of gateways.
- **Latency.** On a LAN or a fast IP link an event crosses in well under a
  second (the CI tests measure this on loopback and Docker networks). Over
  Bluetooth hops, several seconds per hop is normal. Positions are rate
  limited on purpose, so a moving user updates at most every
  `min_interval` on the far side.
- **Store and forward.** When no path exists, the SDK holds reliable events
  until they go stale or reach the rule's `max_age` (2 minutes for
  positions, 24 hours for chat by default), then drops them. Positions that
  a newer one replaces are withdrawn before they are sent.
- **What not to send.** Video, imagery, data packages and mission packages
  (the Marti HTTP API is not bridged), high-rate sensor or ADS-B/AIS feeds,
  and large KML/shape layers. The default size limit is 16 KB per event.
- **Addressing.** The gateway does not do TAK Server's per-user and per-team
  routing. Events addressed to particular people (a direct or team GeoChat,
  a `<marti><dest>` list) are kept off the mesh by default; set
  `forward.addressed_events = "broadcast"` only if everyone on the far side
  may read them.
- **Clocks.** Stale handling uses each gateway's clock. Keep gateways on
  GPS or NTP time; a clock minutes off will drop or keep the wrong events.
- **Not included.** An ATAK plugin, TAK Server federation, data package
  transfer, and an Android companion app. See
  [docs/INTEGRATION.md](docs/INTEGRATION.md#what-comes-next).

## Security model

- **Between gateways.** Every message is end-to-end encrypted by the
  Offline Protocol SDK with MLS, and encryption is required: the gateway
  refuses plaintext from the mesh and counts any it sees
  (`received_unencrypted` in the status). Devices that relay a message in
  between see only ciphertext and its routing metadata (sender and
  recipient addresses, size, timing, and the expiry stamp, which travels in
  the clear).
- **Identity.** Each gateway has a self-certifying `off1...` address derived
  from a key in `state_dir`, sealed on disk with the store key. Losing
  `state_dir` gives the gateway a new address. Losing the store key makes
  the old state unreadable. A gateway that greets another proves its
  address through the SDK; addresses another gateway only mentions are
  marked as unproved hints.
- **Who can join.** By default any gateway that can reach yours over the
  mesh and greets it is accepted as a peer, and receives your side's
  forwarded traffic. For anything beyond a trial, set
  `mesh.allowed_gateways` to the `off1...` addresses of your own gateways
  (print each with `op-tak-gateway address`). Gateway messages from any
  other address are then ignored and counted (`rejected_sender`), and
  nothing is sent to it. The SDK still relays other devices' encrypted
  traffic, which it cannot read.
- **On the local network.** The TAK side has the security TAK has on a LAN:
  SA multicast and the TCP endpoint are unauthenticated and unencrypted, as
  they are between TAK clients today. Anyone who can reach port 8087 can
  read and inject CoT. Use the TLS endpoint with `client_ca` to require
  client certificates, bind `tcp.listen` to a specific interface, or turn it
  off. The upstream TAK Server link uses TLS 1.2 or later with server
  verification and your client certificate.
- **Status endpoint.** `/status` and `/health` on `127.0.0.1:8088` report
  addresses, peers and counters, never message content or keys. It has no
  authentication, so keep it on loopback.
- **No telemetry.** The gateway never turns on the SDK's telemetry. It
  connects to nothing except the peers, relay and TAK Server you configure.

## What is tested

Every item below runs in GitHub Actions on every push and pull request
(workflow `ci`, jobs named in brackets), and on every release build
(workflows `build` and `release`).

- [`unit`] On Python 3.11, 3.12 and 3.13: CoT XML parsing and writing
  (including refused entity expansion), TAK Protocol Version 1 encoding
  checked both ways against `takproto` on Google's protobuf runtime (mesh
  and stream framing, every typed detail field), the stream splitter for
  mixed XML and protobuf, duplicate suppression, stale and size limits, the
  allowlist, out-of-order positions, flow tags and loop prevention,
  addressed-event handling, control types never crossing, the gateway
  peer set (proving, hints, the allowlist, bounds), the scheduler (priority, coalescing of
  positions, per-rule and global rate limits, queue limit), the mesh
  envelope (including a zip-bomb refusal), configuration validation of every
  example file, the local hub, TakControl negotiation, and the status
  endpoint.
- [`e2e-sdk`] Real gateways with the real Offline Protocol engine (SDK
  0.36.0, MLS encryption required, sealed file stores), joined by the SDK's
  peer-stream transport on loopback: every test vector crosses with its
  detail intact; a protobuf client on each side (one sending stream
  protobuf without negotiating, one negotiating version 1); duplicates from
  two clients arrive once; stale and nearly stale events are not carried;
  20 rapid position updates arrive as the newest one; types outside the
  allowlist stay local; the TLS endpoint with required client certificates;
  a TAK Server uplink over TLS with a PKCS#12 client bundle, in both
  directions with protobuf negotiated; two gateways that can only reach
  each other through a bare SDK relay node (multi-hop); three gateways
  where the outer two learn each other from the middle one; discovery
  over DNS-SD with no peers listed; and `mesh.allowed_gateways` with an
  address-pinned peer, where an unlisted third gateway that connects is
  ignored and sent nothing.
- [`interop`] Two TAK sites on separate Docker networks with no route
  between them, and a third network shared only by the two gateways. Side A
  has PyTAK clients; side B has PyTAK clients and a taky TAK server (TLS,
  client certificates required) that gateway B uplinks to. CI checks that
  side A cannot reach side B directly; that a position sent by PyTAK as XML
  on SA multicast reaches side B's multicast, TCP, protobuf-negotiated TCP
  and taky clients; that a GeoChat from a TCP client reaches side B's chat
  multicast group, TCP clients and taky clients with its text; that
  protobuf mesh multicast and protobuf stream input (PyTAK with takproto)
  cross; that a route, a circle and a 911 alert cross; that the same event
  sent five times over multicast and TCP arrives once on each side B
  client; that stale events, unknown types and pings stay on side A; that a
  taky user's chat and position reach side A through the uplink; and that
  every mesh message was MLS-encrypted.
- [`build`] The wheel installs in a clean environment, passes
  `op-tak-gateway selftest`, and runs the README quickstart
  (`packaging/quickstart-check.sh`: two gateway processes, `send` into side
  A, `watch` on side B). Standalone binaries are built on x86_64 and arm64
  Linux runners, and each one passes `selftest` and the quickstart on its
  own architecture.

## Not yet tested

- Real ATAK, iTAK or WinTAK devices and the official TAK Server. CI uses
  PyTAK, takproto and taky, which are independent open-source
  implementations of the same protocols. FreeTAKServer is not tested.
- Bluetooth LE (`mesh.ble`), and real radios of any kind. Bandwidth and
  latency figures above for Bluetooth are planning numbers, not
  measurements from this project.
- The internet relay (`mesh.relay_url`).
- `multicast.output_format = "protobuf"` with real TAK clients (CI checks
  protobuf input on multicast, and XML output).
- PKCS#12 bundles issued by the official TAK Server (CI uses bundles made
  with the `cryptography` library).
- Long runs (days), many gateways (more than three), many clients, and
  loss or reordering on the link between gateways.
- macOS and Windows hosts. The gateway was run on macOS (Apple Silicon) by
  hand during development; CI runs Linux only. Windows is not supported.
- The container image on hosts other than the GitHub Linux runners.

## Guides

- [docs/INTEGRATION.md](docs/INTEGRATION.md): deployment recipes (field
  kit, command post uplink, vehicles, a relay-only mesh, TLS clients,
  systemd, containers) and how to embed the gateway in your own product.
- [docs/CONFIGURATION.md](docs/CONFIGURATION.md): every option.
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md): message flow, the mesh
  envelope, dedup, rate limiting, failure handling.
- [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md): symptoms and fixes.
- [docs/SDK-ASKS.md](docs/SDK-ASKS.md): what we asked the SDK team for, and
  the workarounds in the meantime.
- [CHANGELOG.md](CHANGELOG.md), [CONTRIBUTING.md](CONTRIBUTING.md).

## License

Copyright Offline Protocol, Inc. Licensed under the GNU Affero General
Public License v3.0 only ([LICENSE](LICENSE)), the same as the Offline
Protocol SDK it is built on. If you cannot meet the AGPL's terms (for
example, you want to ship it inside a closed-source product or offer it as
a network service without publishing your changes), a commercial license
is available from Offline Protocol: https://offlineprotocol.com

TAK, ATAK, iTAK and WinTAK are names of the TAK Product Center's software.
This project is not affiliated with or endorsed by the TAK Product Center.
