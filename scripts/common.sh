# Shared setup for the demo scripts: loads azd outputs and a private kubeconfig.
# macOS bash 3.2 can't `source <(...)`, so use eval.
eval "$(azd env get-values)"
NS=contoso
export KUBECONFIG="${TMPDIR:-/tmp}/sre-aks-demo.kubeconfig"
az aks get-credentials --subscription "$AZURE_SUBSCRIPTION_ID" -g "$RESOURCE_GROUP" -n "$AZURE_AKS_CLUSTER_NAME" \
  --file "$KUBECONFIG" --overwrite-existing -o none
