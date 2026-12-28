# SPDX-License-Identifier: AGPL-3.0-only
from pathlib import Path

import pytest

from op_tak.config import ConfigError, duration, from_dict, load

EXAMPLES = Path(__file__).parents[2] / "examples" / "configs"


def test_defaults_are_valid_and_have_rules():
    cfg = from_dict({})
    names = [r.name for r in cfg.forward.rules]
    assert names[:4] == ["emergency", "chat", "casevac", "positions"]
    assert cfg.rule_for("a-f-G-U-C").name == "positions"
    assert cfg.rule_for("b-t-f").name == "chat"
    assert cfg.rule_for("b-a-o-tbl").name == "emergency"
    assert cfg.rule_for("t-x-c-t") is None
    assert cfg.multicast.group == "239.2.3.1:6969"
    assert cfg.tcp.listen == "0.0.0.0:8087"


def test_durations():
    assert duration("5s", "x") == 5
    assert duration("10m", "x") == 600
    assert duration("250ms", "x") == 0.25
    assert duration(3, "x") == 3
    with pytest.raises(ConfigError):
        duration("soon", "x")


@pytest.mark.parametrize(
    "data",
    [
        {"nope": {}},
        {"mesh": {"nope": 1}},
        {"mesh": {"listen": "nowhere"}},
        {"mesh": {"gateways": ["not-an-address"]}},
        {"mesh": {"lan_discovery": "yes"}},
        {"multicast": {"output_format": "json"}},
        {"server": {"enabled": True}},
        {"server": {"enabled": True, "host": "h", "direction": "sideways"}},
        {"tls_listen": {"enabled": True}},
        {"forward": {"rules": [{"name": "x", "types": []}]}},
        {"forward": {"rules": [{"name": "x", "types": ["a-*"], "mode": "fast"}]}},
        {"forward": {"rules": [{"name": "x", "types": ["a-*"], "priority": "urgent"}]}},
        {"forward": {"max_event_bytes": 10}},
        {"mesh": {"gateway_expiry": "30s"}},
        {"local": {"replay_max_events": -1}},
        {"local": {"replay_types": "a-*"}},
    ],
)
def test_refuses_bad_config(data):
    with pytest.raises(ConfigError):
        from_dict(data)


def test_custom_rules_replace_defaults():
    cfg = from_dict({"forward": {"rules": [{"name": "only-chat", "types": ["b-t-f"]}]}})
    assert cfg.rule_for("a-f-G") is None
    assert cfg.rule_for("b-t-f").name == "only-chat"


@pytest.mark.parametrize("path", sorted(EXAMPLES.glob("*.toml")), ids=lambda p: p.name)
def test_every_example_config_loads(path):
    cfg = load(path)
    assert cfg.forward.rules


def test_relative_paths_follow_the_file(tmp_path):
    f = tmp_path / "gw.toml"
    f.write_text('[gateway]\nstate_dir = "state"\n[server]\nenabled = true\nhost = "tak"\nca = "certs/ca.pem"\n')
    cfg = load(f)
    assert cfg.gateway.state_dir == str(tmp_path / "state")
    assert cfg.server.ca == str(tmp_path / "certs" / "ca.pem")


def test_gateway_expiry_and_replay_options():
    cfg = from_dict({"mesh": {"gateway_expiry": "2h"}, "local": {"replay_types": ["a-*"], "replay_max_events": 10}})
    assert cfg.mesh.gateway_expiry == 7200 and cfg.local.replay_types == ["a-*"]
    assert from_dict({"mesh": {"gateway_expiry": 0}}).mesh.gateway_expiry == 0
    assert from_dict({}).mesh.gateway_expiry == 1800


def test_warns_when_any_gateway_may_join():
    from op_tak.config import config_warnings

    assert any("allowed_gateways" in w for w in config_warnings(from_dict({})))
    closed = from_dict({"mesh": {"allowed_gateways": ["off1qabc"]}})
    assert config_warnings(closed) == []


def test_check_config_prints_the_warning(capsys):
    from op_tak import cli

    assert cli.main(["check-config"]) == 0
    assert "warning: mesh.allowed_gateways is empty" in capsys.readouterr().err


def test_bundled_examples_match_the_repository_copies(capsys):
    from op_tak import cli

    names = cli.example_names()
    assert names == sorted(p.stem for p in EXAMPLES.glob("*.toml"))
    for name in names:
        assert cli.example_text(name) == (EXAMPLES / f"{name}.toml").read_text(encoding="utf-8"), name
    assert cli.main(["example", "lab-loopback-a"]) == 0
    assert 'listen = "127.0.0.1:8087"' in capsys.readouterr().out
    assert cli.main(["example", "nope"]) == 2


def test_an_unreadable_file_is_a_config_error(tmp_path):
    from op_tak.config import load

    with pytest.raises(ConfigError, match="cannot read it"):
        load(tmp_path)  # a directory: open() fails with an OSError
