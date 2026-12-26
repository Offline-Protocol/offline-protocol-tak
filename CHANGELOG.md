# Changelog

All notable changes to this project are listed here. The format follows
Keep a Changelog, and versions follow semantic versioning (within 0.x, a
minor version may change configuration options; the changelog says how).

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
  longer claims CI measures latency. "What is tested" and "Not yet tested"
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
