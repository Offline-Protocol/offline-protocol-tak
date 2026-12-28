<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/Offline-Protocol/offline-protocol-sdk/0f8df3f605ef7780cda600639d70e7d3983f92fc/docs/assets/logo-white.png">
    <img src="https://raw.githubusercontent.com/Offline-Protocol/offline-protocol-sdk/0f8df3f605ef7780cda600639d70e7d3983f92fc/docs/assets/logo-black.png" width="120" alt="Offline Protocol logo">
  </picture>
</p>

# Offline Protocol TAK Gateway

> Exchange positions, chat and map overlays between separate TAK networks over intermittent links.

[![CI](https://github.com/Offline-Protocol/offline-protocol-tak/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Offline-Protocol/offline-protocol-tak/actions/workflows/ci.yml?query=branch%3Amain)
[![release v0.1.2](https://img.shields.io/badge/release-v0.1.2-orange.svg?logo=github)](https://github.com/Offline-Protocol/offline-protocol-tak/releases/tag/v0.1.2)
[![Python SDK v0.36.0](https://img.shields.io/badge/Python%20SDK-v0.36.0-orange.svg?logo=pypi)](https://pypi.org/project/offline-protocol-sdk/0.36.0/)
[![License](https://img.shields.io/badge/license-AGPL--3.0--only%20or%20Commercial-blue.svg)](#license)
[![Platforms](https://img.shields.io/badge/platforms-Linux%20%7C%20macOS-lightgrey.svg)](#install)

A gateway at each site exchanges selected Cursor-on-Target (CoT) events with its peers.
Teams can retain their existing TAK clients and connect a remote site to a central TAK Server through a [TLS uplink](examples/configs/tak-server-uplink.toml).

**Licensing** — [AGPL-3.0-only](LICENSE) or a [commercial agreement](#license) with Offline Protocol, Inc.

## Features

- **TAK Clients** — Connect ATAK, iTAK and WinTAK over multicast, TCP or TLS without installing a plugin ([connections](#connect-tak-clients)).
- **Cursor-on-Target** — Read XML and TAK Protocol Version 1, including protobuf mesh and stream frames.
- **TAK Server** — Connect a local network to a server over TLS with a client certificate ([example](examples/configs/tak-server-uplink.toml)).
- **Event Filters** — Choose which positions, chats, emergencies, markers, routes and drawings cross the mesh ([rules](docs/CONFIGURATION.md#forwardrules)).
- **Position Updates** — Replace a queued position with the newest report for that user. Set a rate limit for each event type.
- **Store and Forward** — Queue chat and markers across a disconnection until they expire or a path returns.
- **Client Replay** — Show newly connected clients the latest unexpired positions, markers, routes and drawings.
- **Peer Discovery** — Find gateways on the LAN with DNS-SD or configure peer endpoints explicitly.
- **End-to-End Encryption** — The [Offline Protocol SDK](https://github.com/Offline-Protocol/offline-protocol-sdk) encrypts events between gateways with MLS.
- **Loop Prevention** — Suppress duplicate events and recognize traffic returning from the mesh ([architecture](docs/ARCHITECTURE.md#duplicates-and-loops)).

> **Before deployment**, set `mesh.allowed_gateways` on each gateway. An empty allowlist permits any reachable gateway that completes the handshake to receive forwarded traffic. See the [security model](#security-model).

## Integration assessment

The gateway reads Cursor-on-Target XML and the published [TAK Protocol v1 schemas](https://github.com/TAK-Product-Center/atak-civ/tree/main/takproto). It filters events, queues them for delivery and preserves unfamiliar XML details. The [mesh envelope](docs/ARCHITECTURE.md) is specific to this gateway. Forwarding an event does not validate its operational content.

**Compatibility limit on `main`.** The gateway rejects events carrying `caveat` or `releasableTo` handling attributes and protobuf `extensionDetails`. It cannot preserve those fields across conversions. Earlier releases can silently discard them. Do not rely on this gateway to enforce access or disclosure policies.

Evaluate the gateway with two isolated networks. Verify which event types cross the link, how position updates recover after an outage and which clients receive replayed events. CI uses independent TAK implementations. Validation with the target devices and official TAK Server remains a deployment step.

[Integration guide](docs/INTEGRATION.md) · [Security model](#security-model) · [Test coverage](#what-is-tested) · [Validation gaps](#not-yet-tested)

## Install

| Option | When to use it | How |
|--------|----------------|-----|
| Standalone binary | Linux x86_64 or arm64 with glibc 2.35 or later. No separate Python installation required | `gh release download v0.1.2 -R Offline-Protocol/offline-protocol-tak -p 'op-tak-gateway-*-linux-x86_64.tar.gz'` (or `arm64`), unpack, run `./op-tak-gateway selftest` |
| Python wheel | Python 3.11+ on Linux x86_64 or arm64 with glibc 2.34+, or Apple Silicon macOS 14+ | `gh release download v0.1.2 -R Offline-Protocol/offline-protocol-tak -p '*.whl'`, then `pip install offline_protocol_tak-0.1.2-py3-none-any.whl` (pulls `offline-protocol-sdk` 0.36.0 from PyPI) |
| Container | Docker or Podman hosts | `docker build -f docker/Dockerfile -t offline-protocol-tak .`, run with `--network host` for multicast access to the client network |
| [From source](#building-the-gateway) | Development | `pip install -e '.[dev]'` |

Downloads are available from [GitHub Releases](https://github.com/Offline-Protocol/offline-protocol-tak/releases).
You need repository access and either `gh auth login` or a signed-in browser. Check downloads against `SHA256SUMS` from
the same release (`sha256sum -c SHA256SUMS --ignore-missing`). Nothing is
published to PyPI or a container registry yet.

The SDK's Linux wheels need glibc 2.34 or later (Debian 12, Ubuntu 22.04,
Raspberry Pi OS bookworm and newer). There is no wheel for musl (Alpine).

For a service install with systemd, see
[deploy/systemd/op-tak-gateway.service](deploy/systemd/op-tak-gateway.service)
and [docs/INTEGRATION.md](docs/INTEGRATION.md#run-it-as-a-service).

## Quick Start

**Local evaluation · 10 minutes.** Verify that a position and a chat message cross between two gateways on one computer. The gateways
communicate only over the mesh. Use Python 3.11 or later on Linux or
Apple Silicon macOS and sign in to the GitHub CLI (`gh`) with an account
that can read the [private release](https://github.com/Offline-Protocol/offline-protocol-tak/releases/tag/v0.1.2).

```bash
# 1. Download the wheel from the release and install it
gh release download v0.1.2 -R Offline-Protocol/offline-protocol-tak -p '*.whl'
python3 -m venv ~/op-tak && . ~/op-tak/bin/activate
pip install offline_protocol_tak-0.1.2-py3-none-any.whl

# 2. Check the install: two gateways in one process pass a position and a chat
op-tak-gateway selftest

# 3. Write the two example configs, then start side A and side B in two terminals
mkdir -p ~/op-tak-lab && cd ~/op-tak-lab
op-tak-gateway example lab-loopback-a > lab-a.toml
op-tak-gateway example lab-loopback-b > lab-b.toml
op-tak-gateway run -c lab-a.toml        # terminal 1
op-tak-gateway run -c lab-b.toml        # terminal 2
```

In each new terminal, run `source ~/op-tak/bin/activate` and `cd ~/op-tak-lab` first.

The example configs ship inside the wheel and the binary
(`op-tak-gateway example` lists them), and are also in
[examples/configs](examples/configs) and in the release archives.

Side A serves TAK clients on `127.0.0.1:8087` and side B on
`127.0.0.1:8097`. Multicast is off in these two configs, so the only path
between them is the mesh on `127.0.0.1:7878`. Without `OP_TAK_STORE_KEY`
set, each gateway creates a store key file in its state directory and logs
a warning. Use this default only for local evaluation. See [Security model](#security-model) for deployment settings.

```bash
# 4. Check that A has found B over the mesh ("proved": true)
curl -s http://127.0.0.1:8088/status | grep '"proved"'

# 5. Watch side B the way a TAK client would
op-tak-gateway watch --to 127.0.0.1:8097

# 6. In another terminal, send a position and a chat into side A
op-tak-gateway send --to 127.0.0.1:8087 --callsign QS-1 --uid QUICKSTART-1
op-tak-gateway send --to 127.0.0.1:8087 --chat "hello from side A"
```

Both events print in the `watch` window on side B. CI runs these steps
against the wheel (with the configs written by `op-tak-gateway example`) and
against both binaries (`packaging/quickstart-check.sh`). To try
it with real TAK clients, point ATAK or WinTAK at side A's endpoint (see
[Connect TAK clients](#connect-tak-clients)) and another at side B's.

For deployment, start with
[examples/configs/minimal.toml](examples/configs/minimal.toml) and the
recipes in [docs/INTEGRATION.md](docs/INTEGRATION.md).

## Building the Gateway

From the repository root, use Python 3.11 or later in a virtual environment.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e '.[dev]'
op-tak-gateway selftest
```

The self-test sends a position and a chat between two gateways on the same computer.
For service and container installations, see the [integration guide](docs/INTEGRATION.md).

## Architecture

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

1. **Receive events.** The gateway accepts XML and TAK Protocol Version 1 frames from local multicast groups, connected clients and an optional TAK Server.
2. **Apply forwarding rules.** The gateway checks event type, size, age and rate, suppresses duplicates by UID and time, and keeps the latest unsent position per user.
3. **Deliver across the mesh.** The SDK encrypts each event for its destination gateway. Reliable events can wait for connectivity until they go stale or reach the configured `max_age`.
4. **Distribute locally.** The receiving gateway forwards events to local multicast groups, clients and the configured TAK Server. It marks forwarded events to prevent loops and retains selected current events for new clients.

Gateways discover peers using DNS-SD or configured endpoints. Peer announcements can identify additional gateways beyond the local network. See the [message flow](docs/ARCHITECTURE.md).

## Connect TAK clients

On a shared Wi-Fi network, ATAK, iTAK and the gateway use situational awareness multicast (`239.2.3.1:6969`) and All Chat Rooms (`224.10.10.1:17012`) by default.

When multicast is unavailable, configure a streaming connection.

- ATAK: Settings, Network Preferences, TAK Servers, Add. Address: the
  gateway's IP. Port: `8087`. Protocol: TCP.
- WinTAK: Settings, Network, Manage Server Connections, add a streaming
  connection to the gateway's IP, port `8087`, TCP.
- iTAK: Settings, Network, Servers, add the gateway's IP and port `8087`
  with TCP (or `8089` with SSL if you enabled the TLS endpoint).

The endpoint offers TAK Protocol Version 1 to clients that ask for it
(TakControl negotiation, as TAK Server does) and speaks XML to the rest.

## Configuration summary

Each gateway reads one TOML file. The table lists the principal deployment settings.

| Option | Default | What it does |
|--------|---------|--------------|
| `gateway.state_dir` | `./op-tak-state` | Where the gateway's mesh identity and queues live. Keep it across upgrades |
| `gateway.store_key_env` | `OP_TAK_STORE_KEY` | Environment variable with the 32-byte key that seals that state |
| `mesh.listen` | `0.0.0.0:7878` | Peer-stream listener other gateways dial |
| `mesh.peers` | `[]` | Peer-stream endpoints to dial (`host:port`) |
| `mesh.lan_discovery` | `true` | Find other gateways on the LAN over DNS-SD |
| `mesh.gateways` | `[]` | `off1...` addresses of gateways that are not in range (never expire) |
| `mesh.allowed_gateways` | `[]` | The only gateways accepted. Empty means any gateway that greets this one; `run` and `check-config` warn about that |
| `mesh.gateway_expiry` | `30m` | Forget a learned gateway that has been silent this long |
| `mesh.retry_max_delay` | `30s` | Longest pause between retries of an unacknowledged message. Raise it on slow multi-hop radio paths |
| `multicast.interface` | system default | IPv4 address of the client-facing interface |
| `tcp.listen` | `0.0.0.0:8087` | Streaming endpoint for TAK clients |
| `server.enabled` | `false` | Uplink to a TAK Server (TLS, client certificate or PKCS#12) |
| `local.replay_to_new_clients` | `true` | Show a client that connects the newest SA per uid (`local.replay_types`) |
| `forward.rules` | positions, chat, emergency, casevac, markers, routes, drawings | What crosses the mesh, how often, at what priority |

Every option, with defaults and examples: [docs/CONFIGURATION.md](docs/CONFIGURATION.md).
Check a file with `op-tak-gateway check-config -c gateway.toml`.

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
  (print each with `op-tak-gateway address`, or read `mesh.address` from
  `/status` on a running one). Gateway messages from any other address are
  then ignored and counted (`rejected_sender`), and nothing is sent to it.
  The SDK still relays other devices' encrypted traffic, which it cannot
  read. `run` and `check-config` print a warning while the list is empty.
- **The peer set.** Only gateways that answered a hello (and the ones you
  list) get events. Addresses that another gateway merely names get a
  hello, never traffic, and at most 16 such hints are kept at a time, so a
  hostile hello cannot make your gateway send your traffic to made-up
  addresses or push real gateways out of the set.
- **Input checks.** Every event, from the LAN, a client, the TAK Server or
  another gateway, is checked when it is parsed: XML without entity
  expansion, coordinates within range, finite numbers, sane times, and
  nesting at most 32 levels deep. A bad event is dropped and counted
  (`rx_bad`), and the connection it came on stays open.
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

## Limits

- **Storage speed.** The SDK flushes its state to `state_dir` durably, on
  the thread that also moves every message, so slow storage holds up
  traffic in both directions while a flush waits. Measured with the
  Offline Protocol MAVLink bridge on CI runners: single SDK calls of up to
  about 1 s on the runner's disk, none with the state on tmpfs. Put
  `state_dir` on an SSD, eMMC or a high-endurance SD card, not a slow SD
  card, USB stick or network file system (and not tmpfs: it holds the
  gateway's identity).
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
- **Latency.** Measured in CI (workflow `netsim`, real gateway processes
  over a link impaired with tc netem, four runs of the 0.1.2 code; the
  95th percentile of chat and marker delivery): clean 0.02 to 0.27 s, 5 %
  loss 0.02 to 0.28 s, 20 % loss 0.34 to 0.89 s, 300 ms delay with jitter
  0.46 to 0.52 s, reordering 0.06 to 0.21 s, 20 % duplication 0.02 to
  0.32 s. At 50 % loss each way everything still arrived, but the 95th
  percentile was 143 to 461 s and the slowest message took 3 to 8 minutes,
  and in one run of four the newest position (2 minutes to live) expired
  on the way. After the link between two gateways goes dark, everything
  queued, the newest position included, arrived 14 to 17 s after a 30 s
  outage ended and 23 to 39 s after a 90 s outage ended. With 50 TAK
  clients on one gateway the 95th percentile was 0.07 to 0.89 s; a chat
  sent into a flood of 20,000 positions crossed in 1.9 to 4.5 s. None of
  this has been measured over radios. Over Bluetooth hops, expect several seconds per hop.
  Positions are rate limited on purpose, so a moving user updates at most
  every `min_interval` on the far side.
- **Store and forward.** When no path exists, the SDK holds reliable events
  until they go stale or reach the rule's `max_age` (2 minutes for
  positions, 24 hours for chat by default), then drops them. Positions that
  a newer one replaces are withdrawn before they are sent. The queue is
  sealed in `state_dir` and survives a restart of the sending gateway. A
  learned gateway that is silent for `mesh.gateway_expiry` (30 minutes) is
  dropped and stops being queued for until it says hello again; list a
  site in `mesh.gateways` to keep queueing for it through longer outages.
  The SDK queue is bounded (200 messages per gateway, 2000 in all, oldest
  dropped first). If the SDK gives up on a chat, marker, route, drawing or
  emergency before it has gone stale (for example after its retries over
  a very lossy link), the gateway sends it again, up to four times. A
  message that went out and was not acknowledged is retried with backoff
  up to every `mesh.retry_max_delay` (30 s; the SDK's own default is 5
  minutes).
- **Clients that connect later.** A TAK client that connects to the TCP or
  TLS endpoint gets the newest unexpired position, marker, route, drawing
  and emergency per uid at once (`local.replay_types`). GeoChat is not
  replayed by default, so a chat that arrived before a client connected is
  not shown to it; add `"b-t-f"` to `replay_types` if it should be.
  Multicast listeners get no replay.
- **What not to send.** Video, imagery, data packages and mission packages
  (the Marti HTTP API is not bridged), high-rate sensor or ADS-B/AIS feeds,
  and large KML/shape layers. The default size limit is 16 KB per event.
- **Addressing.** The gateway does not do TAK Server's per-user and per-team
  routing. Events addressed to particular people (a direct or team GeoChat,
  a `<marti><dest>` list) are kept off the mesh by default, and also are
  not passed between this gateway's own clients: they go only to the TAK
  Server uplink, which routes them. With no uplink, a direct or team chat
  between two clients of the same gateway is dropped (counted as
  `local.addressed_not_bridged`); use All Chat Rooms instead. Set
  `forward.addressed_events = "broadcast"` only if everyone may read them,
  on both the sending and the receiving gateway: each applies its own
  setting.
- **Idle connections.** The TCP endpoint takes up to `tcp.max_clients` (64)
  connections and closes one only after `tcp.idle_timeout` (5 minutes) of
  silence, so a host on the network can hold every slot with idle
  connections. Keep the endpoint on a network you trust, or use the TLS
  endpoint with client certificates.
- **Clocks.** Stale handling uses each gateway's clock. Keep gateways on
  GPS or NTP time: a position whose stale time has passed by the receiving
  gateway's clock is dropped there, so a gateway a few minutes ahead drops
  fresh positions. Gateways still connect and pass chat with clocks hours
  apart (CI: 90 s, 10 minutes and 2 hours either way; measured to connect
  at 1 hour but not at 24 hours apart). Each gateway shows the others'
  clock offsets on `/status` (`clock_offset_s`) and logs a warning past a
  minute. Days apart (more than 48 hours ahead or 30 days behind), the SDK
  refuses the other side and the gateway logs `STALE_CONTROL_FRAME`.
- **Not included.** An ATAK plugin, TAK Server federation, data package
  transfer, and an Android companion app. See
  [docs/INTEGRATION.md](docs/INTEGRATION.md#what-comes-next).

## What is tested

[![Network simulations on main](https://github.com/Offline-Protocol/offline-protocol-tak/actions/workflows/netsim.yml/badge.svg?branch=main)](https://github.com/Offline-Protocol/offline-protocol-tak/actions/workflows/netsim.yml?query=branch%3Amain)
[![Extended fuzz tests on main](https://github.com/Offline-Protocol/offline-protocol-tak/actions/workflows/fuzz-long.yml/badge.svg?branch=main)](https://github.com/Offline-Protocol/offline-protocol-tak/actions/workflows/fuzz-long.yml?query=branch%3Amain)
[![Soak on main](https://github.com/Offline-Protocol/offline-protocol-tak/actions/workflows/soak.yml/badge.svg?branch=main)](https://github.com/Offline-Protocol/offline-protocol-tak/actions/workflows/soak.yml?query=branch%3Amain)

CI exercises CoT parsing, two-gateway delivery, TAK interoperability, network outages and installation. Longer fuzz and soak runs check malformed traffic and sustained load.

<details>
<summary>Test scenarios, measurements and pass criteria</summary>

Every item below runs in GitHub Actions on every push and pull request
(workflows `ci` and `netsim`, jobs named in brackets), on every release
build (workflows `build` and `release`), or where marked, in the long
workflows `soak` and `fuzz-long` (on demand and weekly).

- [`unit`] On Python 3.11, 3.12 and 3.13: CoT XML parsing and writing
  (including refused entity expansion), refusal of impossible input in
  XML and protobuf alike (latitude and longitude out of range, NaN and
  infinite numbers in the point and in typed detail fields, out-of-range
  times, nesting 5000 levels deep), a client that sends such events
  keeping its connection while its next good event crosses, an event one
  client cannot be written to not stopping the others, TAK Protocol Version 1 encoding
  checked both ways against `takproto` on Google's protobuf runtime (mesh
  and stream framing, every typed detail field), the stream splitter for
  mixed XML and protobuf, duplicate suppression, stale and size limits, the
  allowlist, out-of-order positions, flow tags and loop prevention,
  addressed-event handling (including the receiver applying its own
  setting), control types never crossing, the gateway peer set (proving;
  hints getting no traffic until they answer; at most 16 hints per hello
  and 16 kept; hints never evicting proved gateways; expiry of quiet
  gateways and old hints; keepalive hellos; static gateways never
  expiring), the replay of recent SA to a client that connects later (and
  not of chat, not of stale events, and not when turned off), the
  multicast echo filter, the `mesh.allowed_gateways` warning in
  `check-config`, the bundled example configs matching `examples/configs`,
  the scheduler (priority, coalescing of
  positions, per-rule and global rate limits, queue limit), the mesh
  envelope (including a zip-bomb refusal), configuration validation of every
  example file, the local hub, TakControl negotiation, and the status
  endpoint. Fuzz and property tests (Hypothesis and seeded mutation,
  thousands of cases each) on the CoT XML parser, the TAK protobuf
  decoder, mesh (UDP) and stream (TCP) framing, the stream splitter cut at
  random points, the mesh envelope and hello decoders, and the TCP, TLS,
  multicast, mesh and status endpoints; 3000 random configurations must
  load or be refused with a clear error. Clock handling: hellos that
  outlive hours of skew, only the newest hello queued per peer, per-peer
  clock offsets and the warning. A gateway expired for silence not coming
  back from another gateway's hello. A chat the SDK gave up on being sent
  again, and not when expired or stale; the SDK retry ceiling set from
  `mesh.retry_max_delay`. The TAK Server uplink against a
  server with a certificate from an untrusted CA, a server that does not
  speak TLS, one that rejects the gateway's client certificate, one that
  closes every connection, one that accepts and says nothing, and one that
  drops or restarts (it backs off, says why in `last_error`, and comes
  back).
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
  ignored and sent nothing. Store and forward: with gateway B stopped,
  gateway A queues a chat and a position, a newer position withdraws the
  queued one (`superseded_cancelled`), and when B restarts with the same
  state it receives the chat and only the newer position, and a TAK client
  that connects to B afterwards is shown both through the replay; and a
  chat queued while B is down survives a restart of A and still reaches B.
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
  taky user's chat and position reach side A through the uplink; that a
  PyTAK client that connects to gateway B after the events crossed is
  shown the marker, route and drawing but not the chat; that every mesh
  message was MLS-encrypted; and that when taky is stopped and started
  again, gateway B reconnects and a taky user's chat still reaches side
  A. [`interop (impaired)`] runs all of it again with 20 % packet loss and
  200 ms delay with jitter (tc netem) on the mesh link.
- [`netsim`, all jobs] Real gateway processes in Linux network
  namespaces, with their TAK clients on separate namespaces and the
  gateways joined only by mesh links (`tests/netsim/netlab.py`).
  [`impairment`] With tc netem on the mesh link from before the gateways
  start (clean, 5, 20 and 50 % loss, 300 ms delay with 100 ms jitter, 25 %
  reordering, 20 % duplication): every chat and marker sent each way
  arrives exactly once, positions never go backwards on the far side and
  the newest arrives (at 50 % loss it may expire first, and that is
  measured), no client gets malformed XML, memory stays under 300 MB, and
  no traceback is logged. [`faults`] A 30 s and a 90 s outage of the mesh
  link while both sides send: everything reliable arrives once afterwards,
  and the newest position. SIGKILL of the receiving gateway mid-traffic,
  then of the sending gateway while it holds queued chat, then a crash loop
  of five kills: nothing lost, nothing twice, addresses kept. Clock skew on
  one gateway (libfaketime) of 90 s, 10 minutes and 2 hours either way:
  the gateways connect, chat crosses both ways, and past a minute each
  reports the other's offset and logs it; 3 days ahead: the SDK's refusal
  is reported as `STALE_CONTROL_FRAME`; a wall clock that steps back 5
  minutes and then forward 2 hours mid-traffic loses nothing. Three
  gateways in a line on two separate segments (the outer two learn each
  other from the middle one and the SDK relays; a killed one is forgotten
  after `gateway_expiry` and learned again when it returns) and four on
  one segment (each event reaches every other site once). Multicast on and
  off, and replay of recent SA to clients that connect after a restart.
  [`load`] 50 clients on one gateway, 5 reading very slowly and 5 never
  reading (the normal ones get every event, 95th percentile under 10 s
  asserted, 0.07 to 0.89 s measured; the gateway disconnects clients that never read); a flood of 20,000 positions for
  2,000 units plus 20,000 multicast datagrams (queue stays at its limit,
  memory grows 61 to 73 MB, a chat sent in the middle crosses in 1.9 to
  4.5 s); oversized events; a storm of 300 connections (the excess refused,
  a new client still served); and a 3 minute soak.
- [`soak`, on demand and weekly] The soak for 25 minutes: positions,
  chat and markers both ways over a link with 2 % loss and 20 ms delay,
  memory and every queue sampled every 10 s (uploaded as `soak.csv`),
  failing on memory that keeps growing after warm-up, a queue without
  bound, or any chat or marker lost or delivered twice.
- [`fuzz-long`, on demand and weekly] The fuzz tests at 20 times the
  pull request case count on fresh random seeds, on Python 3.11 and 3.13.
- [`build`] The wheel installs in a clean environment, passes
  `op-tak-gateway selftest`, and runs the README quickstart
  (`packaging/quickstart-check.sh`: configs written with
  `op-tak-gateway example`, two gateway processes, `send` into side A,
  `watch` on side B). The sdist is checked to carry the examples and docs.
  Standalone binaries are built on x86_64 and arm64 Linux runners, and each
  one passes `selftest` and the quickstart on its own architecture, then is
  installed as a systemd service exactly as
  [docs/INTEGRATION.md](docs/INTEGRATION.md#run-it-as-a-service) says
  (`packaging/systemd-check.sh`): the service runs as `op-tak`, can read
  its configuration but not the store key file, answers `/health`, logs
  the `allowed_gateways` warning, and keeps its mesh address across a
  restart.
- [`verify-release`, run by `release` and by hand] After each release
  is published, it is
  downloaded with `gh` on x86_64 and arm64 Linux, checked against
  `SHA256SUMS`, and the README quickstart is followed from it with the
  wheel in a fresh venv and with the binary
  (`packaging/release-quickstart.sh`). The same script was run by hand on
  macOS (Apple Silicon) against the release.

</details>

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
- Runs longer than the 25 minute soak, more than four gateways, and more
  than 50 clients on one gateway.
- Outages longer than 90 s between gateways, and longer than
  `mesh.gateway_expiry` end to end (expiry is tested with a 2 minute
  `gateway_expiry` and a killed gateway; keepalives with a fake clock),
  and the SDK queue bounds (200 per gateway, 2000 in all) being reached.
- Throughput limits. Latency is measured (see [Limits](#limits)), and only
  the 50 client test asserts a figure (95th percentile under 10 s).
- Link impairment on a real radio, or asymmetric loss (netem impairs both
  directions equally).
- A TAK Server that presents the wrong certificate, refuses TLS or closes
  connections is tested against Python's TLS server, not taky or the
  official TAK Server; with taky, only a restart is tested.
- The systemd unit with the wheel installed in a virtualenv (CI installs
  the standalone binary), and on distributions other than Ubuntu 22.04.
- macOS and Windows hosts. The gateway was run on macOS (Apple Silicon) by
  hand during development; CI runs Linux only. Windows is not supported.
- The container image on hosts other than the GitHub Linux runners.

## Documentation

| Guide | What it covers |
|---|---|
| [TAK clients](#connect-tak-clients) | Client connections and protocol negotiation |
| [Integration](docs/INTEGRATION.md) | TAK clients, TAK Server, TLS, containers and systemd |
| [Configuration](docs/CONFIGURATION.md) | CoT filters, replay settings and rate limits |
| [Architecture](docs/ARCHITECTURE.md) | Event flow, the mesh envelope and duplicate suppression |
| [Troubleshooting](docs/TROUBLESHOOTING.md) | Symptoms, diagnostics and fixes |
| [SDK limitations](docs/SDK-ASKS.md) | Known constraints and workarounds |
| [Example configurations](examples/configs) | Reference configurations for evaluation and deployment |
| [Security model](#security-model) | Peer identity, trust and network exposure |
| [Test results](#what-is-tested) | CI coverage, [limits](#limits) and [untested scenarios](#not-yet-tested) |
| [Changelog](CHANGELOG.md) | Changes by version and [release downloads](https://github.com/Offline-Protocol/offline-protocol-tak/releases) |

## Integration and support

- **Deployment planning** — Review the [integration guide](docs/INTEGRATION.md), [security model](#security-model) and [operating limits](#limits).
- **Technical issues** — Use [GitHub Issues](https://github.com/Offline-Protocol/offline-protocol-tak/issues) to report a reproducible problem. Include the adapter version, platform and sanitized configuration.
- **Security reports** — Request a private reporting channel through [Offline Protocol](https://offlineprotocol.com). Keep credentials, network details and operational logs out of issue reports.
- **Commercial licensing** — Contact [legal@offlineprotocol.com](mailto:legal@offlineprotocol.com) with the intended deployment and distribution model.

## Support and trade compliance

The public repository provides software **as is**. It includes no dedicated technical support, custom integration or hosted services. Offline Protocol does not provide those services to restricted parties, in restricted jurisdictions or for restricted end uses where applicable sanctions or export controls prohibit them.

Use GitHub Issues for reproducible software defects and feature proposals. Share only synthetic examples. For U.S. guidance, consult [OFAC sanctions programs](https://ofac.treasury.gov/sanctions-programs-and-country-information) and [EAR Part 746](https://www.bis.gov/regulations/ear/746).

## Development

Run these checks from the repository root in the virtual environment from [Building the Gateway](#building-the-gateway).

```bash
ruff check src tests
pytest tests/unit
pytest tests/e2e
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for the full test setup and pull request guidelines.

## License

Copyright © Offline Protocol, Inc.

The gateway is **dual-licensed**.

- **GNU Affero General Public License v3.0 only** — See [LICENSE](LICENSE) for the AGPL-3.0-only terms.
- **Commercial license** — Contact [Offline Protocol, Inc.](mailto:legal@offlineprotocol.com) for terms covering this gateway.

The [Offline Protocol SDK](https://github.com/Offline-Protocol/offline-protocol-sdk#license) has its own licensing and
[trademark guidance](https://github.com/Offline-Protocol/offline-protocol-sdk/blob/main/TRADEMARKS.md).

TAK, ATAK, iTAK and WinTAK are names of the TAK Product Center's software.
This project is not affiliated with or endorsed by the TAK Product Center.
