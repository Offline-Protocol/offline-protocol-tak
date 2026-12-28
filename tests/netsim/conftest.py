# SPDX-License-Identifier: AGPL-3.0-only
"""Network-namespace tests: real gateway processes over impaired links.

Linux only, as root (CI runs them with sudo on the GitHub runner):

    sudo -E env "PATH=$PATH" python -m pytest tests/netsim -v -s
"""

import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
sys.path.insert(0, str(Path(__file__).parent.parent))

from netlab import Lab  # noqa: E402

pytestmark = pytest.mark.netsim


def pytest_collection_modifyitems(config, items):
    if sys.platform != "linux" or os.geteuid() != 0:
        skip = pytest.mark.skip(reason="netsim tests need Linux and root (network namespaces)")
        for item in items:
            if "netsim" in str(item.fspath):
                item.add_marker(skip)


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    rep = outcome.get_result()
    setattr(item, f"rep_{rep.when}", rep)


@pytest.fixture
def make_lab(tmp_path, request):
    labs = []

    def make(sites: int = 2, segments=None) -> Lab:
        lab = Lab(tmp_path, sites, segments).build()
        labs.append(lab)
        return lab

    yield make
    failed = getattr(request.node, "rep_call", None) is None or request.node.rep_call.failed
    for lab in labs:
        logs = {i: g.log_text()[-6000:] for i, g in lab.gateways.items()}
        statuses = {i: lab.status_blocking(i) for i in lab.gateways} if failed else {}
        lab.teardown()
        if failed:
            for i, text in logs.items():
                print(f"\n===== gateway {i} log (tail)\n{text}")
                print(f"\n===== gateway {i} /status at failure\n{json.dumps(statuses.get(i), default=str)}")
