#!/usr/bin/env bash
# Starts a throwaway Redis Cluster on 127.0.0.1:7000-7005 for local testing, shaped like
# production: three masters, one replica each. Data is not persisted.
#   scripts/dev-cluster.sh start | stop
set -euo pipefail
BASE=${DEV_CLUSTER_DIR:-/tmp/dev-cluster}
PORTS="7000 7001 7002 7003 7004 7005"
case "${1:-start}" in
  start)
    for p in $PORTS; do
      mkdir -p "$BASE/$p"
      (cd "$BASE/$p" && redis-server --port "$p" --bind 127.0.0.1 --cluster-enabled yes \
        --cluster-config-file nodes.conf --cluster-node-timeout 15000 \
        --cluster-require-full-coverage no --save "" --appendonly no \
        --daemonize yes --pidfile "$BASE/$p/redis.pid" --logfile "$BASE/$p/redis.log")
    done
    sleep 1
    if ! redis-cli -p 7000 cluster info | grep -q cluster_state:ok; then
      redis-cli --cluster create $(for p in $PORTS; do printf '127.0.0.1:%s ' "$p"; done) \
        --cluster-replicas 1 --cluster-yes > /dev/null
    fi
    echo "cluster up: REDIS_CLUSTER_NODES=$(for p in $PORTS; do printf '127.0.0.1:%s,' "$p"; done | sed 's/,$//')"
    ;;
  stop)
    for p in $PORTS; do redis-cli -p "$p" shutdown nosave 2>/dev/null || true; done
    rm -rf "$BASE"
    ;;
esac
