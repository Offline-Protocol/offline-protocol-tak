#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Throwaway PKI for the interop run: a CA, the TAK server's certificate, and
# client certificates for the gateway and the test clients. Generated fresh
# on every run; nothing here is a real key.
set -euo pipefail
out="${1:?usage: gen-certs.sh OUTDIR}"
mkdir -p "$out"
cd "$out"
days=2
openssl req -x509 -newkey rsa:2048 -nodes -keyout ca.key -out ca.crt -days "$days" \
  -subj "/CN=op-tak interop CA" -addext "basicConstraints=critical,CA:TRUE" \
  -addext "keyUsage=critical,keyCertSign,cRLSign" 2>/dev/null
leaf() {
  local name="$1" san="$2" eku="$3"
  openssl req -newkey rsa:2048 -nodes -keyout "$name.key" -out "$name.csr" -subj "/CN=$name" 2>/dev/null
  printf 'basicConstraints=CA:FALSE\nkeyUsage=digitalSignature,keyEncipherment\nextendedKeyUsage=%s\n%s\n' \
    "$eku" "$san" > "$name.ext"
  openssl x509 -req -in "$name.csr" -CA ca.crt -CAkey ca.key -CAcreateserial -out "$name.crt" \
    -days "$days" -sha256 -extfile "$name.ext" 2>/dev/null
  rm -f "$name.csr" "$name.ext"
}
leaf taky "subjectAltName=DNS:taky,DNS:localhost,IP:172.28.2.20,IP:127.0.0.1" serverAuth
leaf gw-b "" clientAuth
leaf tools "" clientAuth
chmod 644 ./*.crt ./*.key
echo "certificates in $out"
