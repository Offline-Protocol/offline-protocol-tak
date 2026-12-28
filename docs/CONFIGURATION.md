# Configuration

The gateway reads one TOML file:

```bash
op-tak-gateway run -c /etc/op-tak/gateway.toml
op-tak-gateway check-config -c /etc/op-tak/gateway.toml   # validate and print every value
```

Every option is optional. An unknown section or option is an error, so a
typo cannot silently fall back to a default. Durations are written as
`"250ms"`, `"5s"`, `"10m"`, `"24h"`, `"7d"` or a plain number of seconds.
Relative file paths (`state_dir`, certificates, keys) are relative to the
directory of the configuration file, not the working directory.

Working examples are in [examples/configs](../examples/configs). CI loads
every one of them. The same files ship inside the wheel and the binary:
`op-tak-gateway example` lists them and `op-tak-gateway example minimal >
gateway.toml` writes one out.

Numbers must be finite (TOML's `nan` and `inf` are refused), and two
listeners (`mesh.listen`, `tcp.listen`, `tls_listen.listen`,
`gateway.status_listen`) cannot share a port on the same or a wildcard
address. Port `0` means "any free port".

`check-config` and `run` also print warnings for settings that work but
that you should know about: when `mesh.allowed_gateways` is empty, any
gateway that reaches this one can receive its forwarded traffic (see
`allowed_gateways` below), and when `forward.rules` is an empty list,
nothing crosses the mesh.

## [gateway]

| Option | Default | Meaning |
|--------|---------|---------|
| `name` | `"op-tak-gateway"` | A name for logs and for other gateways' status pages |
| `uid` | derived | This gateway's own CoT uid, used in the `_flow-tags_` stamp. Empty means `op-tak-` plus the first 12 characters of the mesh address after `off1` |
| `callsign` | `name` | Shown to other gateways in their status |
| `state_dir` | `"./op-tak-state"` | The SDK's sealed identity, key material and pending queues. Keep it across upgrades and restarts. Losing it gives the gateway a new `off1...` address |
| `store_key_env` | `"OP_TAK_STORE_KEY"` | Environment variable holding the 32-byte key that seals `state_dir`, as 64 hex digits or base64. Make one with `op-tak-gateway keygen`. Set to `""` to never read the environment |
| `store_key_file` | `""` | Used when the environment variable is not set: a file holding the key. Empty means `state_dir/store.key`. If the file does not exist, the gateway creates it (mode 0600) with a new random key and logs a warning |
| `status_listen` | `"127.0.0.1:8088"` | HTTP status endpoint (`/health`, `/status`). `""` turns it off. It has no authentication: keep it on loopback |
| `log_level` | `"info"` | `debug`, `info`, `warning` or `error` |

A key file next to the state it seals protects nothing if the disk is
stolen. On a real deployment put the key in the environment from a file
only root can read (the systemd unit does this), or from your secrets
manager.

## [mesh]

How this gateway joins the Offline Protocol mesh and finds other gateways.

| Option | Default | Meaning |
|--------|---------|---------|
| `listen` | `"0.0.0.0:7878"` | TCP listener for the SDK's peer streams. Other gateways (and other Offline Protocol devices) dial it. `""` means dial out only |
| `peers` | `[]` | Peer-stream endpoints to dial and keep dialling: `"host:port"`, `"[ipv6]:port"`, or `"off1...@host:port"`. The last form pins the address: the SDK closes the stream if the host there proves a different identity |
| `lan_discovery` | `true` | Advertise and browse `_offlineprotocol._tcp` over DNS-SD (mDNS) on the LAN and dial what is found |
| `ble` | `false` | Bluetooth LE, as central and peripheral, through BlueZ. Needs a Bluetooth adapter and D-Bus access. Not tested in CI |
| `relay_url` | `""` | An Offline Protocol internet relay, `ws://` or `wss://`, used when an internet link exists. Not tested in CI |
| `relay_token_env` | `"OP_TAK_RELAY_TOKEN"` | Environment variable holding the relay's auth token, if it needs one |
| `gateways` | `[]` | `off1...` addresses of other gateways to forward to, for gateways that are not directly reachable and that no gateway in between will name |
| `learn_gateways` | `true` | Add gateways that greet this one to the forwarding set. Gateways that another gateway's hello names are greeted, and join the set once they answer |
| `allowed_gateways` | `[]` | When not empty, the only `off1...` addresses accepted as gateways. Gateway traffic from any other address is ignored and counted as `rejected_sender`, and nothing is sent to it. Everything in `gateways` must also be listed here. When empty, `run` and `check-config` print a warning, because any gateway that reaches this one and says hello receives what it forwards |
| `max_gateways` | `64` | Upper bound on the peer set. When it is full, an unanswered hint goes first, then the least recently heard learned gateway; a hint never pushes out a gateway that answered, and listed ones are never evicted |
| `retry_max_delay` | `"30s"` | Longest pause between the SDK's retries of a message that was sent but not acknowledged. The SDK's own default is 5 minutes, which over a lossy link left chat waiting that long between attempts. Only unacknowledged sends count against the SDK's 10 retries; a gateway that cannot be reached at all keeps its queue and gets it when it comes back. Raise it on slow multi-hop radio paths where an acknowledgement can take longer than a few seconds. Between `"1s"` and `"1h"` |
| `gateway_expiry` | `"30m"` | A learned gateway not heard from for this long is dropped from the forwarding set (it is learned again from its next hello). Each learned gateway that has been quiet for a quarter of this time is greeted, so a gateway that is present but has nothing to send stays. `0` keeps learned gateways forever. Minimum `"2m"`. Gateways in `gateways` never expire, so list a site there if events should keep queueing for it through a long outage |
| `prefer_ephemeral` | `true` | For `latest`-mode rules (positions), send without store-and-forward when the peer is directly connected. A missed position is replaced by the next one anyway |
| `initial_ttl` | `5` | How many mesh hops a message may travel (1 to 16) |
| `app_label` | `"offline-protocol-tak"` | The SDK application label. All gateways that should talk need the same label |
| `max_events_per_second` | `20` | Global limit on events sent to the mesh, across all rules (`0` = no limit, negative is refused). Each event counts once, however many gateways it goes to |
| `burst` | `40` | Events that may go at once before the global limit applies (at least 1) |
| `queue_limit` | `500` | Events waiting for a send slot. When full, the least important waiting event is dropped (lowest priority first, then the oldest position) |

## [multicast]

The SA and chat multicast groups ATAK and iTAK use on a LAN.

| Option | Default | Meaning |
|--------|---------|---------|
| `enabled` | `true` | Listen to and write to multicast |
| `group` | `"239.2.3.1:6969"` | SA traffic: positions, markers, shapes, emergencies, everything except chat. Must be an IPv4 multicast address (224.0.0.0 to 239.255.255.255), as must `chat_group` and `extra_inputs` |
| `chat_group` | `"224.10.10.1:17012"` | GeoChat All Chat Rooms. Chat from the mesh is written here; `""` writes chat to `group` instead |
| `extra_inputs` | `[]` | More `group:port` pairs to listen to (never written to), for example a sensor feed |
| `interface` | system default | IPv4 address (not the name) of the interface the TAK devices are on. Set this on any host with more than one interface, or multicast may go out of the wrong one |
| `ttl` | `1` | Multicast TTL for what the gateway writes (0 to 255). 1 keeps it on the local subnet |
| `output_format` | `"xml"` | `"xml"` works with every TAK client. `"protobuf"` writes TAK Protocol Version 1 mesh framing, which current ATAK and WinTAK read; not tested against real clients |
| `send` | `true` | Write events to the groups |
| `receive` | `true` | Read events from the groups |

Input is detected per datagram: XML or TAK protobuf mesh framing are both
accepted whatever `output_format` says.

## [tcp]

A plain TCP streaming endpoint, like TAK Server's 8087 input. Clients add
the gateway as a server with protocol TCP.

| Option | Default | Meaning |
|--------|---------|---------|
| `enabled` | `true` | Serve the endpoint |
| `listen` | `"0.0.0.0:8087"` | Address and port. Use a specific interface address to keep it off other networks |
| `offer_protobuf` | `true` | Offer TAK Protocol Version 1 with a TakControl message on connect. Clients that ask switch to protobuf; others stay on XML |
| `max_clients` | `64` | Further connections are refused (at least 1) |
| `idle_timeout` | `"300s"` | A client that sends nothing for this long is disconnected, and so is a client that has not read what the gateway sent it for this long. ATAK sends a ping about every 15 seconds. Must be more than 0 |

## [tls_listen]

The same endpoint over TLS (ATAK's "SSL" server connection).

| Option | Default | Meaning |
|--------|---------|---------|
| `enabled` | `false` | Serve it |
| `listen` | `"0.0.0.0:8089"` | Address and port |
| `cert` | required | Server certificate chain, PEM |
| `key` | required | Server private key, PEM, unencrypted |
| `client_ca` | `""` | When set, clients must present a certificate signed by this CA (PEM). Strongly recommended |
| `offer_protobuf`, `max_clients`, `idle_timeout` | as `[tcp]` | |

TLS 1.2 is the minimum.

## [server]

An outbound link to a TAK Server (or any streaming CoT server). The
gateway connects as a client, like ATAK does, and reconnects with backoff
when the link drops.

| Option | Default | Meaning |
|--------|---------|---------|
| `enabled` | `false` | Keep the link up |
| `host` | required | Server name or address |
| `port` | `8089` | Server streaming port (8089 for TLS, 8087 for plain TCP on a default TAK Server) |
| `tls` | `true` | Use TLS. `false` is for lab servers only |
| `ca` | `""` | The CA that signed the server's certificate, PEM. Empty means the system trust store |
| `cert`, `key` | `""` | Client certificate and key, PEM |
| `key_password_env` | `""` | Environment variable holding the key's password, if it is encrypted |
| `p12` | `""` | A PKCS#12 client bundle, as TAK Server issues them, instead of `cert` and `key` |
| `p12_password_env` | `"OP_TAK_P12_PASSWORD"` | Environment variable holding the bundle's password |
| `verify_hostname` | `true` | Check the server certificate's name against `host`. Turn off only for a lab server whose certificate does not name it |
| `direction` | `"both"` | `"both"`, `"to_server"` (only send what the gateway hears) or `"from_server"` (only bring the server's traffic to this side and the mesh) |
| `reconnect_min`, `reconnect_max` | `"2s"`, `"60s"` | Reconnect backoff, doubling from min to max |
| `use_protobuf` | `true` | Switch to TAK Protocol Version 1 when the server offers it |

The PKCS#12 bundle is decrypted in memory and handed to the TLS library
through a temporary file that is encrypted with a one-time password,
readable only by the gateway's user, and deleted immediately after loading.

## [local]

The gateway also works as a small hub between its own TAK connections, so
a client on the TCP endpoint sees the phones on multicast and the reverse.

| Option | Default | Meaning |
|--------|---------|---------|
| `clients_to_clients` | `true` | Events from one TCP or TLS client go to the other clients |
| `multicast_to_clients` | `true` | Multicast traffic goes to TCP and TLS clients |
| `clients_to_multicast` | `true` | Events from TCP and TLS clients go to multicast |
| `server_to_local` | `true` | Events from the TAK Server go to multicast and the clients |
| `local_to_server` | `true` | Multicast and client events go to the TAK Server |
| `replay_to_new_clients` | `true` | A client that connects to the TCP or TLS endpoint first gets the newest unexpired event for each uid that the gateway has passed to its clients, as TAK Server shows a new client the current picture |
| `replay_types` | `["a-*", "b-m-p-*", "b-m-r", "u-d-*", "u-rb-a", "b-a-o-*", "b-a-g", "b-r-f-h-c"]` | CoT types kept for that replay: positions, markers, routes, drawings, emergencies, CASEVAC. GeoChat is left out by default; add `"b-t-f"` to replay recent All Chat Rooms messages too. Direct and team messages are never replayed |
| `replay_max_events` | `1000` | Most events kept for the replay, oldest out first. `0` turns the replay off |
| `replay_persist` | `true` | Keep the replay cache in `state_dir`, sealed with the store key like the SDK's own state, so a client that connects after a gateway restart is still shown the recent picture. Written every 5 seconds when it has changed, and on shutdown; events that went stale while the gateway was down are not replayed. A file sealed with another key is ignored |

Turn these off when another component already does the job, for example
when the phones are also connected to the same TAK Server.

## [forward]

What crosses the mesh.

| Option | Default | Meaning |
|--------|---------|---------|
| `max_event_bytes` | `16384` | Events larger than this (as XML) are not sent (256 to 200000) |
| `min_stale_remaining` | `"2s"` | An event with less life left than this is not sent, and is dropped if it reaches this while waiting |
| `dedup_window` | `"600s"` | How long a `(uid, time)` pair is remembered. An entry lives at least this long, or until the event's stale time if later (at most 24 hours) |
| `dedup_max_entries` | `100000` | Bound on the duplicate memory |
| `forward_foreign_gateway_traffic` | `false` | Send on events that another gateway already brought onto this side (they carry its `_flow-tags_` stamp). Leave off: every gateway sends to every other gateway directly, so relaying again only creates copies |
| `addressed_events` | `"drop"` | Events meant for particular people: a GeoChat to a person or a team rather than All Chat Rooms, or any event with a `<marti><dest>` list. `"drop"` keeps them off the mesh and off this gateway's other local clients (they still go to the TAK Server, which routes them; with no TAK Server uplink, a direct chat between two clients of the same gateway is dropped, counted as `local.addressed_not_bridged`). `"broadcast"` sends them like any other event, so everyone on the far side can read them. Each gateway applies its own setting to what it receives from the mesh too, so a receiver set to `"drop"` drops addressed events even from a sender set to `"broadcast"` |
| `from_multicast`, `from_tcp_clients`, `from_server` | `true` | Which local sources feed the mesh |
| `to_multicast`, `to_tcp_clients`, `to_server` | `true` | Where events from the mesh are written |
| `rules` | see below | Which CoT types cross, and how |

### [[forward.rules]]

An event crosses the mesh only if its type matches a rule. Rules are
checked in order and the first match wins. Writing any rule replaces the
whole default list, so copy the defaults you want to keep.

| Field | Default | Meaning |
|-------|---------|---------|
| `name` | required | Shown in counters and logs. Each rule needs its own name |
| `types` | required | CoT type patterns, shell style: `"a-*"`, `"b-t-f"`, `"b-m-p-?-*"` |
| `mode` | `"reliable"` | `"reliable"`: every event is delivered, with store and forward. `"latest"`: only the newest event per uid matters; a newer one replaces an older one that is waiting, and positions use the non-stored send on direct links |
| `priority` | `"medium"` | `low`, `medium`, `high` or `critical`. Higher priority goes first when the link is busy, and is passed to the SDK as the message priority |
| `min_interval` | `0` | `latest` mode: at most one event per uid per interval |
| `max_age` | `"1h"` | Time from the first send attempt through all retries, limited by the event's stale time. At least `"2s"` |
| `rate` | `0` | Events per second for this rule across all uids (`0` = no limit). Excess events wait (positions coalesce while waiting) |
| `burst` | `10` | Events that may go at once before `rate` applies |

The defaults:

```toml
[[forward.rules]]
name = "emergency"           # 911, ring the bell, in contact, alert cancelled
types = ["b-a-o-*", "b-a-g"]
mode = "reliable"
priority = "critical"
max_age = "1h"

[[forward.rules]]
name = "chat"                # GeoChat and its receipts
types = ["b-t-f", "b-t-f-*"]
mode = "reliable"
priority = "high"
max_age = "24h"
rate = 5
burst = 20

[[forward.rules]]
name = "casevac"             # 9-line MEDEVAC requests
types = ["b-r-f-h-c"]
mode = "reliable"
priority = "high"
max_age = "24h"

[[forward.rules]]
name = "positions"           # every atom: friendly, hostile, neutral, unknown
types = ["a-*"]
mode = "latest"
priority = "medium"
min_interval = "5s"
max_age = "2m"
rate = 10
burst = 20

[[forward.rules]]
name = "markers"             # spot map points, and deletes
types = ["b-m-p-*", "t-x-d-d"]
mode = "reliable"
priority = "medium"
max_age = "24h"
rate = 5
burst = 20

[[forward.rules]]
name = "routes"
types = ["b-m-r"]
mode = "reliable"
priority = "medium"
max_age = "24h"
rate = 2
burst = 10

[[forward.rules]]
name = "drawings"            # circles, polygons, range and bearing lines
types = ["u-d-*", "u-rb-a"]
mode = "reliable"
priority = "low"
max_age = "24h"
rate = 2
burst = 10
```

Never forwarded, whatever the rules say: TAK control and pings (`t-x-c-t`,
`t-x-c-t-r`, `t-x-takp-*`), stale events, and events another gateway
already brought onto this side.

## Environment variables

| Variable | Used for |
|----------|----------|
| `OP_TAK_STORE_KEY` | The store key (name set by `gateway.store_key_env`) |
| `OP_TAK_RELAY_TOKEN` | Relay auth token (name set by `mesh.relay_token_env`) |
| `OP_TAK_P12_PASSWORD` | PKCS#12 password (name set by `server.p12_password_env`) |

Secrets are only ever read from the environment or from files you name.
They are never written to logs or to the status endpoint.

## Command line

| Command | What it does |
|---------|--------------|
| `op-tak-gateway run -c FILE` | Run the gateway until SIGINT or SIGTERM |
| `op-tak-gateway check-config -c FILE` | Validate and print the full configuration with defaults filled in |
| `op-tak-gateway address -c FILE` | Print this gateway's `off1...` address (creates the identity if new). Stop the gateway first: two engines must not share a state directory |
| `op-tak-gateway keygen` | Print a new random store key |
| `op-tak-gateway selftest` | Run two gateways in one process over loopback and pass a position and a chat. Exit status 0 on success |
| `op-tak-gateway send --to HOST:PORT [--chat TEXT]` | Send a test position (or an All Chat Rooms message) to a TAK TCP endpoint |
| `op-tak-gateway watch --to HOST:PORT` | Connect to a TAK TCP endpoint and print one line per event |
| `op-tak-gateway --version` | Print the version |
