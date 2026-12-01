#!/usr/bin/env bash
# Turn Kubernetes failure scenarios on/off. Usage: ./scripts/scenario.sh <scenario> <on|off>
set -euo pipefail

usage() {
  cat <<EOF
Usage: $0 <scenario> <on|off>
       $0 reset | status

Runtime faults (catalog-faults ConfigMap, picked up in ~1 min, no restart):
  latency      catalog adds 3s delay                      -> slow-requests
  oom          catalog leaks memory until OOMKilled        -> pod-oomkilled, pod-crashloop
  cpu          catalog burns CPU, HPA scales to max        -> slow-requests (throttling)
  readiness    catalog readiness probe fails, no endpoints -> failed-requests

Kubernetes object changes:
  crashloop    orders loses REDIS_HOST env, crash on start -> pod-crashloop, failed-requests
  image-pull   catalog image tag that doesn't exist        -> pod-crashloop (ImagePullBackOff), pods-not-running
  pending      orders requests 16 CPUs, can't schedule     -> pods-not-running, failed-requests
  selector     catalog Service selector points nowhere     -> failed-requests
  redis-down   redis scaled to 0 replicas                  -> failed-requests
EOF
  exit 1
}

[[ $# -ge 1 ]] || usage
SCENARIO="$1"
STATE="${2:-}"
[[ "$SCENARIO" == "reset" || "$SCENARIO" == "status" || "$STATE" == "on" || "$STATE" == "off" ]] || usage

source "$(dirname "$0")/common.sh"

on() { [[ "$STATE" == "on" ]]; }
pick() { if on; then echo "$1"; else echo "$2"; fi; }

set_fault() {
  kubectl -n "$NS" patch configmap catalog-faults --type merge -p "{\"data\":{\"$1\":\"$2\"}}"
}

case "$SCENARIO" in
  latency)    set_fault latency-ms "$(pick 3000 0)" ;;
  oom)        set_fault memory-leak "$(pick true false)" ;;
  cpu)        set_fault cpu-spike "$(pick true false)" ;;
  readiness)  set_fault readiness-fail "$(pick true false)" ;;
  crashloop)
    if on; then
      kubectl -n "$NS" set env deployment/orders REDIS_HOST-
    else
      kubectl -n "$NS" set env deployment/orders REDIS_HOST=redis
    fi ;;
  image-pull)
    kubectl -n "$NS" set image deployment/catalog \
      catalog="$(pick "${SERVICE_CATALOG_IMAGE_NAME%:*}:does-not-exist" "$SERVICE_CATALOG_IMAGE_NAME")" ;;
  pending)
    kubectl -n "$NS" set resources deployment/orders -c orders \
      --requests="cpu=$(pick 16 100m)" --limits="cpu=$(pick 16 250m)" ;;
  selector)
    kubectl -n "$NS" patch service catalog --type merge \
      -p "{\"spec\":{\"selector\":{\"app\":\"$(pick catalog-v2 catalog)\"}}}" ;;
  redis-down) kubectl -n "$NS" scale deployment/redis --replicas="$(pick 0 1)" ;;
  reset)
    kubectl -n "$NS" patch configmap catalog-faults --type merge \
      -p '{"data":{"latency-ms":"0","memory-leak":"false","cpu-spike":"false","readiness-fail":"false"}}'
    kubectl -n "$NS" set env deployment/orders REDIS_HOST=redis
    kubectl -n "$NS" set resources deployment/orders -c orders --requests=cpu=100m --limits=cpu=250m
    kubectl -n "$NS" set image deployment/catalog catalog="$SERVICE_CATALOG_IMAGE_NAME"
    kubectl -n "$NS" patch service catalog --type merge -p '{"spec":{"selector":{"app":"catalog"}}}'
    kubectl -n "$NS" scale deployment/redis --replicas=1
    # Restart catalog so a leaked-memory process doesn't linger.
    kubectl -n "$NS" rollout restart deployment/catalog
    ;;
  status) ;;
  *) usage ;;
esac

echo
kubectl -n "$NS" get pods -o wide
kubectl -n "$NS" get configmap catalog-faults -o jsonpath='{.data}'; echo
