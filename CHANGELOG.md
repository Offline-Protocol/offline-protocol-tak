# Changelog

All notable changes to this project are listed here. The format follows
Keep a Changelog, and versions follow semantic versioning (within 0.x, a
minor version may change configuration options; the changelog says how).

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
