#!/bin/sh
set -eu

TLS_DIR=/var/lib/postgresql/tls
mkdir -p "$TLS_DIR"
chown postgres:postgres "$TLS_DIR"
chmod 755 "$TLS_DIR"
if [ ! -s "$TLS_DIR/server.crt" ] || [ ! -s "$TLS_DIR/server.key" ]; then
  openssl req -new -x509 -days 3650 -nodes -text \
    -out "$TLS_DIR/server.crt" -keyout "$TLS_DIR/server.key" \
    -subj "/CN=postgres"
fi
chown postgres:postgres "$TLS_DIR/server.crt" "$TLS_DIR/server.key"
chmod 644 "$TLS_DIR/server.crt"
chmod 600 "$TLS_DIR/server.key"
exec docker-entrypoint.sh postgres \
  -c ssl=on \
  -c ssl_cert_file="$TLS_DIR/server.crt" \
  -c ssl_key_file="$TLS_DIR/server.key"
