# Changelog

All notable changes to this project are listed here. The format follows
Keep a Changelog, and versions follow semantic versioning (within 0.x, a
minor version may change configuration options; the changelog says how).

## [Unreleased]

## [0.1.3] - 2026-12-31

Fixes for startup failures, shutdown and retry deadlines, and clearer
documentation. Nothing on the wire changed; 0.1.3 and 0.1.2 gateways work
together.

### Changed

- README and docs describe what the gateway does and how CI exercises it,
  without internal notes.
- Identify first-party source files with the AGPL-3.0-only SPDX header.
- Clarify the scope of support and trade restrictions in the README and issue templates.

### Fixed

- Release open listeners, background tasks and SDK stores on partial
  startup failure, including when the address command fails.
- Wait for any replay cache write to finish before saving the final snapshot
  on shutdown. A slow write could otherwise overwrite newer events.
- Keep the original `max_age` deadline when retrying a reliable event or
  resending a position after a link failure.
- Preserve the duplicate suppression deadline when a gateway hears an echo
  of a long-lived event.

## [0.1.2] - 2026-12-26

Fixes found by fuzzing, by trying odd configurations, and by running real
gateway processes over impaired links in network namespaces. Configuration
files written for 0.1.1 keep working, unless they hold one of the values
that were never usable (see Changed). One option is new,
`mesh.retry_max_delay`.

### Fixed

- Gateways whose clocks were more than about 2 minutes apart heard each
  other one way only, and said nothing about it. Hellos expired 2 minutes
  after they were made, and the SDK drops a message whose expiry has passed
  by the receiver's clock. A hello now lives 24 hours, and only the newest
  hello to each gateway waits in the SDK's queue.
- A gateway that died was never forgotten while another gateway still named
  it: the neighbour's hello brought it straight back as a hint, kept for 10
  minutes. A gateway forgotten for silence now comes back only from its own
  hello, and unanswered hints expire with `mesh.gateway_expiry` when that is
  shorter than 10 minutes.
- A chat, marker, route, drawing or emergency the SDK gave up on
  (`message_failed`, for example after its retries over a very lossy link)
  was lost. It is now sent again with store and forward after 10, 20, 30
  and 40 seconds while it has not gone stale.
- A TAK Server that rejects the gateway's client certificate (under TLS
  1.3 that happens just after the handshake) or closes every connection was
  reconnected to every `reconnect_min` seconds forever, with an empty
  `last_error`. A connection that ends within 10 seconds now counts as a
  failed attempt, so the backoff grows to `reconnect_max`, and `last_error`
  says how long it lasted and why it ended.
- A TAK client that stopped reading kept its slot forever while the
  gateway waited to write to it; it is now closed after `tcp.idle_timeout`
  (`closed_not_reading`).
- Positions sent without store and forward over a link that then turned out
  to be dead (a TCP link takes the SDK up to about 45 seconds to notice)
  are sent again, stored, when the link is declared down.
- The replay of recent SA to clients that connect later now survives a
  restart (sealed in `state_dir`).
- Gateway expiry and keepalives use the monotonic clock, so a wall-clock
  step no longer drops every gateway at once or keeps dead ones.
- SDK security warnings (for example `STALE_CONTROL_FRAME` when clocks are
  days apart) are logged once per peer and reason an hour and counted on
  `/status`; before, they were dropped.
- Detail text made only of Unicode spaces (such as a no-break space) was
  dropped, and an element holding one could lose it when moved to a typed
  protobuf field.
- From the fuzz run: text directly inside `<detail>` was written back
  unescaped; protobuf strings with characters XML cannot carry were
  accepted and written out as malformed XML; a stale time of 0 was accepted
  in XML but not protobuf; very long uids grew the duplicate caches without
  limit (uids are now capped at 1024 characters and the caches keep a
  16-byte digest); events over `forward.max_event_bytes` were kept for the
  replay; the stream splitter rescanned its whole buffer on every read
  (quadratic on a client trickling a large event).

### Changed

