# Architecture

This document describes how one event travels from a TAK client on one
side to TAK clients on another, and what the gateway does when things go
wrong. The code is small: start at `src/op_tak/gateway.py`.

## Parts

```mermaid
flowchart LR
  subgraph TAKside[TAK side]
    MC[Multicast<br/>tak_io.Multicast]
    TCP[TCP / TLS endpoint<br/>tak_io.StreamListener]
    SRV[TAK Server link<br/>tak_io.ServerLink]
  end
  subgraph GW[Gateway]
    HUB[Local hub<br/>dedup + bridging]
    POL[Policy<br/>rules, stale, dedup, size]
    SCH[Scheduler<br/>priority, coalescing, rates]
  end
  subgraph Mesh[Mesh]
    SDK[SdkMesh<br/>Offline Protocol engine]
  end
  MC --> HUB
  TCP --> HUB
  SRV --> HUB
  HUB --> POL --> SCH --> SDK
  SDK -- from other gateways --> POL
  POL -- emit, flow-tagged --> MC & TCP & SRV
```

| Module | Job |
|--------|-----|
| `cot.py` | The CoT event model, XML parsing (with `defusedxml`) and writing, flow tags |
| `takproto.py` | TAK Protocol Version 1: the `TakMessage` protobuf (hand-written codec, checked against the reference `takproto` package in CI), mesh framing and stream framing |
| `framing.py` | Splits a TCP byte stream into events, detecting XML or protobuf per event |
| `codec.py` | Datagram and stream decoding, TakControl negotiation messages, pings |
| `tak_io.py` | Multicast sockets, the streaming endpoint, the TAK Server client, TLS contexts |
| `policy.py` | Admission: allowlist, stale, size, duplicates, out-of-order positions, flow tags |
| `gateway.py` | The local hub, the scheduler and the wiring between all parts |
| `envelope.py` | What one gateway sends another over the mesh |
| `mesh.py` | The Offline Protocol engine, its transports, and the set of known gateways |
| `status.py` | The HTTP status endpoint |
| `selftest.py` | Two gateways in one process, used by `op-tak-gateway selftest` and the tests |

## From a TAK client to the mesh

1. **Hear it.** A datagram arrives on 239.2.3.1:6969 or 224.10.10.1:17012,
   or a TAK client writes to the TCP or TLS endpoint, or the TAK Server
   sends something on the uplink. The gateway decodes XML or TAK
   protobuf (mesh framing on multicast, stream framing on TCP), whichever
   it is, per message. Anything that does not parse is counted and
   dropped; on a stream, garbage closes that connection.
2. **Local hub.** The `(uid, time)` pair is checked against the hub's
   duplicate memory, so the same event heard on multicast and on TCP is
   handled once. The gateway then bridges it between its own local
   connections according to `[local]` (for example, a WinTAK on the TCP
   endpoint sees the phones on multicast). Control messages and pings stay
   on their connection. Addressed events (direct or team chat, a
   `<marti><dest>` list) go only to the TAK Server unless
   `forward.addressed_events = "broadcast"`.
3. **Admission** (`Policy.admit_local`), in this order:
   - addressed events are refused (default);
   - events carrying another gateway's `_flow-tags_` stamp are refused (this
     is loop prevention: they came from the mesh) but remembered, so the
     copy that arrives over the mesh is a duplicate;
   - control and ping types are refused;
   - events larger than `max_event_bytes` are refused;
   - the type must match a rule;
   - the event must have more than `min_stale_remaining` left before stale;
   - the `(uid, time)` pair must be new;
   - in `latest` mode, an event older than the newest one seen for that
     uid is refused (out of order).
   Every refusal is counted under `policy.to_mesh.<reason>` in `/status`.
