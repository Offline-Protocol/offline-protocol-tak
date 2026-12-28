# SPDX-License-Identifier: AGPL-3.0-only
"""Interop: real TAK software on two isolated networks, joined only by two
gateways talking over the Offline Protocol mesh.

Run by the ``interop`` CI job after ``tests/interop/run.sh up``. Every
assertion reads what PyTAK clients and a taky server actually received;
the tools never import the gateway.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import time
from pathlib import Path

import pytest

HERE = Path(__file__).parent
OUT = HERE / "work" / "out"
COMPOSE = ["docker", "compose", "-f", str(HERE / "compose.yml"), "-p", "optak-iop"]
SA = "239.2.3.1:6969"
CHAT = "224.10.10.1:17012"
GW_A = "172.28.1.10"
GW_B = "172.28.2.10"
TLS = ["--tls-cert", "/certs/tools.crt", "--tls-key", "/certs/tools.key", "--tls-ca", "/certs/ca.crt"]
WAIT = float(os.environ.get("IOP_WAIT", "45"))

pytestmark = pytest.mark.skipif(not OUT.parent.exists(), reason="interop stack is not up (tests/interop/run.sh up)")


def dc(*args: str, check: bool = True, timeout: float = 120) -> subprocess.CompletedProcess:
    return subprocess.run([*COMPOSE, *args], capture_output=True, text=True, check=check, timeout=timeout)


def tool(service: str, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    result = dc("exec", "-T", service, "python", *args, check=False)
    if check and result.returncode != 0:
        raise AssertionError(f"{service} {' '.join(args)} failed:\n{result.stdout}\n{result.stderr}")
    return result


def listen(service: str, name: str, *args: str) -> None:
    dc("exec", "-d", service, "python", "listen.py", *args, f"/out/{name}.jsonl")


def records(name: str) -> list[dict]:
    path = OUT / f"{name}.jsonl"
    if not path.exists():
        return []
    out = []
    for line in path.read_text().splitlines():
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            pass
    return out


def wait_for(name: str, uid: str, timeout: float = WAIT) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for r in records(name):
            if r.get("uid") == uid:
                return r
        time.sleep(0.25)
    raise AssertionError(f"{uid} never reached {name}; it saw {[r.get('uid') for r in records(name)][-20:]}")


def never(name: str, uid: str) -> None:
    assert not [r for r in records(name) if r.get("uid") == uid], f"{uid} reached {name} but must not"


def status(service: str, host: str) -> dict:
    r = tool(service, "-c", f"import urllib.request;print(urllib.request.urlopen('http://{host}:8088/status',timeout=5).read().decode())")
    return json.loads(r.stdout)


B_FEEDS = ["b-mcast-sa", "b-mcast-chat", "b-tcp", "b-tcp-proto", "b-taky"]


@pytest.fixture(scope="module", autouse=True)
def stack():
    OUT.mkdir(parents=True, exist_ok=True)
    # Gateways linked over the mesh, and gw-b attached to the TAK server.
    deadline = time.monotonic() + 120
    last = None
    while time.monotonic() < deadline:
        try:
            a = status("tools-a", GW_A)
            b = status("tools-b", GW_B)
            last = (a["mesh"]["gateways"], b["server"])
            if any(g["proved"] for g in a["mesh"]["gateways"]) and any(
                g["proved"] for g in b["mesh"]["gateways"]
            ) and b["server"]["state"] == "connected":
                break
        except (AssertionError, json.JSONDecodeError, KeyError) as exc:
            last = exc
        time.sleep(1)
    else:
        raise AssertionError(f"stack never became ready: {last}")
    listen("tools-b", "b-mcast-sa", "mcast", SA, "--local-addr", "172.28.2.50")
    listen("tools-b", "b-mcast-chat", "mcast", CHAT, "--local-addr", "172.28.2.50")
    listen("tools-b", "b-tcp", "tcp", f"{GW_B}:8087")
    listen("tools-b", "b-tcp-proto", "tcp-proto", f"{GW_B}:8087")
    listen("tools-b", "b-taky", "tls", "taky:8089", *TLS, "--sa-uid", "IOP-TAKY-WATCHER")
    listen("tools-a", "a-mcast-sa", "mcast", SA, "--local-addr", "172.28.1.50")
    listen("tools-a", "a-mcast-chat", "mcast", CHAT, "--local-addr", "172.28.1.50")
    listen("tools-a", "a-tcp", "tcp", f"{GW_A}:8087")
    time.sleep(4)
    yield


def send_a(url: str, vector: str, *args: str) -> None:
    extra = ["--local-addr", "172.28.1.50"] if url.startswith("udp") else []
    tool("tools-a", "send.py", url, vector, *extra, *args)


def test_side_a_cannot_reach_side_b_except_through_the_mesh():
    probe = (
        "import socket,sys\n"
        "for host,port in (('172.28.2.10',8087),('172.28.2.20',8089),('172.28.3.11',7878)):\n"
        "    s=socket.socket();s.settimeout(2)\n"
        "    try:\n"
        "        s.connect((host,port));print('REACHABLE',host,port);sys.exit(1)\n"
        "    except OSError: pass\n"
        "print('isolated')\n"
    )
    r = tool("tools-a", "-c", probe, check=False)
    assert "isolated" in r.stdout, r.stdout + r.stderr


def test_position_from_atak_style_multicast_xml_reaches_every_side_b_client():
    send_a(f"udp+wo://{SA}", "pli-atak.xml", "--uid", "IOP-POS-XML")
    sa = wait_for("b-mcast-sa", "IOP-POS-XML")
    assert sa["type"] == "a-f-G-U-C" and sa["flow_tagged"]
    assert "contact" in sa["detail_tags"] and "takv" in sa["detail_tags"]
    wait_for("b-tcp", "IOP-POS-XML")
    proto = wait_for("b-tcp-proto", "IOP-POS-XML")
    assert proto["callsign"] == "Cool Bear"
    # And through the gateway's TLS uplink to the TAK server's other clients.
    wait_for("b-taky", "IOP-POS-XML")


def test_geochat_from_a_tcp_client_reaches_the_chat_group_tcp_and_the_server():
    uid = "GeoChat.IOP-A.All Chat Rooms.chat-1"
    send_a(f"tcp://{GW_A}:8087", "geochat-all.xml", "--uid", uid)
    chat = wait_for("b-mcast-chat", uid)
    assert chat["type"] == "b-t-f" and chat["remarks"] == "Rally point moved north 200 m"
    assert wait_for("b-tcp", uid)["remarks"] == "Rally point moved north 200 m"
    assert wait_for("b-taky", uid)["remarks"] == "Rally point moved north 200 m"
    never("b-mcast-sa", uid)  # chat goes to the chat group only


def test_protobuf_mesh_multicast_from_pytak_takproto():
    send_a(f"udp+wo://{SA}", "pli-atak.xml", "--proto", "--uid", "IOP-POS-PROTO")
    xml = wait_for("b-mcast-sa", "IOP-POS-PROTO")
    assert xml["kind"] == "mcast-xml"
    proto = wait_for("b-tcp-proto", "IOP-POS-PROTO")
    assert proto["callsign"] == "Cool Bear"


def test_protobuf_stream_from_a_tcp_client():
    send_a(f"tcp://{GW_A}:8087", "marker-spot.xml", "--proto", "--uid", "IOP-MARKER-PROTO")
    got = wait_for("b-tcp", "IOP-MARKER-PROTO")
    assert got["type"] == "b-m-p-s-m"
    wait_for("b-mcast-sa", "IOP-MARKER-PROTO")


def test_route_drawing_and_emergency_cross():
    send_a(f"tcp://{GW_A}:8087", "route.xml", "--uid", "IOP-ROUTE")
    send_a(f"tcp://{GW_A}:8087", "drawing-circle.xml", "--uid", "IOP-CIRCLE")
    send_a(f"udp+wo://{SA}", "emergency-911.xml", "--uid", "IOP-911")
    route = wait_for("b-tcp", "IOP-ROUTE")
    assert route["detail_tags"].count("link") == 3
    wait_for("b-tcp", "IOP-CIRCLE")
    assert wait_for("b-mcast-sa", "IOP-911")["type"] == "b-a-o-tbl"


def test_duplicates_over_multicast_and_tcp_arrive_once():
    uid = "GeoChat.IOP-A.All Chat Rooms.dedup-1"
    at = dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%S.000+00:00")
    # The same event (same uid and time): three times on the LAN, twice from a TCP client.
    tool("tools-a", "send.py", f"udp+wo://{CHAT}", "geochat-all.xml", "--local-addr", "172.28.1.50",
         "--uid", uid, "--repeat", "3", "--at", at)
    tool("tools-a", "send.py", f"tcp://{GW_A}:8087", "geochat-all.xml", "--uid", uid, "--repeat", "2", "--at", at)
    wait_for("b-mcast-chat", uid)
    wait_for("b-tcp", uid)
    wait_for("b-taky", uid)
    time.sleep(8)
    for feed in ("b-mcast-chat", "b-tcp", "b-taky"):
        n = sum(1 for r in records(feed) if r.get("uid") == uid)
        assert n == 1, f"{feed} saw {uid} {n} times"
    a = status("tools-a", GW_A)
    assert a["policy"].get("to_mesh.duplicate", 0) + a["gateway"].get("in.duplicate", 0) >= 4


def test_stale_and_not_allowed_events_stay_on_side_a():
    send_a(f"udp+wo://{SA}", "pli-atak.xml", "--uid", "IOP-STALE", "--stale-offset", "-5")
    send_a(f"udp+wo://{SA}", "pli-atak.xml", "--uid", "IOP-ODD-TYPE", "--type", "y-x-iop")
    send_a(f"tcp://{GW_A}:8087", "ping.xml", "--uid", "IOP-PING")
    send_a(f"udp+wo://{SA}", "pli-atak.xml", "--uid", "IOP-AFTER")  # a marker that the path works
    wait_for("b-mcast-sa", "IOP-AFTER")
    time.sleep(5)
    for feed in B_FEEDS:
        for uid in ("IOP-STALE", "IOP-ODD-TYPE", "IOP-PING"):
            never(feed, uid)
    policy = status("tools-a", GW_A)["policy"]
    assert policy.get("to_mesh.stale", 0) >= 1
    assert policy.get("to_mesh.type_not_allowed", 0) >= 1


def test_tak_server_users_reach_side_a_through_the_uplink():
    uid = "GeoChat.IOP-SRV-USER.All Chat Rooms.srv-1"
    tool("tools-b", "send.py", "tls://taky:8089", "geochat-all.xml", "--uid", uid, *TLS,
         "--sa-first", "IOP-SRV-USER", "--linger", "2")
    chat = wait_for("a-mcast-chat", uid)
    assert chat["remarks"] == "Rally point moved north 200 m" and chat["flow_tagged"]
    wait_for("a-tcp", uid)
    wait_for("a-mcast-sa", "IOP-SRV-USER")  # the server user's position too


def test_a_tak_client_that_connects_later_is_shown_recent_markers_but_not_old_chat():
    """Replay of recent SA: a PyTAK client that connects to gw-b after the
    events crossed still gets the newest marker, route and drawing."""
    listen("tools-b", "b-tcp-late", "tcp", f"{GW_B}:8087")
    for uid in ("IOP-MARKER-PROTO", "IOP-ROUTE", "IOP-CIRCLE"):
        assert wait_for("b-tcp-late", uid)["flow_tagged"]
    time.sleep(2)
    never("b-tcp-late", "GeoChat.IOP-A.All Chat Rooms.chat-1")
    assert status("tools-b", GW_B)["gateway"].get("local.replayed", 0) >= 3


def test_counters_after_the_run():
    a = status("tools-a", GW_A)
    b = status("tools-b", GW_B)
    assert a["gateway"].get("mesh.events_out", 0) >= 8
    assert b["gateway"].get("mesh.events_in", 0) >= 8
    assert b["server"]["state"] == "connected"
    assert a["mesh"]["stats"]["send_errors"] == 0
    # Every mesh message each gateway received was MLS-encrypted end to end.
    for s in (a, b):
        assert s["mesh"]["stats"]["received"] >= 1
        assert s["mesh"]["stats"]["received_unencrypted"] == 0
    assert any(g["direct"] for g in a["mesh"]["gateways"])


def test_the_uplink_comes_back_after_the_tak_server_restarts():
    """taky is stopped for 15 s and started again (the same address, a new
    process): gateway B notices, reconnects with TLS, and a taky user's
    chat sent afterwards still reaches side A. Runs last: it drops every
    other connection to taky."""
    before = status("tools-b", GW_B)["server"]["connects"]
    dc("stop", "-t", "2", "taky")
    deadline = time.monotonic() + 90
    while status("tools-b", GW_B)["server"]["state"] == "connected":
        assert time.monotonic() < deadline, "gateway B never noticed taky had stopped"
        time.sleep(1)
    time.sleep(15)
    dc("start", "taky")
    deadline = time.monotonic() + 180
    while True:
        srv = status("tools-b", GW_B)["server"]
        if srv["state"] == "connected" and srv["connects"] > before:
            break
        assert time.monotonic() < deadline, f"gateway B did not reconnect to taky: {srv}"
        time.sleep(1)
    uid = "GeoChat.IOP-SRV-USER.All Chat Rooms.after-restart"
    tool("tools-b", "send.py", "tls://taky:8089", "geochat-all.xml", "--uid", uid, *TLS,
         "--sa-first", "IOP-SRV-USER", "--linger", "2")
    wait_for("a-tcp", uid)
