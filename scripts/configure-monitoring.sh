#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
source scripts/common.sh

# The metrics add-on owns this CRD; provisioning can finish before it is registered.
for ((attempt = 1; attempt <= 60; attempt++)); do
  crd=$(kubectl get crd podmonitors.azmonitoring.coreos.com --ignore-not-found -o name)
  if [[ -n "$crd" ]]; then
    break
  fi
  if ((attempt == 60)); then
    echo "Azure PodMonitor CRD was not installed within 5 minutes. Check the AKS metrics add-on." >&2
    exit 1
  fi
  sleep 5
done
kubectl wait --for=condition=Established --timeout=60s crd/podmonitors.azmonitoring.coreos.com
kubectl apply -f infra/k8s/ama-metrics-settings-configmap.yaml
