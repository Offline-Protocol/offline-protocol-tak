#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Runs the README quickstart step by step against an installed gateway and
# fails unless the position and the chat sent into side A come out of side B.
#   packaging/quickstart-check.sh /path/to/op-tak-gateway [/path/to/examples/configs]
# Without a configs directory it writes them with `op-tak-gateway example`,
# as a user who has only the wheel does.
set -euo pipefail
gw="$1"
configs="${2:-}"
work="$(mktemp -d)"
pids=()
cleanup() {
  for p in "${pids[@]}"; do kill "$p" 2>/dev/null || true; done
  wait 2>/dev/null || true
  echo "--- side A log"; tail -n 20 "$work/a.log" || true
  echo "--- side B log"; tail -n 20 "$work/b.log" || true
  rm -rf "$work"
}
trap cleanup EXIT
if [ -n "$configs" ]; then
  cp "$configs"/lab-loopback-a.toml "$configs"/lab-loopback-b.toml "$work/"
else
  "$gw" example lab-loopback-a > "$work/lab-loopback-a.toml"
  "$gw" example lab-loopback-b > "$work/lab-loopback-b.toml"
fi
cd "$work"

"$gw" run -c lab-loopback-a.toml > a.log 2>&1 & pids+=($!)
"$gw" run -c lab-loopback-b.toml > b.log 2>&1 & pids+=($!)

linked=""
for _ in $(seq 1 60); do
  if curl -fsS http://127.0.0.1:8088/status 2>/dev/null | grep -q '"proved": true'; then linked=1; break; fi
  sleep 1
done
[ -n "$linked" ] || { echo "side A never saw side B over the mesh"; exit 1; }
curl -fsS http://127.0.0.1:8098/health

"$gw" watch --to 127.0.0.1:8097 > watch.log 2>&1 & pids+=($!)
sleep 1
"$gw" send --to 127.0.0.1:8087 --callsign QS-1 --uid QUICKSTART-1
"$gw" send --to 127.0.0.1:8087 --chat "hello from side A"

for _ in $(seq 1 30); do
  if grep -q 'uid=QUICKSTART-1' watch.log && grep -q 'text="hello from side A"' watch.log; then
    cat watch.log
    echo "quickstart OK"
    exit 0
  fi
  sleep 1
done
cat watch.log
echo "side B did not receive the quickstart events"
exit 1
