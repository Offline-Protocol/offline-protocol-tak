#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Follows the README quickstart and install table from a published GitHub
# Release, as a new user would: download with gh, check SHA256SUMS, install
# the wheel in a fresh venv (and unpack the binary for this machine, on
# Linux), run selftest, then the quickstart steps (packaging/quickstart-check.sh).
#   packaging/release-quickstart.sh v0.1.2 [owner/repo]
# Needs gh signed in with read access to the repository.
set -euo pipefail
tag="$1"
repo="${2:-Offline-Protocol/offline-protocol-tak}"
version="${tag#v}"
here="$(cd "$(dirname "$0")" && pwd)"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
cd "$work"

echo "--- download and check $tag"
gh release download "$tag" -R "$repo" -p '*.whl' -p 'SHA256SUMS'
sha256sum -c SHA256SUMS --ignore-missing 2>/dev/null || shasum -a 256 -c SHA256SUMS --ignore-missing
wheel="offline_protocol_tak-${version}-py3-none-any.whl"
test -f "$wheel" || { echo "the README names $wheel but the release has: $(ls)"; exit 1; }

echo "--- wheel: install in a fresh venv, selftest, quickstart"
python3 -m venv "$work/venv"
"$work/venv/bin/pip" install -q "$wheel"
"$work/venv/bin/op-tak-gateway" --version | grep -q "$version"
"$work/venv/bin/op-tak-gateway" selftest
"$here/quickstart-check.sh" "$work/venv/bin/op-tak-gateway"

if [ "$(uname -s)" = Linux ]; then
  case "$(uname -m)" in
    x86_64) arch=x86_64 ;;
    aarch64|arm64) arch=arm64 ;;
    *) echo "no binary for $(uname -m)"; exit 0 ;;
  esac
  echo "--- binary for $arch: unpack, selftest, quickstart"
  gh release download "$tag" -R "$repo" -p "op-tak-gateway-*-linux-${arch}.tar.gz"
  sha256sum -c SHA256SUMS --ignore-missing
  mkdir unpack && tar -C unpack -xzf op-tak-gateway-*-linux-"${arch}".tar.gz
  bin="$(cd "$(dirname unpack/*/op-tak-gateway)" && pwd)/op-tak-gateway"
  "$bin" --version | grep -q "$version"
  "$bin" selftest
  "$here/quickstart-check.sh" "$bin"
fi
echo "release quickstart OK for $tag on $(uname -s) $(uname -m)"
