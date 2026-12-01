#!/usr/bin/env bash
# Generate traffic through the frontend. Usage: DURATION=600 BAD_ORDERS=1 ./scripts/load.sh
set -uo pipefail

source "$(dirname "$0")/common.sh"
DURATION="${DURATION:-600}"
BAD_ORDERS="${BAD_ORDERS:-0}"

IP=$(kubectl -n "$NS" get service frontend -o jsonpath='{.status.loadBalancer.ingress[0].ip}')
[[ -n "$IP" ]] || { echo "frontend has no public IP yet - check 'kubectl -n $NS get svc frontend'"; exit 1; }
URL="http://$IP"

request() {
  local method="$1" path="$2" body="${3:-}"
  if [[ -n "$body" ]]; then
    code=$(curl -s -o /dev/null -w "%{http_code}" --max-time 30 -X "$method" \
      -H "Content-Type: application/json" -d "$body" "$URL$path")
  else
    code=$(curl -s -o /dev/null -w "%{http_code}" --max-time 30 -X "$method" "$URL$path")
  fi
  echo "$(date +%T) $code $method $path"
}

echo "Sending traffic to $URL for ${DURATION}s (BAD_ORDERS=$BAD_ORDERS)"
end=$((SECONDS + DURATION))
while (( SECONDS < end )); do
  request GET /api/products &
  request GET "/api/products/sku-00$((RANDOM % 4 + 1))" &
  request POST /api/orders '{"product_id":"sku-002","quantity":2}' &
  request GET /api/orders &
  if [[ "$BAD_ORDERS" == "1" ]]; then
    request POST /api/orders '{"product_id":"sku-999","quantity":1}' &
  fi
  wait
  sleep 1
done
