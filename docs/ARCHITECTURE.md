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
   dropped; on a stream, garbage closes that connection. Parsing also
   refuses events no TAK client could place: a latitude outside -90 to 90,
   a longitude outside -180 to 180, NaN or infinite numbers, a height or
   error larger than 100,000 km, times before 1970 or after the year 9999,
   and elements nested more than 32 levels deep. XML and protobuf input
   get the same checks, so a bad event is refused where it enters and
   never reaches the mesh or another gateway.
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
     normal send. The gateway remembers the newest ephemeral position per
     uid for each gateway for 90 seconds; if that gateway then stops being
     directly connected (a dead TCP link takes the SDK up to about 45
     seconds to notice), those positions are sent again with store and
     forward, so the far side does not keep showing where a unit was
     before the outage.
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
   duplicates, size, order), with the receiving gateway's own rules,
   including its own `forward.addressed_events`: a sender set to
   `"broadcast"` cannot push direct or team chat onto a receiver set to
   `"drop"`. Each gateway decides for itself what it accepts. Every
   envelope is decoded with the same checks as local input, so an event
   another gateway should not have sent is refused here too.
4. The event is stamped with this gateway's uid in `_flow-tags_` and
   written to multicast (chat to the chat group, everything else to the SA
   group), to every TCP and TLS client, and to the TAK Server, according to
   `[forward].to_*`. Its `(uid, time)` goes into the hub's duplicate
   memory, so hearing it back from the LAN (multicast loopback, or a client
   that re-sends it) does nothing. Writing to one output cannot fail the
   others: an event that one client's encoding cannot carry is counted
   (`tx_errors`) and skipped for that client only.

## Clients that connect later

TAK Server shows a client that connects the recent picture at once. The
gateway does the same for its TCP and TLS endpoints: it keeps the newest
unexpired event per uid that it has passed to local clients (from the
mesh, the LAN, other clients or the TAK Server), and writes them to a
client as soon as it connects, before anything new. By default that is
positions, markers, routes, drawings, emergencies and CASEVAC
(`local.replay_types`), at most `local.replay_max_events` (1000) events,
oldest out first. GeoChat is left out by default, because a chat log is not
a picture; add `"b-t-f"` to `replay_types` to include it. Stale events are
never replayed. Multicast listeners get no replay: the next SA from each
device reaches them anyway.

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
  have to wait in store and forward). A hint gets hellos only, never
  events, until it answers and so proves it is a gateway. At most 16
  addresses are taken from one hello and at most 16 unanswered hints are
  kept; a hint that has not answered in 10 minutes (or `mesh.gateway_expiry`
  if shorter) is dropped, and a hint never pushes a gateway that answered
  out of the peer set. When a gateway
  proves itself, the others are told, so gateways that are never in range
  of each other learn of each other through a gateway in the middle.
