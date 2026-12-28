# Integration guide

Recipes for putting the gateway into a real deployment, and for building
it into your own product. Each recipe lists what to install where, the
configuration, and how to check it works. Options are described in
[CONFIGURATION.md](CONFIGURATION.md).

- [Before you start](#before-you-start)
- [Recipe 1: two Wi-Fi islands joined by a radio link](#recipe-1-two-wi-fi-islands-joined-by-a-radio-link)
- [Recipe 2: field teams to a command post TAK Server](#recipe-2-field-teams-to-a-command-post-tak-server)
- [Recipe 3: vehicles that come and go](#recipe-3-vehicles-that-come-and-go)
- [Recipe 4: gateways far apart, with Offline Protocol devices in between](#recipe-4-gateways-far-apart-with-offline-protocol-devices-in-between)
- [Recipe 5: TAK clients over TLS with client certificates](#recipe-5-tak-clients-over-tls-with-client-certificates)
- [Recipe 6: a WinTAK workstation with no multicast](#recipe-6-a-wintak-workstation-with-no-multicast)
- [Run it as a service](#run-it-as-a-service)
- [Run it in a container](#run-it-in-a-container)
- [Size it for the link](#size-it-for-the-link)
- [Monitoring](#monitoring)
- [Building it into your product](#building-it-into-your-product)
- [Upgrading](#upgrading)
- [What comes next](#what-comes-next)

## Before you start

On every gateway host:

1. Install the gateway (README, [Install](../README.md#install)) and run
   `op-tak-gateway selftest`. It must print `"ok": true`.
2. Write `gateway.toml` from one of the recipes (`op-tak-gateway example
   minimal > gateway.toml` is a starting point), then check it with
   `op-tak-gateway check-config -c gateway.toml`. Read the warnings it
   prints.
3. Install it as a service ([Run it as a service](#run-it-as-a-service)).
   That creates the `op-tak` user, `/etc/op-tak` and a store key.
4. Note the gateway's address. On a running gateway:
   ```bash
   curl -s http://127.0.0.1:8088/status | python3 -c 'import json,sys;print(json.load(sys.stdin)["mesh"]["address"])'
   ```
   It is also in the log line `running; mesh address off1...`. You need it
   for `mesh.allowed_gateways` on the other gateways. Then add the other
   gateways' addresses to this one's `mesh.allowed_gateways` and restart it.
5. Open the ports the recipe uses: 7878/tcp between gateways (peer
   streams), 5353/udp on the LAN if you use DNS-SD discovery, 8087/tcp
   (and 8089/tcp for TLS) for TAK clients, and let multicast through on the
   phones' Wi-Fi (many access points filter or rate-limit it; see
   [TROUBLESHOOTING.md](TROUBLESHOOTING.md#phones-on-the-same-wi-fi-see-nothing)).
6. Keep the host's clock on NTP or GPS.

For anything beyond a lab, set `mesh.allowed_gateways` on every gateway to
the list of all your gateways' addresses.

## Recipe 1: two Wi-Fi islands joined by a radio link

Two teams, each with phones on its own Wi-Fi access point. A
point-to-point or mesh radio with an Ethernet port joins the two sites, but
there is no TAK Server and no internet.

```mermaid
flowchart LR
  P1[ATAK phones] --- AP1[Wi-Fi AP] --- G1[Gateway 1]
  G1 --- R1((radio)) -. RF link .- R2((radio)) --- G2[Gateway 2]
  G2 --- AP2[Wi-Fi AP] --- P2[ATAK phones]
```

Hardware: a small Linux computer at each site (a Raspberry Pi 4 or 5 is
plenty) with two interfaces, one on the Wi-Fi LAN and one cabled to the
radio. Give the radio side a static address on its own subnet.

Gateway 1 (`/etc/op-tak/gateway.toml`):

```toml
[gateway]
name = "site-1"
state_dir = "/var/lib/op-tak"

[mesh]
listen = "10.20.0.1:7878"               # the radio-side address
peers = ["off1<gateway 2 address>@10.20.0.2:7878"]
lan_discovery = false                   # nothing to discover over the radio
allowed_gateways = ["off1<gateway 2 address>"]
max_events_per_second = 10

[multicast]
interface = "192.168.10.1"              # the Wi-Fi-side address

[tcp]
listen = "192.168.10.1:8087"
```

Gateway 2 is the mirror image (`10.20.0.2`, its own Wi-Fi address,
gateway 1's address in `peers` and `allowed_gateways`). Either side can
dial; one entry in `peers` is enough.

Check: on each gateway, `curl -s localhost:8088/status` shows the other
under `mesh.gateways` with `"proved": true`. A phone at site 1 sees the
site 2 phones on its map within a few seconds of their next position
report.

For a radio that gives you less than about 50 KB/s, start from
[examples/configs/field-kit.toml](../examples/configs/field-kit.toml).

## Recipe 2: field teams to a command post TAK Server

Field teams run their own gateways (recipe 1, or recipe 3). The command
post has a TAK Server and wants the field picture on it, and wants its
own chat and markers to reach the field.

```mermaid
flowchart LR
  F1[Field gateway] -. mesh .- CP[Command post gateway]
  F2[Field gateway] -. mesh .- CP
  CP -- TLS 8089, client cert --- TS[TAK Server]
  TS --- WT[WinTAK operators]
```

1. On the TAK Server, create a client certificate for the gateway as you
   would for a user (for example with the TAK Server `makeCert.sh client
   op-tak-gateway` script), and put it in a group that should see the
   field traffic. Copy the `.p12` bundle and the truststore CA to the
   gateway host.
2. Command post gateway, from
   [examples/configs/tak-server-uplink.toml](../examples/configs/tak-server-uplink.toml):

   ```toml
   [server]
   enabled = true
   host = "tak.cp.internal"
   port = 8089
   ca = "/etc/op-tak/certs/tak-ca.pem"
   p12 = "/etc/op-tak/certs/op-tak-gateway.p12"
   p12_password_env = "OP_TAK_P12_PASSWORD"

   [local]
   server_to_local = false    # do not copy the server's picture onto the CP LAN
   ```

   If your truststore is a `.p12` or `.jks` file, export the CA as PEM
   first:
   `openssl pkcs12 -in truststore-root.p12 -nokeys -out tak-ca.pem`.
3. Put `OP_TAK_P12_PASSWORD` in the service environment file next to the
   store key.

The gateway appears on the server as a connected client. Field positions
and chat appear on the server's clients; server users' All Chat Rooms
messages, markers and positions go out to the field. Direct and team chat
from server users is not sent to the field (see
[Limits](../README.md#limits)).

The server's own data sync, mission packages and video are not bridged.

## Recipe 3: vehicles that come and go

Each vehicle has a gateway on its own Wi-Fi for the crew's devices.
Vehicles meet at a rally point or pass within range of each other; there
is no fixed infrastructure.

Use DNS-SD discovery (`lan_discovery = true`) when vehicles join a shared
network on arrival, or Bluetooth LE (`ble = true`, untested in CI) for a
short-range direct link. Positions are not stored for long (`max_age =
"2m"` by default), so when two vehicles meet, they exchange their current
picture, not a backlog of old positions. Chat, markers and emergencies
from the last 24 hours are delivered on contact.

```toml
[gateway]
name = "vic-3"
state_dir = "/var/lib/op-tak"

[mesh]
lan_discovery = true
ble = false                     # set true if the host has a BlueZ adapter
allowed_gateways = ["off1...", "off1...", "off1..."]   # the whole fleet

[multicast]
interface = "192.168.33.1"
```

Every gateway forwards to every gateway it knows, and learns the others
from each other's greetings. Events for a gateway that is out of reach
wait in the sender's queue until a path to it exists or they expire.

## Recipe 4: gateways far apart, with Offline Protocol devices in between

When other Offline Protocol devices (relay boxes, or phones running an app
built on the SDK) are between two gateways, the SDK carries gateway
traffic across them, encrypted end to end. The devices in between see
nothing but ciphertext and routing metadata.

Two things to configure:

- Both gateways must list each other in `mesh.gateways` (or learn of each
  other from a third gateway they both meet), because a gateway only greets
  devices it is directly linked to.
- Keep `mesh.app_label` the same on all gateways. CI tests a relay node
  with the same label; relaying through devices that use a different label
  has not been tested.

```toml
[mesh]
gateways = ["off1<the far gateway>"]
initial_ttl = 8          # allow more hops than the default 5
```

CI tests this with a bare SDK node between two gateways (job `e2e-sdk`,
test `test_two_gateways_through_a_relay_that_is_not_a_gateway`).

## Recipe 5: TAK clients over TLS with client certificates

Use this when the gateway's client port is on a network you do not fully
control. From [examples/configs/tls-endpoint.toml](../examples/configs/tls-endpoint.toml):

```toml
[tcp]
enabled = false

[tls_listen]
enabled = true
listen = "0.0.0.0:8089"
cert = "/etc/op-tak/certs/server.pem"
key = "/etc/op-tak/certs/server.key"
client_ca = "/etc/op-tak/certs/clients-ca.pem"
```

Issue client certificates from `clients-ca.pem`. In ATAK, add the server
with protocol SSL, port 8089, and import the client `.p12` and the CA
(truststore) in the connection's certificate settings. You can reuse the
certificates of an existing TAK Server: point `client_ca` at the TAK
Server's CA, and clients that already work with that server will work
here.

## Recipe 6: a WinTAK workstation with no multicast

A laptop on a different subnet, a VPN, or a USB-tethered phone cannot
hear multicast. Add the gateway as a server: protocol TCP, the gateway's
address, port 8087 (or TLS, recipe 5). With the default `[local]`
settings, that client sees the multicast phones and the phones see it, as
well as everything from the mesh.

## Run it as a service

The systemd unit is in [deploy/systemd/op-tak-gateway.service](../deploy/systemd/op-tak-gateway.service).
From the unpacked release directory (it holds `op-tak-gateway` and
`deploy/`), with your `gateway.toml` next to it:

```bash
cp deploy/systemd/op-tak-gateway.service .
sudo useradd --system --home /var/lib/op-tak --create-home op-tak
sudo install -m 0755 op-tak-gateway /usr/local/bin/
sudo install -d -m 0750 -g op-tak /etc/op-tak
sudo install -m 0640 -g op-tak gateway.toml /etc/op-tak/
sudo install -m 0600 /dev/null /etc/op-tak/store-key.env
echo "OP_TAK_STORE_KEY=$(op-tak-gateway keygen)" | sudo tee /etc/op-tak/store-key.env >/dev/null
sudo cp op-tak-gateway.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now op-tak-gateway
journalctl -u op-tak-gateway -f
```

`/etc/op-tak` and `gateway.toml` belong to group `op-tak`, so the service
can read them and other users cannot. `store-key.env` stays readable by
root only: systemd reads it before it starts the gateway as `op-tak`. Put
certificates and PKCS#12 bundles in `/etc/op-tak/certs` the same way:

```bash
sudo install -d -m 0750 -g op-tak /etc/op-tak/certs
sudo install -m 0640 -g op-tak tak-ca.pem op-tak-gateway.p12 /etc/op-tak/certs/
```

After editing `/etc/op-tak/gateway.toml`, run `sudo systemctl restart
op-tak-gateway`. CI runs the commands above on Ubuntu 22.04 (x86_64 and
arm64) with the release binary and checks that the service runs as
`op-tak`, reads its configuration, cannot read the key file, and keeps its
mesh address across a restart (`packaging/systemd-check.sh`).

With the Python wheel instead of the binary, install it in a virtualenv
that the service can read and link the command into place (this variant is
not run in CI):

```bash
sudo python3 -m venv /opt/op-tak
sudo /opt/op-tak/bin/pip install offline_protocol_tak-0.1.2-py3-none-any.whl
sudo ln -s /opt/op-tak/bin/op-tak-gateway /usr/local/bin/op-tak-gateway
```

and skip the `install -m 0755 op-tak-gateway` line.

Back up `/etc/op-tak/store-key.env` and `/var/lib/op-tak` together. One
without the other is useless.

## Run it in a container

```bash
docker build -f docker/Dockerfile -t offline-protocol-tak .
docker run -d --name op-tak --network host --restart unless-stopped \
  -e OP_TAK_STORE_KEY \
  -v /etc/op-tak/gateway.toml:/etc/op-tak/gateway.toml:ro \
  -v op-tak-state:/var/lib/op-tak \
  offline-protocol-tak
```

Use `--network host`: multicast to the phones does not cross Docker's
default bridge. Set `state_dir = "/var/lib/op-tak"` in the configuration.
For Bluetooth LE in a container you also need the host's D-Bus socket and
the `NET_ADMIN` capability; that has not been tested.

The CI interop test (`tests/interop/compose.yml`) shows a complete
two-site setup with a TAK server, using separate Docker networks.

## Size it for the link

Numbers to plan with (measured on the test vectors, before the SDK's own
framing and encryption, which add roughly 100 to 200 bytes per message):

| Event | XML | Mesh envelope |
|-------|-----|---------------|
| ATAK position | about 710 B | about 340 B |
| GeoChat | about 990 B | about 350 B |
| Spot marker | about 700 B | about 300 B |
| Route | about 990 B | about 320 B |
| Circle | about 580 B | about 260 B |
| 911 alert | about 510 B | about 210 B |

Traffic per receiving gateway is roughly users times message size divided
by the position interval, plus chat. For 12 users at the default 5
seconds, counting about 500 B per position with SDK overhead:
12 x 500 B / 5 s, about 1.2 KB/s. Each additional gateway adds
the same again on the sending side. Bluetooth LE links carry a few KB/s at
best; LoRa-class links far less (and are not supported in this release).
On slow links:

- raise `min_interval` for positions to 15 to 30 seconds;
- lower `mesh.max_events_per_second` to what the link carries (in events);
- remove rules for types you do not need (drawings, routes);
- leave `forward.addressed_events` at `"drop"`.

Watch `scheduler.queued` and `scheduler.coalesced` in `/status`: a queue
that keeps growing means the limits are above what the link carries.

## Monitoring

`GET /health` returns `ok` (HTTP 200) while the gateway runs.
`GET /status` returns JSON:

| Field | Meaning |
|-------|---------|
| `mesh.address` | This gateway's `off1...` address |
| `mesh.carriers` | Each transport: `running`, `unavailable` or `failed: ...` |
| `mesh.gateways[]` | Known gateways: `proved`, `direct`, `static`, events sent and received |
| `mesh.stats` | Messages received, hellos, `received_unencrypted` (must be 0), `rejected_sender`, ephemeral and stored sends, delivered and failed |
| `policy` | Admission counters, for example `to_mesh.forwarded`, `to_mesh.stale`, `from_mesh.duplicate` |
| `scheduler` | `queued`, `sent`, `coalesced`, `rate_waits`, `queue_overflow`, `stale_in_queue` |
| `gateway` | Inputs by source, local hub duplicates, mesh events in and out |
| `multicast`, `tcp`, `tls`, `server` | Per-interface counters and connected clients |

The status contains no message content and no keys. Scrape it from the
host (it listens on loopback), or put a proxy with authentication in
front of it.

## Building it into your product

The gateway is a Python package (`op_tak`) and can be embedded:

```python
import asyncio
from op_tak.config import load
from op_tak.gateway import Gateway

async def main():
    gw = Gateway(load("/etc/op-tak/gateway.toml"))
    await gw.start()
    print(gw.mesh.address)
    try:
        while True:
            await asyncio.sleep(10)
            print(gw.status()["mesh"]["gateways"])
    finally:
        await gw.stop()

asyncio.run(main())
```

Stable within 0.x: the configuration file format, the CLI, the `/status`
field names listed above, and the mesh wire format (a 0.1 gateway and a
later 0.x gateway interoperate). The Python module layout is not yet a
stable API.

If your product already uses the Offline Protocol SDK, do not run two
engines on one identity. Run the gateway with its own `state_dir`; it will
appear to your app as another peer.

Licensing: the gateway is AGPL-3.0-only. Shipping it inside a closed product,
or running a modified copy as a network service, needs the source offer
the AGPL requires, or a commercial license from Offline Protocol
(https://offlineprotocol.com).

## Upgrading

Stop the gateway, replace the binary or wheel, start it again. The state
directory and store key carry over. Read [CHANGELOG.md](../CHANGELOG.md)
for configuration changes.

## What comes next

Not in 0.1, planned:

- **ATAK plugin.** Runs the mesh directly on the phone, so a team with no
  gateway box still connects. It needs the ATAK plugin SDK from tak.gov
  and its own signing and release process; it is a separate project.
- **Android companion app.** A gateway that runs on an Android phone or
  tablet and serves ATAK on the same device over localhost. It depends on
  the Offline Protocol Android SDK and has not been started.
- **Data packages and mission packages** over the SDK's file transfer.
- **TAK Server federation** (as a federate rather than a client).
- **Addressed delivery**: carry direct and team chat to only the gateways
  that serve the addressee.
- **Lower-bandwidth carriers** (LoRa-class radios) once the SDK supports
  them.
