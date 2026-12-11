#!/usr/bin/env bash
# Run after azd provision, before azd deploy. Only the operator rule is temporary.
set -euo pipefail

[[ $# == 1 ]] || { echo "Usage: $0 <operator-public-ipv4>"; exit 1; }
PYTHON="${PYTHON:-python3}"
"$PYTHON" -c 'import ipaddress, sys; ipaddress.IPv4Address(sys.argv[1])' "$1"
OPERATOR_IP="$1"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
source "$ROOT/scripts/common.sh"
export SQL_SERVER SQL_DATABASE

OUTBOUND_IDS=$(az aks show --subscription "$AZURE_SUBSCRIPTION_ID" -g "$RESOURCE_GROUP" \
  -n "$AZURE_AKS_CLUSTER_NAME" --query 'networkProfile.loadBalancerProfile.effectiveOutboundIPs[].id' -o tsv)
[[ -n "$OUTBOUND_IDS" ]] || { echo "No load-balancer egress IPs found; configure SQL network access explicitly."; exit 1; }
i=0
while IFS= read -r id; do
  ip=$(az network public-ip show --ids "$id" --query ipAddress -o tsv)
  [[ -n "$ip" ]] || { echo "AKS outbound IP is not allocated."; exit 1; }
  az sql server firewall-rule create --subscription "$AZURE_SUBSCRIPTION_ID" -g "$RESOURCE_GROUP" \
    -s "$SQL_SERVER_NAME" -n "aks-egress-$i" --start-ip-address "$ip" --end-ip-address "$ip" -o none
  i=$((i + 1))
done <<< "$OUTBOUND_IDS"

RULE="schema-operator-$$"
cleanup() {
  az sql server firewall-rule delete --subscription "$AZURE_SUBSCRIPTION_ID" -g "$RESOURCE_GROUP" \
    -s "$SQL_SERVER_NAME" -n "$RULE" -o none
}
trap cleanup EXIT
az sql server firewall-rule create --subscription "$AZURE_SUBSCRIPTION_ID" -g "$RESOURCE_GROUP" \
  -s "$SQL_SERVER_NAME" -n "$RULE" --start-ip-address "$OPERATOR_IP" --end-ip-address "$OPERATOR_IP" -o none

# Bootstrap uses the logged-in Entra administrator, not the pod identity.
unset AZURE_CLIENT_ID AZURE_TENANT_ID AZURE_FEDERATED_TOKEN_FILE AZURE_CLIENT_SECRET
"$PYTHON" "$ROOT/src/orders/database.py" --client-id "$ORDERS_IDENTITY_CLIENT_ID" --seed "${SEED_ORDERS:-20000}"
