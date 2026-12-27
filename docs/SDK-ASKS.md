# Requests for the Offline Protocol SDK

What this gateway needed from the SDK (Python binding
`offline-protocol-sdk` 0.36.0) and did not find, how it works around each
gap today, and what would let us remove the workaround. Ordered by how
much they matter for TAK deployments.

## 1. One-to-many delivery without per-recipient copies

**Need.** TAK is a broadcast world: a position goes to everyone on the
team. The gateway has to deliver each event to every other gateway.

**Today.** The SDK delivers to one `off1...` address at a time. MLS groups
exist but need invitations and group management that a set of gateways
that come and go does not have. So the gateway sends one message per
gateway pair (`SdkMesh.send_event`). With N gateways each event costs
N - 1 messages on the sending link, and over a shared radio hop the same
bytes go out N - 1 times.

**Ask.** A topic or broadcast send that is encrypted to a set of
recipients and travels each link once (for example, a group whose
membership the application sets directly from a list of addresses, with
no invitation round trip), or a multicast primitive at the transport level
for ephemeral traffic.

## 2. A latest-value send mode

**Need.** For positions, only the newest message per sender and uid
matters. Older ones still waiting in a queue waste the link.

**Today.** The gateway remembers the id of each outstanding position send
and calls `cancel_outgoing_message` before sending the next, and uses
`ephemeral=True` when the peer is directly connected. Cancelling cannot
withdraw copies that already left this device, and the bookkeeping lives in
the application.

**Ask.** A send option such as `replace_key="pos/<uid>"`: a new message with
the same key replaces any queued one with that key, on this device and on
every device that stores it on the way.

## 3. Calling the engine from its own event callback deadlocks

**Need.** Answer a greeting as soon as it arrives.

**Today.** Calling `protocol.send_message_rich` from inside the
`ProtocolManager` event handler blocks forever: the engine holds its lock
while it calls out. It does not raise, and it is not documented. The
gateway hands every event to its asyncio loop with `call_soon` or
`call_soon_threadsafe` and handles it there (`SdkMesh._on_sdk_event`).

**Ask.** Either make the handler re-entrant, or raise a clear error, and
document which thread calls the handler.

## 4. Ephemeral sends need a session that may not exist yet

**Today.** `ephemeral=True` raises (session not ready, or send failed)
until MLS key exchange with that peer has finished, which can take a few
seconds after the link appears. The gateway falls back to a normal stored
send.

**Ask.** Either an ephemeral send that waits a bounded time for the
session, or an event when a session with a peer becomes ready, so the
application knows when ephemeral sends will work.

## 5. Discovering application peers that are not neighbours

**Today.** `neighbor_discovered` reports devices directly linked. To find
gateways further away, gateways greet their neighbours and pass on lists
of known gateway addresses in the greeting. Gateways two hops apart with
no gateway in between must be configured by address.

**Ask.** A way to advertise a small, signed service record ("this address
runs offline-protocol-tak") that the mesh carries further than one hop,
or an address book that applications can query by service.

## 6. Expiry is not authenticated

**Today.** `expires_at_ms` travels in the clear and is not signed, so a
device in the path can change when an event expires (it cannot read or
change the event). The gateway also checks the CoT stale time inside the
encrypted payload on receipt, so a stale event is never shown, but the
link can still be made to carry it longer than intended.

**Ask.** Cover the expiry with the message signature.

## 7. Link quality and capacity

**Today.** The SDK does not report a link's throughput or queue depth, so
rate limits are static configuration that the operator must size for the
slowest link.

**Ask.** Per-peer queue depth and an estimate of link capacity (or at least
the transport in use: peer stream, BLE, relay), so the gateway can adapt
its position interval.

## 8. Smaller items

- `neighbor_discovered` fires repeatedly for the same peer; a
  `neighbor_changed` with the transport would be easier to use.
- A musl (Alpine) wheel would allow smaller container images.
- A way to list or cancel the queued messages for one recipient. When the
  gateway forgets a gateway that has been silent past
  `mesh.gateway_expiry`, the messages already queued for it stay in the
  SDK's queue (and count against `max_pending_global`) until they expire.
  Today the gateway can cancel only the message ids it kept, which it does
  for superseded positions.

## 9. Expiry that allows for clock skew

`SendMessageOptions.expires_at_ms` is judged by the receiver's clock with
no allowance for skew. A short-lived control message from this gateway
(its hello lived 2 minutes in 0.1.1) was dropped on arrival by every
gateway whose clock was more than 2 minutes ahead, without an
acknowledgement, so the sender kept retrying and the receiver never knew.
The gateway now gives hellos 24 hours and estimates skew itself from a
timestamp in the hello. A relative lifetime (`time_to_live_ms`, anchored
to the receiver's clock on arrival, as the SDK already does for key
packages with `remaining_lifetime_ms`) would make short-lived messages safe
across skewed clocks, and a `clock_offset_ms` per peer from the SDK's own
signed timestamps would save every application from measuring it.

## 10. Retry schedule per message, and why a message failed

The retry schedule (10 s acknowledgement timeout, backoff from 1 s to 300
s, 10 retries) is global (`update_retry_config`). For a gateway, chat
should be retried briskly and a position not at all once a newer one
exists. At 50 % packet loss each way with the default ceiling, two chats
were still waiting after 15 minutes in one CI run, and in another the SDK
gave up on 16 of 76 messages (`Max retries exceeded`) although each had
24 hours to live. The gateway now lowers the ceiling to 30 s for
everything (`mesh.retry_max_delay`) and sends failed messages again
itself. A per-message retry policy (or "retry until
`expires_at_ms`") would remove that layer. `message_failed.reason` is free
text; a reason code (expired, retries exhausted, peer unknown, queue
full) would let applications tell them apart without matching strings.

## 11. Recovery after a peer-stream outage

When the TCP link between two gateways went dark (100 % loss) and came
back, everything queued arrived 13 to 18 s after a 30 s outage ended, and
62 to 89 s after a 90 s outage ended (netsim, three runs, SDK default retry
ceiling). TCP's own retransmission backoff and the SDK's reconnect ladder
(up to 30 s) and retry backoff all grow during the outage, so recovery
waits for whichever fires next. With the retry ceiling lowered to 30 s
(0.1.2) it is 14 to 17 s and 23 to 39 s (four runs). A way for the application to say "probe this peer now" (or a
reconnect that fires as soon as any packet from the peer is seen) would
bound this.

## Transport findings (0.36.0, Python, Linux and macOS)

- Peer streams over TCP (static `host:port`, optionally pinned to an
  address, or DNS-SD `_offlineprotocol._tcp`) work well. On loopback and
  Docker bridge networks, a session forms and the first event crosses in
  about one second.
- Multi-hop through a bare SDK node works: two gateways that only reach a
  third engine exchange events in both directions.
- Bluetooth LE (bleak and bless over BlueZ) and the internet relay are
  wired in the gateway but not exercised by this project's tests.
- With `require_encryption=True`, every message the gateways exchanged in
  CI was reported as encrypted.
- Store and forward works for direct addressing: with the recipient's
  engine stopped, reliable sends are queued, a queued message can be
  withdrawn with `cancel_outgoing_message`, the queue survives a restart of
  the sending engine (sealed in its state directory), and queued messages
  are delivered within about 0.1 s of the recipient's peer stream coming
  back on loopback (e2e test
  `test_store_and_forward_while_the_far_gateway_is_down_and_superseded_positions`).
