# Troubleshooting

Start with three commands on each gateway:

```bash
op-tak-gateway check-config -c /etc/op-tak/gateway.toml > /dev/null
curl -s http://127.0.0.1:8088/status | python3 -m json.tool
journalctl -u op-tak-gateway -n 100      # or the terminal it runs in
```

Then `op-tak-gateway watch --to 127.0.0.1:8087` shows exactly what the
gateway gives its TAK clients, and `op-tak-gateway send --to
127.0.0.1:8087` puts a test position in.

## The gateways do not see each other

`/status` shows nothing under `mesh.gateways`, or `"proved": false`.

- **Is the link up?** `mesh.peer_stream_connected` lists hosts the SDK has
  a stream to. If it is empty:
  - with `mesh.peers`, check you can reach the port
    (`nc -vz 10.20.0.2 7878`) and that a firewall allows 7878/tcp;
  - with DNS-SD, both hosts must be on the same subnet with mDNS
    (5353/udp) allowed. Many managed switches and access points block it;
    list the peer explicitly instead;
  - `mesh.listen = "127.0.0.1:7878"` only accepts local connections.
- **Is the other side a gateway?** `mesh.neighbors` lists linked devices.
  A neighbour that never becomes a gateway is either not running this
  gateway, is blocked by your `mesh.allowed_gateways`, or is blocking you
  with its own (`mesh.stats.rejected_sender` counts this on the side that
  blocks).
- **Pinned address mismatch.** A peer written as `off1...@host:port`
  whose host proves a different address is disconnected by the SDK. This
  happens when the other gateway lost its `state_dir` or store key and got
  a new identity. Update the entry with its new address
  (`op-tak-gateway address`).
- **Different `app_label`.** All gateways need the same `mesh.app_label`.
- **Named but never answering.** A gateway that another gateway's hello
  names shows in `mesh.gateways` with `"proved": false`. It gets hellos
  but no events until it answers one. If it stays unproved, it cannot
  reach you back (check its `mesh.peers` and firewall), or your address is
  not in its `mesh.allowed_gateways`.
- **It was there and is gone.** A learned gateway silent for
  `mesh.gateway_expiry` (30 minutes) is dropped, with the log line
  `forgot gateway off1...: not heard from for ... s`. It comes back with
  its own next hello once a link exists; another gateway naming it does
  not bring it back (`mesh.queues.forgotten_gateways` counts these). For a
  site that should keep getting queued traffic while it is dark, list it
  in `mesh.gateways`.
- **Clock.** Each gateway estimates the others' clocks from their hellos
  and shows it as `clock_offset_s` under `mesh.gateways` (positive: the
  other gateway is ahead). More than a minute off, it logs
  `gateway off1... has a clock about N s ahead of this one` once an hour.
  Gateways hours apart still connect and pass chat, but a position whose
  stale time has passed by the receiving gateway's clock is dropped there.
  The SDK refuses signed control messages stamped more than 48 hours in
  its future or 30 days in its past, so two gateways that far apart never
  form a session; the side that refuses logs
  `the SDK refused traffic from off1...: STALE_CONTROL_FRAME` and counts
  it under `mesh.security_warnings`. Set both clocks (NTP, or GPS time on
  a box with no network time); nothing needs a restart. See the README for
  the skew that was measured to work.

## Phones on the same Wi-Fi see nothing

The gateways see each other, but phones do not show the other side.

- `curl -s localhost:8088/status` on the receiving gateway: does
  `gateway.mesh.events_emitted` go up? If yes, the gateway is writing; the
  problem is between it and the phones.
- `multicast.interface` must be the gateway's address on the phones'
  network. On a host with several interfaces, without it the system picks
  one, often the wrong one.
- Many access points block or throttle multicast, or convert it to
  unicast badly. Look for "multicast enhancement", "IGMP snooping",
  "client isolation" or "AP isolation", and allow multicast to
  239.2.3.1 and 224.10.10.1. Client isolation blocks everything between
  devices and has to be off.
