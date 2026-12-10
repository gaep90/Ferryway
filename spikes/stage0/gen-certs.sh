#!/usr/bin/env bash
# Throwaway test PKI: private CA, proxy server cert, client certs node-a/node-b, rogue cert from another CA.
set -euo pipefail
OUT=${1:-$(dirname "$0")/.certs}; mkdir -p "$OUT"
docker run --rm -v "$(cd "$OUT" && pwd)":/o alpine:3.22 sh -c '
apk add -q openssl >/dev/null && cd /o
mk_ca() { openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -keyout $1.key -out $1.pem -days 30 -subj "/CN=$1" 2>/dev/null; }
mk_leaf() { # name ca ext
  openssl req -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -keyout $1.key -out $1.csr -subj "/CN=$1" 2>/dev/null
  printf "%s\n" "$3" > $1.ext
  openssl x509 -req -in $1.csr -CA $2.pem -CAkey $2.key -CAcreateserial -out $1.pem -days 30 -extfile $1.ext 2>/dev/null
  cat $1.pem $1.key > $1.bundle.pem; rm $1.csr $1.ext; }
mk_ca test-ca; mk_ca rogue-ca
mk_leaf fw-s0-proxy test-ca "subjectAltName=DNS:fw-s0-proxy
extendedKeyUsage=serverAuth"
mk_leaf node-a test-ca "extendedKeyUsage=clientAuth"
mk_leaf node-b test-ca "extendedKeyUsage=clientAuth"
mk_leaf node-x rogue-ca "extendedKeyUsage=clientAuth"
chmod 644 *; ls'
