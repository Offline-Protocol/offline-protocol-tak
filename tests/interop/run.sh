#!/usr/bin/env bash
# Bring the interop stack up or down (CI runs this; it needs Docker).
#   tests/interop/run.sh up      build images, generate certs, start everything
#   tests/interop/run.sh logs    print every container's log and the gateways' status
#   tests/interop/run.sh down    stop and remove everything, including work/
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
root="$(cd "$here/../.." && pwd)"
dc=(docker compose -f "$here/compose.yml" -p optak-iop)
case "${1:-}" in
  up)
    rm -rf "$here/work" && mkdir -p "$here/work/out" && chmod 777 "$here/work/out"
    "$here/gen-certs.sh" "$here/work/certs"
    docker build -q -f "$root/docker/Dockerfile" -t optak-gateway:test "$root"
    docker build -q -f "$here/Dockerfile.tools" -t optak-tools:test "$here"
    docker build -q -f "$here/Dockerfile.taky" -t optak-taky:test "$here"
    export GW_A_KEY="$(openssl rand -hex 32)" GW_B_KEY="$(openssl rand -hex 32)"
    "${dc[@]}" up -d taky tools-a tools-b
    # Linux bridges snoop IGMP by default and, with no querier on an isolated
    # network, can stop forwarding multicast. A real Wi-Fi LAN floods it.
    for br in br-optak-a br-optak-b br-optak-m; do
      if [ -e "/sys/class/net/$br/bridge/multicast_snooping" ]; then
        echo 0 | sudo tee "/sys/class/net/$br/bridge/multicast_snooping" >/dev/null || true
      fi
    done
    "${dc[@]}" up -d gw-a gw-b
    "${dc[@]}" ps
    ;;
  logs)
    for s in gw-a gw-b taky; do echo "=== $s"; "${dc[@]}" logs --no-color "$s" | tail -200; done
    for pair in "tools-a 172.28.1.10" "tools-b 172.28.2.10"; do
      set -- $pair
      echo "=== status via $1"
      "${dc[@]}" exec -T "$1" python -c "import urllib.request;print(urllib.request.urlopen('http://$2:8088/status',timeout=5).read().decode())" || true
    done
    ls -la "$here/work/out" || true
    for f in "$here"/work/out/*.jsonl; do echo "=== $f"; tail -n 30 "$f"; done 2>/dev/null || true
    ;;
  down)
    "${dc[@]}" down -v --remove-orphans || true
    rm -rf "$here/work"
    ;;
  *) echo "usage: $0 up|logs|down" >&2; exit 2 ;;
esac