- Check the phones: ATAK, Settings, Network Preferences, the default SA
  multicast input and output must be enabled.
- As a check that avoids multicast entirely, add the gateway as a TCP
  server on one phone (port 8087). If that phone sees the far side, the
  gateway and mesh work and the Wi-Fi is dropping multicast.
- Docker: run with `--network host`.

## Some events cross, others do not

`/status` under `policy` counts every refusal by reason:

| Counter | Cause | What to do |
|---------|-------|------------|
| `to_mesh.type_not_allowed` | No rule matches the CoT type | Add the type to a rule (rules replace the defaults entirely: keep the ones you need) |
| `to_mesh.stale` | Already stale, or less than `min_stale_remaining` left | Check the sending device's clock; check the event's stale time |
| `to_mesh.duplicate` | The same uid and time was already sent | Normal for re-sent markers. A client must change `time` for an update to cross |
| `to_mesh.out_of_order` | An older position than the newest one seen for that uid | Normal when the same position arrives late on a second path |
| `to_mesh.too_large` | Larger than `max_event_bytes` | Raise it only if the link can carry it |
| `to_mesh.addressed` | A direct or team chat, or a `<marti><dest>` list | See `forward.addressed_events` |
| `from_mesh.addressed` | The same, arriving from a gateway set to `"broadcast"` while this one is set to `"drop"` | Set `addressed_events` the same on both |
| `to_mesh.already_bridged` | It came from another gateway | Expected; see loop prevention in ARCHITECTURE.md |
| `to_mesh.control` | A ping or protocol message | Expected |
| `from_mesh.*` | The same checks on the receiving side, with the receiving gateway's rules | Make the rules match on both sides |

Also look at `scheduler.stale_in_queue` (events waited too long for the
link) and `scheduler.queue_overflow` (the queue was full).

Events that never reach the policy at all were refused when parsed: look
at `rx_bad` for the client under `tcp.clients[]`, or under `multicast`, and
run with `gateway.log_level = "debug"` to see the reason (for example
`point lat=999.0 is outside -90..90`, `point hae=nan is not a finite
number`, or `nested deeper than 32 levels`). Fix the sending software;
the gateway will not pass such events on. `rx_errors` or `tx_errors` above
zero point to a gateway bug: please report it with the log.

## A client that connects later sees positions but not earlier chat

That is the default. A client that connects to the TCP or TLS endpoint is
shown the newest position, marker, route, drawing and emergency per uid
(`local.replay_types`), and `gateway.local.replayed` in `/status` counts
them. GeoChat that arrived before it connected is not replayed; add
`"b-t-f"` to `local.replay_types` if your users expect it. A phone on
multicast gets no replay; it sees each device's next SA.

## Direct messages between two phones on one gateway do not arrive

With `forward.addressed_events = "drop"` (the default), direct and team
chat goes only to the TAK Server uplink, which knows who is who. With no
uplink it is dropped (`gateway.local.addressed_not_bridged` counts it).
Use All Chat Rooms, connect the gateway to a TAK Server, or set
`addressed_events = "broadcast"` if every user may read every message.

## Positions lag, or update slowly on the far side

- Positions cross at most every `min_interval` per user (5 seconds by
  default), by design.
