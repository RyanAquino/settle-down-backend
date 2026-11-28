#!/usr/bin/env bash
# Turn on AOF in a running Redis container and wait until it is on.
#
# CI's Redis is a GitHub Actions service container, which cannot take a
# command, so it starts without AOF; WAITAOF, and so every scan upload, needs
# it. CONFIG SET starts an AOF rewrite, and WAITAOF works once that is done.
#
# Usage: scripts/turn-on-redis-aof.sh <container>
set -euo pipefail

container="${1:?usage: $0 <container>}"

docker exec "$container" redis-cli CONFIG SET appendonly yes
for _ in $(seq 1 30); do
  persistence="$(docker exec "$container" redis-cli INFO persistence)"
  if grep -q '^aof_enabled:1' <<<"$persistence" \
    && grep -q '^aof_rewrite_in_progress:0' <<<"$persistence" \
    && grep -q '^aof_rewrite_scheduled:0' <<<"$persistence" \
    && grep -q '^aof_last_bgrewrite_status:ok' <<<"$persistence"; then
    exit 0
  fi
  sleep 1
done
echo "Redis did not finish turning AOF on" >&2
exit 1