4. **Scheduler.** Admitted events wait in two places. Reliable events sit
   in a priority queue (critical, high, medium, low; first come first
   served within a priority). Latest-mode events sit in a table keyed by
   rule and uid, so a newer position replaces the waiting one
   (`scheduler.coalesced`). The scheduler picks the most important event
   whose rule has a token in its bucket (`rate`, `burst`) and, for latest
   mode, whose `min_interval` has passed for that uid. A global token
   bucket (`mesh.max_events_per_second`, `mesh.burst`) then gates every
   send. Rule limits shape traffic rather than drop it: a chat that has to
   wait keeps its place. When more than `queue_limit` events wait, the
   least important reliable event is dropped, otherwise the oldest
   position (`scheduler.queue_overflow`). An event that goes stale while
   waiting is dropped (`scheduler.stale_in_queue`).
5. **Envelope.** The event is encoded as a TAK Protocol Version 1
   `TakMessage`. Detail elements that the protocol has typed fields for
   (contact, group, precision location, status, takv, track) go into those
   fields when doing so loses nothing; everything else stays as XML in
   `xmlDetail`. The bytes are compressed with zlib, with or without a
   preset dictionary of strings ATAK repeats, whichever is smallest, and
   sent as text: `OPTAK1 ` plus base64 of a flags byte and the payload. An
   ATAK position is about 340 bytes this way and a GeoChat about 350.
6. **Fan out.** The event goes to every gateway in the forwarding set
   (`SdkMesh.targets`), each as its own SDK message to that gateway's
   `off1...` address:
   - SDK priority from the rule;
   - `expires_at_ms` = the earlier of the event's stale time and now plus
     the rule's `max_age`;
   - in `latest` mode, the previous message for the same uid to the same
     gateway is cancelled if it has not left yet, and when the gateway is
     directly connected the send is ephemeral (no store and forward). If
     an ephemeral send is not possible (no session yet) it falls back to a
     normal send.
7. **The SDK** encrypts the message end to end with MLS for that
   recipient, picks a transport (peer streams over TCP, Bluetooth LE, the
   relay), carries it across intermediate Offline Protocol devices if
   needed, and stores it while no path exists, until it expires.

## From the mesh to TAK clients

1. The SDK delivers a message with its sender address. Messages that do
   not start with `OPTAK1 ` or `OPTAKC1 ` belong to other applications and
   are ignored. If `mesh.allowed_gateways` is set and the sender is not in
   it, the message is ignored. A message the SDK reports as not encrypted
   is counted (`received_unencrypted`); with `require_encryption` on it
   should never happen, and CI checks the counter stays at zero.
2. The sender becomes a proved gateway (it holds the key for its address).
3. `Policy.admit_mesh` runs the same checks as above (rules, stale,
   duplicates, size, order), with the receiving gateway's own rules. Each
   gateway decides for itself what it accepts.
4. The event is stamped with this gateway's uid in `_flow-tags_` and
   written to multicast (chat to the chat group, everything else to the SA
   group), to every TCP and TLS client, and to the TAK Server, according to
   `[forward].to_*`. Its `(uid, time)` goes into the hub's duplicate
   memory, so hearing it back from the LAN (multicast loopback, or a client
   that re-sends it) does nothing.

## How gateways find each other

- **Links.** The SDK's peer streams connect hosts: by DNS-SD on the LAN
  (`mesh.lan_discovery`), or by the endpoints in `mesh.peers`. Bluetooth LE
  and the relay are other links. Any Offline Protocol device can be in
  between; it relays encrypted traffic it cannot read.
- **Greeting.** When the SDK reports a neighbour, the gateway sends it a
  hello (`OPTAKC1 ` plus a small JSON object: gateway uid, callsign,
  version, and the addresses of gateways it knows). A gateway answers with
  its own hello. Either message proves the sender is a gateway. A
  neighbour that does not answer (a phone running another Offline
  Protocol app, a relay) is greeted again every 5 seconds while it is in
  range, and is never added to the forwarding set.
- **Learning.** Addresses named in a hello are added as unproved hints and
  greeted (every 30 seconds until they answer, since such a hello may
  have to wait in store and forward). When a gateway proves itself, the
  others are told, so gateways that are never in range of each other
  learn of each other through a gateway in the middle.
- **Static.** `mesh.gateways` lists addresses to forward to regardless,
  for gateways that no other gateway will name.