- `scheduler.queued` growing and `scheduler.rate_waits` going up: the
  limits are holding events back. On a fast link raise
  `mesh.max_events_per_second` and the rules' `rate`; on a slow link that
  is the right behaviour, and you should lower the load instead (see
  [INTEGRATION.md](INTEGRATION.md#size-it-for-the-link)).
- `mesh.gateways[].direct` false: events go store-and-forward through
  other devices, which is slower.
- A very lossy link: `mesh.queues.sdk_retry_queue` and
  `sdk_pending_acks` stay above zero, and `mesh.stats.resent_after_failure`
  goes up when the SDK gives up on a chat or marker and the gateway sends
  it again. In CI at 50 % packet loss each way, chat took up to about 8
  minutes to cross, and a position with 2 minutes to live sometimes
  expired on the way.

## Chat arrives twice, or loops

- Two gateways on the same LAN both forward the LAN's traffic. That is
  fine: each receiving gateway drops the second copy (`from_mesh.duplicate`).
  The phones should see one copy. If they see two, check that both
  gateways run 0.1.0 or later and that `forward_foreign_gateway_traffic`
  is `false`.
- A TAK Server that is also connected directly to the phones will echo
  their traffic back. Set `local.local_to_server = false` or
  `local.server_to_local = false` as fits.

## The TAK Server link does not connect

`/status` under `server` shows the state and the last error.

- `CERTIFICATE_VERIFY_FAILED`: `server.ca` must be the CA that signed the
  server's certificate, as PEM. Export it from the truststore with
  `openssl pkcs12 -in truststore-root.p12 -nokeys -out tak-ca.pem`.
- `hostname mismatch`: connect by the name in the server certificate, or
  for a lab set `verify_hostname = false`.
- `bad decrypt` or `mac verify failure` on the `.p12`: wrong password in
  `OP_TAK_P12_PASSWORD`, or a bundle using an old cipher. Re-export it:
  `openssl pkcs12 -in old.p12 -out new.p12 -export -legacy` then without
  `-legacy`.
- `connection ended after 0.1 s: ... If this repeats, the server may be
  refusing this gateway's client certificate`: the server accepts the TLS
  connection and closes it at once. Under TLS 1.3 a server checks the
  client certificate just after the handshake, so a refused certificate
  looks like this. The certificate is not trusted by the server, or the
  user is not in a group; check the server's logs. The gateway backs off
  to `reconnect_max` between attempts while this goes on.
- `Missing Authority Key Identifier` (or another `CERTIFICATE_VERIFY_FAILED`
  that names an X.509 extension) on Python 3.13 or later: Python 3.13
  checks certificates strictly by default, and certificates made by some
  older TAK scripts lack that extension. The prebuilt binaries use Python
  3.12 and are not affected. With the wheel, run it on Python 3.11 or 3.12,
  or reissue the certificates with a current `makeCert.sh` or openssl.

## A client is disconnected with "has not read"

The gateway logs `tcp client ... has not read for 300 s, closing` when a
client keeps its connection open but stops reading what the gateway sends
(a frozen app, or a phone that lost its radio without closing the
socket). Without this, that client would hold a slot and up to 1 MB of
buffered events for good. The limit is the endpoint's `idle_timeout`.
`/status` counts these under `closed_not_reading`.

## The gateway does not start

| Message | Fix |
|---------|-----|
| `configuration error: ...` | The message names the option. `check-config` shows the values in use |
| `store key must be 32 bytes` | `OP_TAK_STORE_KEY` must be 64 hex digits or base64 of 32 bytes; generate with `keygen` |
| The SDK reports it cannot open or decrypt its state | The store key is not the one this `state_dir` was sealed with. Restore the right key; there is no recovery without it |
| `no mesh carrier started` | Every transport failed. Usually `mesh.listen` port in use (another gateway, or two on one host): pick another port |
| `Address already in use` | Another process has 8087, 8088 or 7878. Change `tcp.listen`, `gateway.status_listen` or `mesh.listen` |
| `GLIBC_2.34 not found` | The SDK needs a newer Linux (Debian 12, Ubuntu 22.04, Raspberry Pi OS bookworm or later) |
| `configuration error: /etc/op-tak/gateway.toml: cannot read it (Permission denied)` under systemd | The service runs as `op-tak` and must be able to enter `/etc/op-tak` and read the file: `sudo chgrp op-tak /etc/op-tak /etc/op-tak/gateway.toml && sudo chmod 0750 /etc/op-tak && sudo chmod 0640 /etc/op-tak/gateway.toml`. Do the same for `/etc/op-tak/certs` and the files in it |

## Collect a report

When asking for help, include: `op-tak-gateway --version`, the output of
`check-config` with addresses and paths you consider sensitive removed,
`/status` from both gateways, and the log with `gateway.log_level =
"debug"`. Logs and status never contain store keys, passwords or message
content.
