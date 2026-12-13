# Contoso Orders on AKS – SRE runbook

Upload this file to the SRE Agent knowledge base (**Build + setup** > **Context** > **Knowledge sources**).

## System

| Item | Value |
| --- | --- |
| Resource group | `rg-sre-aks` |
| Kubernetes namespace | `contoso` |
| Services | `frontend` (public gateway, 2 replicas), `catalog` (products, HPA 1–3), `orders` (SQL writes, 2 replicas, PDB), `redis` (cache only) |
| Runtime fault switches | ConfigMaps `catalog-faults` and `orders-faults` (mounted into pods; changes apply in about a minute) |
| Source code | `contoso-orders-aks` repository: `src/<service>/main.py`, `infra/resources.bicep`, `infra/k8s/*.yaml` |

Redis is a cache. If Redis is down, orders are still written to Azure SQL; never report a Redis outage as data loss without checking SQL.

## Where signals live

| Signal | Source | Useful queries |
| --- | --- | --- |
| Request rate, 5xx ratio, p95 per service | Managed Prometheus (Azure Monitor workspace, via Grafana) | `contoso:http_requests:rate5m`, `contoso:http_error_ratio:rate5m`, `contoso:http_request_duration_seconds:p95_5m` |
| Scrape health | Managed Prometheus | `up{namespace="contoso"}` |
| CPU throttling, restarts, HPA | Managed Prometheus | `contoso:container_cpu_throttled:ratio_rate5m`, `kube_pod_container_status_restarts_total`, `kube_horizontalpodautoscaler_status_current_replicas` |
| Pod state, events, logs | Log Analytics (Container Insights) | `KubePodInventory`, `KubeEvents`, `ContainerLogV2` |
| Who changed what | Log Analytics | `AKSAuditAdmin` (namespace `contoso`, verbs `patch`, `update`, `delete`) |
| Traces, dependencies, exceptions | Application Insights | `requests`, `dependencies`, `exceptions` by `cloud_RoleName` |
| SQL load, waits, Query Store | Log Analytics | `AzureDiagnostics` for the orders database |

## Triage order

1. Scope: which service, since when, and is the user-facing frontend affected?
2. Change: check `AKSAuditAdmin` for ConfigMap, deployment, service or HPA changes in `contoso` around the start time.
3. Signal: confirm the symptom in Prometheus or Application Insights before acting.
4. Root cause: correlate the change with the symptom; cite the code or manifest line.
5. Fix: prefer reverting the change. Propose the fix and wait for approval; do not scale or restart a healthy service.

## Alerts

| Alert | First checks | Likely causes | Safe fix |
| --- | --- | --- | --- |
| `prom-http-error-rate` | Which `app` breached `contoso:http_error_ratio:rate5m`? If frontend, check catalog/orders first. Check `catalog-faults` for `error-percent` and readiness. | Injected error rate, catalog not Ready, orders crashing | Revert the ConfigMap or the rollout |
| `prom-http-latency-p95` / `slow-requests` | Which dependency adds time (App Insights dependencies)? Check `latency-ms`, CPU throttling and SQL. | Slow catalog, CPU saturation, slow SQL query, retry storm | Remove the fault; fix the hot path before adding capacity |
| `prom-scrape-target-down` | Confirm the pods are Ready and serving traffic before restarting anything. Call `/metrics` on a pod. Check `metrics-fail` in `catalog-faults`. | Broken metrics exporter (observability only), or pods crashing | If pods are healthy, revert `metrics-fail`; do not restart or scale |
| `prom-container-restarts` / `pod-crashloop` | Last termination reason in `KubePodInventory`, container logs before the restart, recent `kubectl set env` or image changes. | OOMKilled (memory leak), bad env var, bad image | `kubectl rollout undo`; for OOM, fix the leak in `_price_cache` |
| `pod-oomkilled` | Memory trend versus the 256Mi limit; `memory-leak` flag. | Catalog memory leak | Short term: restart or raise limit. Real fix: the leak |
| `prom-cpu-throttling` | Throttled ratio per container, CPU limit in the deployment, `cpu-spike` flag. | 20m CPU cap, hot loop | Restore 100m request / 250m limit; remove the hot loop. Don't add nodes first |
| `prom-hpa-maxed` | HPA conditions, current versus max replicas, node capacity, CPU per pod. | `maxReplicas` lowered to 1, CPU spike | Restore `maxReplicas=3`; investigate the CPU source |
| `pods-not-running` | `KubeEvents` for `FailedScheduling` or image pull errors. | Huge CPU request, missing image tag | Restore resource requests; roll back the image |
| `sql-cpu` / `sql-workers` / `orders-dependency-errors` | Query Store top queries, blocking, pool wait errors, `catalog_dependency attempt=` logs. | Non-sargable report query, N+1, blocking transaction, pool exhaustion, retry storm | Fix the query, transaction or retry policy before scaling SQL or the pool |

## Known scenarios (lab)

`./scripts/scenario.sh <name> on|off` injects a fault; `./scripts/scenario.sh reset` restores everything.
Names: `latency`, `oom`, `cpu`, `readiness`, `crashloop`, `image-pull`, `pending`, `selector`, `redis-down`,
`error-rate`, `scrape-down`, `slow-query`, `sql-blocking`, `pool-exhaustion`, `retry-storm`,
`availability`, `hpa-cap`, `cpu-throttle`.

## Approvals

- Read-only investigation needs no approval.
- Any change to Kubernetes objects, Azure resources or code needs approval in Review mode.
- Code fixes go through a pull request to `main` in the `contoso-orders-aks` repository.