Every gateway sends each event straight to every other gateway it knows.
Events are not relayed gateway to gateway; the SDK does the multi-hop
part. That keeps loop prevention simple (one flow tag per crossing) and
means one gateway going down does not cut off the others, but it costs one
message per gateway pair. Up to about ten gateways this is fine; beyond
that see [SDK-ASKS.md](SDK-ASKS.md).

## Duplicates and loops

There are three layers:

1. **Hub memory** (`(uid, time)`, per gateway): the same event heard on
   several local inputs is processed once, and an event this gateway
   emitted is not taken in again.
2. **Policy memory** (`(uid, time)`, separate for each direction): the same
   event never crosses twice, even if a TAK Server replays its stored
   events on reconnect. Entries last at least `dedup_window`, and until the
   event's stale time if that is later (at most 24 hours), so replays of
   long-lived markers are caught.
3. **Flow tags**: every event a gateway brings off the mesh carries
   `<_flow-tags_ opTakXXXX="time"/>`. Another gateway on the same LAN that
   hears it does not send it to the mesh again
   (`forward_foreign_gateway_traffic = false`).

A position update has a new `time`, so it is a new event; an unchanged
marker re-sent by ATAK has the same `time`, so it is a duplicate.

## Rate limiting and the link

The gateway cannot see the link's real capacity. The SDK does not report
it. So the limits are set by configuration:

- per rule (`rate`, `burst`, and `min_interval` for positions), and
- for everything (`mesh.max_events_per_second`, `mesh.burst`).

When the link is slower than the limits, messages pile up in the SDK's
own queue (bounded: 200 per peer, 2000 in all, oldest dropped first) and
expire at their stale time. Positions do not pile up, because a newer one
cancels the older one that has not left yet. Size the limits for the
slowest link in the path; [INTEGRATION.md](INTEGRATION.md#size-it-for-the-link)
has worked numbers.

## Failure handling

| What fails | What happens |
|------------|--------------|
| The link between gateways | The SDK holds reliable events (chat, markers, emergencies) and delivers them when a path returns, unless they have gone stale or passed `max_age`. Positions in the queue are replaced by newer ones, so after a long gap the far side gets the current picture, not a replay |
| A gateway restarts | Its identity and the SDK's pending queue survive in `state_dir`. The duplicate memory does not, so the first replay from a TAK Server after a restart may send events again; receivers drop them if they still remember them |
| A TAK client disconnects | It is removed. Its events already admitted keep going |
| A slow TAK client | Writes to it are buffered up to 1 MiB, then the gateway drops events for that client (`tx_dropped`) rather than block the others |
| The TAK Server goes away | The link reconnects with backoff (`reconnect_min` to `reconnect_max`). Events for the server are not queued while it is down; the server's own clients catch up from the server |
| One mesh carrier does not start (no Bluetooth adapter, relay down) | Logged, shown in `/status` under `mesh.carriers`, and the others run. If none start, the gateway exits with an error |
| Malformed or hostile input | XML is parsed with `defusedxml` (no entity expansion, no external entities). A stream message over 1 MiB closes that connection, and events over `max_event_bytes` are never forwarded. Compressed mesh payloads are refused if they inflate past 256 KiB. Unknown envelope versions are refused |
| Clock skew | Events are judged stale by the receiving gateway's clock. A gateway minutes behind will drop fresh events as stale; keep clocks on GPS or NTP |

## The wire format between gateways

Content is UTF-8 text, as the SDK carries text:

- `OPTAK1 ` + base64( flags byte, payload )
  - flags `0`: payload is a `TakMessage` (TAK Protocol Version 1 protobuf)
  - flags `1`: zlib-compressed `TakMessage`
  - flags `2`: zlib-compressed with the preset dictionary `ZDICT_V1`
    (`src/op_tak/envelope.py`)
- `OPTAKC1 ` + JSON hello: `{"t": "hello", "gw": uid, "cs": callsign,
  "v": version, "known": [addresses], "reply": bool}`

Any other flag value or prefix is refused. A future format will use a new
prefix or flag, so 0.1 gateways ignore what they do not understand rather
than misread it.
