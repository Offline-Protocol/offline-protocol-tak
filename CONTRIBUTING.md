# Contributing

Thanks for helping. This file covers how to build, test and send changes.

## Set up

Python 3.11 or later on Linux or macOS.

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'
```

## Test

```bash
ruff check src tests
pytest tests/unit            # fast, no network
pytest tests/e2e             # real SDK engines on loopback, about a minute
op-tak-gateway selftest
```

The interop suite needs Docker and runs in CI (job `interop`). To run it
on a Linux host with Docker:

```bash
tests/interop/run.sh up
pip install pytest
pytest tests/interop
tests/interop/run.sh logs   # on failure
tests/interop/run.sh down
```

`run.sh up` generates throwaway certificates in `tests/interop/work`
(ignored by git), builds the images and starts two isolated TAK sites, a
taky server and two gateways.

## Rules for changes

- Every behaviour the README claims must be exercised by a test in CI, or
  be listed under "Not yet tested". Add the test with the change.
- New CoT test vectors go in `tests/vectors` and must be safe to publish:
  made-up callsigns, uids and places only.
- Never commit keys, certificates or tokens. Tests generate their own.
- Keep `docs/CONFIGURATION.md` in step with `src/op_tak/config.py`.
- Example configs live in `examples/configs` and are copied into
  `src/op_tak/examples` so they ship in the wheel and binary. Change both;
  a unit test fails when they differ.
- Changes to the service install steps go in `docs/INTEGRATION.md`, the
  comments in `deploy/systemd/op-tak-gateway.service` and
  `packaging/systemd-check.sh` (which CI runs) together.
- The mesh wire format (`src/op_tak/envelope.py`) is shared by every
  deployed gateway. Changes must stay readable by 0.1 gateways or use a new
  prefix or flag, and need a note in the changelog.
- Documentation: plain, practical English. Say what the reader can do and
  what the limits are.

## Pull requests

Branch from `main`, keep the change focused, and open a pull request.
CI (`ci` workflow: lint, unit on 3.11 to 3.13, e2e-sdk, interop, build)
must pass on a branch that is up to date with `main` before it is merged.

## License

Contributions are licensed under the GNU AGPL-3.0, like the rest of the
project. Because Offline Protocol also offers the project under a
commercial license, outside contributions may need a contributor license
agreement; this will be settled before the first outside contribution is
merged.
