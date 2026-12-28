#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Runs the service install from docs/INTEGRATION.md ("Run it as a service")
# on a real systemd host, then checks that the service runs as op-tak, can
# read its configuration, keeps its mesh address across a restart, and
# answers /health. Used by CI on throwaway runners only: it creates a user
# and writes to /etc and /usr/local/bin.
#   packaging/systemd-check.sh /path/to/op-tak-gateway /path/to/unpacked-release-dir
set -euo pipefail
bin="$1"
release="$2"
cd "$release"
cp "$bin" ./op-tak-gateway 2>/dev/null || true
cp examples/configs/minimal.toml gateway.toml
cp deploy/systemd/op-tak-gateway.service .

# --- the documented steps, verbatim -----------------------------------------
sudo useradd --system --home /var/lib/op-tak --create-home op-tak
sudo install -m 0755 op-tak-gateway /usr/local/bin/
sudo install -d -m 0750 -g op-tak /etc/op-tak
sudo install -m 0640 -g op-tak gateway.toml /etc/op-tak/
sudo install -m 0600 /dev/null /etc/op-tak/store-key.env
echo "OP_TAK_STORE_KEY=$(op-tak-gateway keygen)" | sudo tee /etc/op-tak/store-key.env >/dev/null
sudo cp op-tak-gateway.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now op-tak-gateway
# --- end of the documented steps --------------------------------------------

fail() {
  echo "$1"
  sudo systemctl status op-tak-gateway --no-pager || true
  sudo journalctl -u op-tak-gateway --no-pager -n 60 || true
  exit 1
}

wait_healthy() {
  for _ in $(seq 1 60); do
    if curl -fsS http://127.0.0.1:8088/health >/dev/null 2>&1; then return 0; fi
    sleep 1
  done
  fail "the service never answered /health"
}

address() {
  curl -fsS http://127.0.0.1:8088/status | python3 -c 'import json,sys;print(json.load(sys.stdin)["mesh"]["address"])'
}

wait_healthy
[ "$(systemctl show -p User --value op-tak-gateway)" = "op-tak" ] || fail "the unit does not run as op-tak"
pid="$(systemctl show -p MainPID --value op-tak-gateway)"
[ "$(ps -o user= -p "$pid" | tr -d ' ')" = "op-tak" ] || fail "the main process is not op-tak"
sudo -u op-tak test -r /etc/op-tak/gateway.toml || fail "op-tak cannot read /etc/op-tak/gateway.toml"
sudo -u op-tak test ! -r /etc/op-tak/store-key.env || fail "op-tak can read the store key file"
sudo test ! -e /var/lib/op-tak/store.key || fail "a store key file was created although OP_TAK_STORE_KEY is set"
first="$(address)"
case "$first" in off1*) ;; *) fail "no mesh address in /status: $first" ;; esac
sudo systemctl restart op-tak-gateway
wait_healthy
second="$(address)"
[ "$first" = "$second" ] || fail "the mesh address changed across a restart: $first then $second"
sudo journalctl -u op-tak-gateway --no-pager | grep -q "mesh.allowed_gateways is empty" \
  || fail "the startup warning about mesh.allowed_gateways is missing"
echo "systemd install OK: running as op-tak, address $first kept across a restart"