- `check-config` and `run` refuse configurations that cannot work as
  written: `nan`, `inf`, zero or negative durations and counts
  (`tcp.idle_timeout`, `tcp.max_clients`, a rule's `max_age`), duplicate
  rule names, a multicast group that is not a multicast address, an
  interface given by name instead of address, and two listeners on one
  port.

### Added

- `mesh.retry_max_delay` (default 30 s): the longest pause between the
  SDK's retries of a message that was sent but not acknowledged. The SDK's
  own ceiling is 5 minutes; over a link losing half its packets, chat sat
  that long between attempts. Unreachable peers are not affected: their
  queue waits and is flushed when they come back.
- Each gateway estimates every other gateway's clock offset from its hellos
  (`clock_offset_s` per gateway on `/status`) and logs once an hour when it
  is more than a minute off. Hellos carry the sender's time (`ts`); older
  gateways ignore it.
- `/status` shows cache sizes (`caches`) and queue sizes (`mesh.queues`:
  the SDK's retry queue, pending acknowledgements, custody and relay
  queues, and the gateway's own `superseding_index`, `hellos_queued`,
  `reliable_unsettled`, `forgotten_gateways`), and `mesh.stats` gains
  `resent_after_link_loss`, `resent_after_failure` and `last_failure`.

### Tests

- `netsim` workflow: real gateway processes in Linux network namespaces
  joined by links impaired with tc netem (5, 20 and 50 % loss, 300 ms delay
  with jitter, reordering, duplication, outages of 30 and 90 seconds), killed
  and restarted mid-traffic, on skewed and stepping clocks (libfaketime),
  three and four gateways, 50 clients on one gateway including slow and
  deaf ones, floods, connection storms and a short soak.
- `soak` workflow: the soak for 25 minutes, on demand and weekly.
- `fuzz-long` workflow: the fuzz tests at 20 times the case count on fresh
  seeds, on demand and weekly.
- `interop` now also runs with 20 % loss and 200 ms delay on the mesh link,
  and restarts taky to check the uplink comes back.
- Unit tests for the uplink against servers with an untrusted certificate,
  no TLS, a rejected client certificate, closing or silent servers, and
  restarts.
- `release` downloads each published release and follows the README
  quickstart from it on x86_64 and arm64 Linux
  (`packaging/release-quickstart.sh`, which also runs on macOS).

## [0.1.1] - 2026-12-26

Fixes from a review of 0.1.0. Configuration files written for 0.1.0 keep
working; three options are new.

### Fixed

- Events with impossible numbers are refused where they enter, in XML and
  protobuf alike: latitude outside -90 to 90, longitude outside -180 to
  180, NaN or infinite values in the point or in typed detail fields,
  heights and errors beyond 100,000 km, and times outside 1970 to 9999.
  Before, such an event could cross the mesh and then fail on the far
  gateway while being written, so the far side's clients lost it.
- Events nested more than 32 levels deep are refused as bad input instead
  of raising a recursion error that dropped the client's connection.
- An unexpected error while handling or writing one event is now logged
  and counted (`rx_errors`, `tx_errors`) and no longer closes the
  connection or stops the event reaching other outputs.
- The documented systemd install left `/etc/op-tak` unreadable for the
  `op-tak` service user. The steps now make the directory and
  `gateway.toml` group-readable by `op-tak`, and CI runs them on x86_64
  and arm64 (`packaging/systemd-check.sh`). A config file the gateway
  cannot read is now reported as a configuration error.
- The multicast echo filter dropped every datagram from a LAN host that
  happened to use the same source port as the gateway; it now also matches
  the bytes the gateway sent.
- A gateway receiving from the mesh now applies its own
  `forward.addressed_events`; a sender set to `"broadcast"` no longer
  overrides a receiver set to `"drop"`.
- Gateways named in another gateway's hello get hellos but no events until
  they answer. At most 16 addresses are taken from one hello and 16
  unanswered ones kept, they expire after 10 minutes, and they can no
  longer push gateways that answered out of the peer set.
- Hello bookkeeping for addresses no longer tracked is pruned.

### Added

- `mesh.gateway_expiry` (default 30 minutes): learned gateways that stay
  silent are forgotten; quiet ones are greeted so they stay.
- Replay of recent SA to TAK clients that connect to the TCP or TLS
  endpoint (`local.replay_to_new_clients`, `local.replay_types`,
  `local.replay_max_events`): the newest position, marker, route, drawing
  and emergency per uid. GeoChat is not replayed unless added.
- `run` and `check-config` warn when `mesh.allowed_gateways` is empty.
- `op-tak-gateway example [NAME]` prints the bundled example configs, so a
  wheel-only install can follow the quickstart. The sdist now carries the
  examples and docs.
- Tests: store and forward with the far gateway stopped, withdrawal of a
  superseded queued position, a queued chat surviving a restart of the
  sending gateway, replay to a late client (unit, e2e and against PyTAK in
  interop), and unit tests for every fix above.

### Documentation

- README: how to download from the private release with `gh`, store and
  forward, replay and addressing limits, idle TCP connections, input
  checks and the peer set in the security model; the latency bullet no
  longer claims CI measures latency. "What is tested"
  updated.
- ARCHITECTURE: the stream message limit is 512 KiB (not 1 MiB), and the
  policy's duplicate memory is shared by both directions.

## [0.1.0] - 2026-12-26

First release.

### Added

- Gateway that carries TAK Cursor-on-Target between sites over the Offline
  Protocol mesh (SDK 0.36.0), end-to-end encrypted with MLS, with
  encryption required.
- TAK inputs and outputs: SA multicast (239.2.3.1:6969) and GeoChat
  multicast (224.10.10.1:17012), a TCP streaming endpoint (8087), an
  optional TLS endpoint with client certificates (8089), and an optional
  uplink to a TAK Server over TLS with a PEM or PKCS#12 client certificate.
- CoT XML and TAK Protocol Version 1 (protobuf) in mesh and stream framing,
  detected per message, with TakControl negotiation on streams as both
  server and client.
- Forwarding rules by CoT type: priority, reliable or latest-value mode,
  per-uid interval, per-rule rate limits, maximum age. Defaults for
  positions, GeoChat, emergencies, CASEVAC, markers, routes and drawings.
- Duplicate suppression by uid and time, stale handling, size limits,
  loop prevention with `_flow-tags_`, coalescing of waiting positions,
  a global rate limit and a bounded queue.
- Addressed events (direct and team chat, `<marti><dest>`) are kept off
  the mesh by default (`forward.addressed_events`).
- Gateway discovery: DNS-SD on the LAN, static peers (optionally pinned to
  an address), greetings that share known gateways, and static gateway
  addresses. `mesh.allowed_gateways` restricts which gateways are
  accepted.
- Local hub between the gateway's own multicast, TCP, TLS and server
  connections.
- Status endpoint (`/health`, `/status`) on loopback.
- Command line: `run`, `check-config`, `address`, `keygen`, `selftest`,
  `send`, `watch`.
- Compact mesh envelope: compressed TAK protobuf with a preset dictionary.
- Release artifacts: Python wheel and sdist, standalone binaries for Linux
  x86_64 and arm64, a Dockerfile and a systemd unit.
- Tests: unit tests, end-to-end tests with the real SDK, and an interop
  test in Docker with PyTAK, takproto and the taky TAK server, all in CI.