- **Forgetting.** A learned gateway not heard from for
  `mesh.gateway_expiry` (30 minutes by default) is dropped and no longer
  gets events. To tell a quiet gateway from a gone one, the gateway greets
  each learned gateway it has not heard from in a quarter of that time
  (at least once a minute), and the answer keeps it. A dropped gateway is
  learned again from its own next hello; for `mesh.gateway_expiry` after it
  is dropped, another gateway naming it in a hello does not bring it back
  as a hint (without this, a dead gateway in the middle of a line was
  re-learned from its neighbour's hello the moment it expired). Events
  already queued for it stay in the SDK's queue until they expire.
- **Hello lifetime and clocks.** A hello stops being worth delivering 24
  hours after it was made, and only the newest hello to each gateway waits
  in the SDK's queue (sending one cancels the one before). The SDK drops a
  message whose expiry has passed by the receiver's clock, with no
  allowance for skew, so a short hello lifetime made gateways whose clocks
  differ by more than it hear each other one way only. Each hello also
  carries the sender's clock (`ts`); the receiver keeps the last five
  offsets per gateway and takes the largest (transit only makes an offset
  smaller), shows it as `clock_offset_s`, and warns past a minute.
- **Static.** `mesh.gateways` lists addresses to forward to regardless,
  for gateways that no other gateway will name. Listed gateways never
  expire, so for a site that may be dark for hours, list it here to keep
  queueing for it.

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
2. **Policy memory** (`(uid, time)`, one memory shared by both directions):
   the same event never crosses twice, even if a TAK Server replays its
   stored events on reconnect, and an event that came in from the mesh is
   not sent back out to it if a local client repeats it. Entries last at least `dedup_window`, and until the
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
| The link between gateways | The SDK holds reliable events (chat, markers, emergencies) and delivers them when a path returns, unless they have gone stale or passed `max_age`. If the SDK gives up on one anyway (`message_failed`, for example after its retries over a very lossy link), the gateway sends it again with store and forward after 10, 20, 30 and 40 s while it is still fresh and the peer still known (`resent_after_failure`); positions are not resent this way, the next one replaces them. Positions sent without store and forward over a link that then turns out to be dead are sent again, stored, when the SDK declares the link down (`resent_after_link_loss`). Positions in the queue are replaced by newer ones: the queued older one is withdrawn (`superseded_cancelled`), so after a gap the far side gets the current picture, not a replay. CI tests this: with the far gateway stopped, a chat and two positions are queued, and after it restarts it gets the chat and only the newer position |
| A gateway restarts | Its identity, the SDK's pending queue and the replay cache for late-joining clients survive in `state_dir`, sealed with the store key; CI tests that a chat queued before the sending gateway restarts is still delivered, and that a client connecting after a restart (SIGTERM or SIGKILL) is shown recent SA. A SIGKILL loses up to the last 5 seconds of the replay cache. The duplicate memory does not survive, so the first replay from a TAK Server after a restart may send events again; receivers drop them if they still remember them |
| A gateway stays silent past `mesh.gateway_expiry` | It is dropped from the peer set (unless listed in `mesh.gateways`) and new events stop being queued for it. It is learned again from its next hello |
| A TAK client disconnects | It is removed. Its events already admitted keep going |
| A TAK client stops reading but keeps the connection | Once its 1 MiB buffer is full and it has read nothing for `idle_timeout`, it is disconnected (`closed_not_reading`) and its slot is freed |
| A slow TAK client | Writes to it are buffered up to 1 MiB, then the gateway drops events for that client (`tx_dropped`) rather than block the others |
| The TAK Server goes away | The link reconnects with backoff (`reconnect_min` to `reconnect_max`). A connection that ends within 10 s counts as a failed attempt, so a server that refuses the client certificate or closes every connection is backed off from instead of being redialled every `reconnect_min`, and `server.last_error` says why it ended. Events for the server are not queued while it is down; the server's own clients catch up from the server |
| One mesh carrier does not start (no Bluetooth adapter, relay down) | Logged, shown in `/status` under `mesh.carriers`, and the others run. If none start, the gateway exits with an error |
| Malformed or hostile input | XML is parsed with `defusedxml` (no entity expansion, no external entities). Impossible coordinates, non-finite numbers, out-of-range times and nesting deeper than 32 levels are refused at parse time, for XML and protobuf alike. A stream message over 512 KiB closes that connection, and events over `max_event_bytes` are never forwarded. Compressed mesh payloads are refused if they inflate past 256 KiB. Unknown envelope versions are refused. An unexpected error while handling one event is logged and counted (`rx_errors`), and the connection stays open |
| Clock skew | Events are judged stale by the receiving gateway's clock. A gateway minutes ahead will drop fresh positions as stale; keep clocks on GPS or NTP. Each gateway reports the others' offsets (`clock_offset_s`) and warns past a minute. Gateways hours apart still connect and pass chat (CI: 10 minutes and 2 hours either way). Past the SDK's window for signed control frames (48 hours ahead, 30 days behind) the two do not connect at all, and the refusing side logs `STALE_CONTROL_FRAME` and counts it under `mesh.security_warnings` (CI: 3 days ahead). Gateway expiry and keepalives use the monotonic clock, so a wall-clock step (an NTP or GPS fix on a box with no clock battery) does not drop or keep gateways wrongly |

## The wire format between gateways

Content is UTF-8 text, as the SDK carries text:

- `OPTAK1 ` + base64( flags byte, payload )
  - flags `0`: payload is a `TakMessage` (TAK Protocol Version 1 protobuf)
  - flags `1`: zlib-compressed `TakMessage`
  - flags `2`: zlib-compressed with the preset dictionary `ZDICT_V1`
    (`src/op_tak/envelope.py`)
- `OPTAKC1 ` + JSON hello: `{"t": "hello", "gw": uid, "cs": callsign,
  "v": version, "known": [addresses], "reply": bool, "ts": ms}` (`ts`, the
  sender's clock, since 0.1.2; older gateways ignore it)

Any other flag value or prefix is refused. A future format will use a new
prefix or flag, so 0.1 gateways ignore what they do not understand rather
than misread it.
