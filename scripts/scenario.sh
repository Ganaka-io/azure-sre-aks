#!/usr/bin/env bash
# Turn Kubernetes failure scenarios on/off. Usage: ./scripts/scenario.sh <scenario> <on|off>
set -euo pipefail

usage() {
  cat <<EOF
Usage: $0 <scenario> <on|off>
       $0 reset | status

Runtime faults (catalog-faults ConfigMap, picked up in ~1 min, no restart):
  latency      catalog adds 3s delay                      -> slow-requests, prom-http-latency-p95
  oom          catalog leaks memory until OOMKilled        -> pod-oomkilled, pod-crashloop, prom-container-restarts
  cpu          catalog burns CPU, HPA scales to max        -> slow-requests, prom-hpa-maxed
  readiness    catalog readiness probe fails, no endpoints -> failed-requests, prom-http-error-rate
  error-rate   catalog fails 30% of product requests (500) -> prom-http-error-rate
  scrape-down  catalog /metrics returns 503, app healthy   -> prom-scrape-target-down

Kubernetes object changes:
  crashloop    orders loses REDIS_HOST env, crash on start -> pod-crashloop, prom-container-restarts, prom-scrape-target-down
  image-pull   catalog image tag that doesn't exist        -> pod-crashloop (ImagePullBackOff), pods-not-running
  pending      orders requests 16 CPUs, can't schedule     -> pods-not-running, failed-requests
  selector     catalog Service selector points nowhere     -> failed-requests
  redis-down   redis scaled to 0 replicas                  -> cache errors, SQL fallback

SQL / application faults (orders-faults ConfigMap, ~1 min propagation):
  slow-query       non-sargable report and N+1 SQL lookups
  sql-blocking     report holds inventory lock for 6s, blocks checkout
  pool-exhaustion  reads hold pooled connections for 5s
  retry-storm      250ms catalog timeout, 4 attempts, 800ms dependency

Infrastructure recommendation scenarios:
  availability     one orders replica, no PDB or placement constraints
  hpa-cap          catalog CPU load with HPA capped at 1 replica  -> prom-hpa-maxed
  cpu-throttle     catalog CPU load with a 20m CPU limit          -> prom-cpu-throttling

Prometheus alerts need traffic for HTTP rates: run ./scripts/load.sh alongside.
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

set_order_fault() {
  kubectl -n "$NS" patch configmap orders-faults --type merge -p "{\"data\":{\"$1\":\"$2\"}}"
}

restore_availability() {
  kubectl -n "$NS" patch deployment orders --type merge -p \
    '{"spec":{"replicas":2,"template":{"spec":{"topologySpreadConstraints":[{"maxSkew":1,"topologyKey":"kubernetes.io/hostname","whenUnsatisfiable":"ScheduleAnyway","labelSelector":{"matchLabels":{"app":"orders"}}}]}}}}'
  kubectl -n "$NS" create pdb orders --selector=app=orders --min-available=1 --dry-run=client -o yaml \
    | kubectl -n "$NS" apply -f -
}

case "$SCENARIO" in
  slow-query|sql-blocking|pool-exhaustion)
    set_order_fault "$SCENARIO" "$(pick true false)" ;;
  retry-storm)
    set_order_fault retry-storm "$(pick true false)"
    set_fault latency-ms "$(pick 800 0)" ;;
  availability)
    if on; then
      kubectl -n "$NS" delete pdb orders --ignore-not-found
      kubectl -n "$NS" patch deployment orders --type merge -p \
        '{"spec":{"replicas":1,"template":{"spec":{"topologySpreadConstraints":[]}}}}'
    else
      restore_availability
    fi ;;
  hpa-cap)
    kubectl -n "$NS" patch hpa catalog --type merge -p "{\"spec\":{\"maxReplicas\":$(pick 1 3)}}"
    set_fault cpu-spike "$(pick true false)" ;;
  cpu-throttle)
    kubectl -n "$NS" set resources deployment/catalog -c catalog \
      --requests="cpu=$(pick 20m 100m)" --limits="cpu=$(pick 20m 250m)"
    set_fault cpu-spike "$(pick true false)" ;;
  latency)    set_fault latency-ms "$(pick 3000 0)" ;;
  oom)        set_fault memory-leak "$(pick true false)" ;;
  cpu)        set_fault cpu-spike "$(pick true false)" ;;
  readiness)  set_fault readiness-fail "$(pick true false)" ;;
  error-rate) set_fault error-percent "$(pick 30 0)" ;;
  scrape-down) set_fault metrics-fail "$(pick true false)" ;;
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
      -p '{"data":{"latency-ms":"0","memory-leak":"false","cpu-spike":"false","readiness-fail":"false","error-percent":"0","metrics-fail":"false"}}'
    kubectl -n "$NS" set env deployment/orders REDIS_HOST=redis
    kubectl -n "$NS" set resources deployment/orders -c orders --requests=cpu=100m --limits=cpu=250m
    kubectl -n "$NS" set image deployment/catalog catalog="$SERVICE_CATALOG_IMAGE_NAME"
    kubectl -n "$NS" patch service catalog --type merge -p '{"spec":{"selector":{"app":"catalog"}}}'
    kubectl -n "$NS" scale deployment/redis --replicas=1
    kubectl -n "$NS" patch configmap orders-faults --type merge \
      -p '{"data":{"slow-query":"false","sql-blocking":"false","pool-exhaustion":"false","retry-storm":"false"}}'
    kubectl -n "$NS" patch hpa catalog --type merge -p '{"spec":{"maxReplicas":3}}'
    kubectl -n "$NS" set resources deployment/catalog -c catalog --requests=cpu=100m --limits=cpu=250m
    restore_availability
    # Restart catalog so a leaked-memory process doesn't linger.
    kubectl -n "$NS" rollout restart deployment/catalog
    ;;
  status) ;;
  *) usage ;;
esac

echo
kubectl -n "$NS" get pods -o wide
kubectl -n "$NS" get configmap catalog-faults -o jsonpath='{.data}'; echo
kubectl -n "$NS" get configmap orders-faults -o jsonpath='{.data}'; echo
kubectl -n "$NS" get hpa,pdb
