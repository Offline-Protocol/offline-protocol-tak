#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Build the standalone op-tak-gateway binary for this machine's architecture
# and pack it with the license, docs and examples.
#   packaging/build-binary.sh OUTDIR
set -euo pipefail
out="${1:?usage: build-binary.sh OUTDIR}"
root="$(cd "$(dirname "$0")/.." && pwd)"
version="$(python -c 'import tomllib;print(tomllib.load(open("'"$root"'/pyproject.toml","rb"))["project"]["version"])')"
arch="$(uname -m)"; case "$arch" in x86_64|amd64) arch=x86_64;; aarch64|arm64) arch=arm64;; esac
os="$(uname -s | tr '[:upper:]' '[:lower:]')"
work="$(mktemp -d)"
python -m pip install -q "$root" "pyinstaller==6.*"
python -m PyInstaller --onefile --name op-tak-gateway --clean --noconfirm \
  --distpath "$work/dist" --workpath "$work/build" --specpath "$work" \
  --collect-all offline_protocol_sdk --collect-submodules zeroconf --collect-submodules ifaddr \
  --collect-submodules op_tak --collect-data op_tak "$root/packaging/entry.py"
name="op-tak-gateway-$version-$os-$arch"
mkdir -p "$work/$name" "$out"
cp "$work/dist/op-tak-gateway" "$work/$name/"
cp "$root/LICENSE" "$root/README.md" "$root/CHANGELOG.md" "$work/$name/"
cp -r "$root/examples" "$root/deploy" "$work/$name/"
mkdir -p "$work/$name/docs"
find "$root/docs" -maxdepth 1 -name "*.md" ! -name RELEASE-CHECKLIST.md -exec cp {} "$work/$name/docs/" \;
tar -C "$work" -czf "$out/$name.tar.gz" "$name"
"$work/dist/op-tak-gateway" --version
echo "$out/$name.tar.gz"
rm -rf "$work"
