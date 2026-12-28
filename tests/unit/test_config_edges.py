# SPDX-License-Identifier: AGPL-3.0-only
"""Bad and edge-case configurations: each must be refused with a message
that names the option, or accepted and run as documented. Found by trying
values the docs do not rule out (TOML allows nan and inf)."""

from __future__ import annotations

import random
import tomllib

import pytest
from fuzzing import cases, rng

from op_tak.config import ConfigError, config_warnings, from_dict

NAN, INF = float("nan"), float("inf")
RULE = {"name": "x", "types": ["a-*"]}
TLS = {"enabled": True, "cert": "c", "key": "k"}


@pytest.mark.parametrize(
    "data, option",
    [
        ({"tcp": {"idle_timeout": NAN}}, "tcp.idle_timeout"),
        ({"tcp": {"idle_timeout": INF}}, "tcp.idle_timeout"),
        ({"tcp": {"idle_timeout": 0}}, "tcp.idle_timeout"),
        ({"tls_listen": {**TLS, "idle_timeout": "0s"}}, "tls_listen.idle_timeout"),
        ({"tcp": {"max_clients": 0}}, "tcp.max_clients"),
        ({"tcp": {"max_clients": -5}}, "tcp.max_clients"),
        ({"tls_listen": {**TLS, "max_clients": 0}}, "tls_listen.max_clients"),
        ({"mesh": {"max_events_per_second": NAN}}, "mesh.max_events_per_second"),
        ({"mesh": {"max_events_per_second": -1.0}}, "mesh.max_events_per_second"),
        ({"mesh": {"burst": 0}}, "mesh.burst"),
        ({"mesh": {"gateway_expiry": NAN}}, "mesh.gateway_expiry"),
        ({"mesh": {"gateway_expiry": INF}}, "mesh.gateway_expiry"),
        ({"forward": {"min_stale_remaining": NAN}}, "forward.min_stale_remaining"),
        ({"forward": {"dedup_window": INF}}, "forward.dedup_window"),
        ({"server": {"enabled": True, "host": "x", "reconnect_min": INF, "reconnect_max": INF}}, "server.reconnect"),
        ({"forward": {"rules": [{**RULE, "rate": NAN}]}}, "rate"),
        ({"forward": {"rules": [{**RULE, "rate": INF}]}}, "rate"),
        ({"forward": {"rules": [{**RULE, "max_age": 0}]}}, "max_age"),
        ({"forward": {"rules": [{**RULE, "max_age": "1s"}]}}, "max_age"),
        ({"forward": {"rules": [{**RULE, "max_age": INF}]}}, "max_age"),
        ({"forward": {"rules": [{**RULE, "mode": "latest", "min_interval": NAN}]}}, "min_interval"),
        ({"forward": {"rules": [RULE, {**RULE, "types": ["b-*"]}]}}, "name"),
        ({"multicast": {"group": "10.0.0.1:6969"}}, "multicast.group"),
        ({"multicast": {"chat_group": "192.168.1.255:17012"}}, "multicast.chat_group"),
        ({"multicast": {"extra_inputs": ["8.8.8.8:6969"]}}, "multicast.extra_inputs"),
        ({"multicast": {"interface": "eth0"}}, "multicast.interface"),
        ({"multicast": {"interface": "fe80::1"}}, "multicast.interface"),
        ({"tcp": {"listen": "127.0.0.1:8087"}, "gateway": {"status_listen": "127.0.0.1:8087"}}, "8087"),
        ({"tcp": {"listen": "0.0.0.0:7878"}}, "7878"),
        ({"tls_listen": {"enabled": True, "listen": "0.0.0.0:8087", "cert": "c", "key": "k"}}, "8087"),
    ],
)
def test_bad_values_are_refused_naming_the_option(data, option):
    with pytest.raises(ConfigError) as err:
        from_dict(data)
    assert option in str(err.value)


@pytest.mark.parametrize(
    "data",
    [
        {"tcp": {"idle_timeout": "250ms"}},
        {"mesh": {"max_events_per_second": 0}},  # documented: no limit
        {"mesh": {"gateway_expiry": 0}},  # documented: never
        {"forward": {"rules": [{**RULE, "max_age": "2s"}]}},
        {"multicast": {"group": "239.255.255.250:1900", "interface": "192.168.1.5"}},
        {"multicast": {"enabled": False, "group": "not checked when off"}},
        {"tcp": {"listen": "127.0.0.1:0"}, "gateway": {"status_listen": "127.0.0.1:0"}},  # 0 = any free port
        {"tcp": {"listen": "10.0.0.1:8087"}, "tls_listen": {"enabled": True, "listen": "10.0.0.2:8087",
                                                           "cert": "c", "key": "k"}},
    ],
)
def test_edge_values_that_are_fine(data):
    from_dict(data)


def test_no_rules_runs_but_warns_that_nothing_crosses():
    cfg = from_dict({"forward": {"rules": []}})
    assert any("forward.rules" in w for w in config_warnings(cfg))


def _random_value(r: random.Random):
    return r.choice([
        0, 1, -1, 2**63, 1.5, -0.0, NAN, INF, -INF, True, False, "", "x", "5s", "-5s", "1e9", "0.0.0.0:0",
        "239.2.3.1:6969", "999.1.1.1:1", "[::]:1", ":", "off1abc", ["a-*"], [], [1], {"a": 1}, "\x00",
    ])


def test_random_configurations_are_refused_cleanly_or_accepted():
    """Random option values in every section: from_dict raises ConfigError
    or returns a config; nothing else escapes."""
    r = rng("config")
    from op_tak import config as c

    sections = {
        "gateway": c.GatewaySection(), "mesh": c.MeshSection(), "multicast": c.MulticastSection(),
        "tcp": c.TcpSection(), "tls_listen": c.TlsListenSection(), "server": c.ServerSection(),
        "local": c.LocalSection(), "forward": c.ForwardSection(),
    }
    for _ in range(cases(3000)):
        data: dict = {}
        for _ in range(r.randint(1, 4)):
            name = r.choice(list(sections))
            option = r.choice(list(vars(sections[name])))
            data.setdefault(name, {})[option] = _random_value(r)
        if r.random() < 0.3:
            data.setdefault("forward", {})["rules"] = [
                {k: _random_value(r) if r.random() < 0.3 else v for k, v in RULE.items()}
                | ({r.choice(["mode", "priority", "rate", "burst", "max_age", "min_interval"]): _random_value(r)})
            ]
        try:
            from_dict(data)
        except ConfigError:
            pass


def test_toml_with_nan_reaches_validation():
    data = tomllib.loads("[tcp]\nidle_timeout = nan\n")
    with pytest.raises(ConfigError):
        from_dict(data)
