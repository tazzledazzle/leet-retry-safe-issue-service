#!/usr/bin/env bash
# Self-signed certificate for LOCAL USE ONLY. Usage: scripts/dev_cert.sh [directory]
set -euo pipefail
DIR="${1:-certs}"
mkdir -p "$DIR"
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 30 \
  -subj "/CN=issuehub-dev" -addext "subjectAltName=DNS:localhost,DNS:adapter,DNS:service,IP:127.0.0.1" \
  -keyout "$DIR/tls.key" -out "$DIR/tls.crt" 2>/dev/null
# Readable by the non-root container users. Never do this with a real key.
chmod 644 "$DIR/tls.key" "$DIR/tls.crt"
echo "wrote $DIR/tls.crt and $DIR/tls.key"
