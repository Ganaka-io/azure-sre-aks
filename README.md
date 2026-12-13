# Azure SRE Agent Demo – Contoso Orders on AKS

Three Python (FastAPI) microservices running on AKS, with **Azure SQL as the order system of record** and Redis as a short-lived read cache. Reversible application, database and infrastructure scenarios give [Azure SRE Agent](https://learn.microsoft.com/azure/sre-agent/overview) evidence to investigate.

**Demo environments only.** Faults default to off. This is intentionally not a production reference architecture. No SQL passwords are deployed; orders uses AKS Workload Identity and Microsoft Entra authentication.

## Architecture

```mermaid
flowchart LR
    U[Users / load.sh] -->|LoadBalancer| F[frontend x2]
    F --> C[catalog<br/>HPA 1-3]
    F --> O[orders x2]
    O --> C
    O --> R[(Redis cache)]
    O --> SQL[(Azure SQL Orders + Inventory)]
    SQL -- Query Store diagnostics --> LA
    CM[[ConfigMap<br/>catalog-faults]] -.mounted.-> C
    OM[[ConfigMap<br/>orders-faults]] -.mounted.-> O
    F & C & O -- OpenTelemetry --> AI[Application Insights]
    AKS[AKS Container Insights<br/>+ audit logs] --> LA[Log Analytics]
    F & C & O -- /metrics via Azure PodMonitor --> AMA[AMA metrics]
    AKS -- Node and Kubernetes metrics --> AMA
    AMA --> AMW[Azure Monitor workspace]
    AMW --> G[Azure Managed Grafana]
    AMW -- recording + alert rules --> ALERTS
    AI --> LA
    ALERTS[Azure Monitor alerts] --> SRE[Azure SRE Agent]
```

| Service | What it does | Used for |
| --- | --- | --- |
| `frontend` | Web page and `/api/*` gateway. Public `LoadBalancer` service with 2 replicas. | Entry point; turns upstream failures into 502s |
| `catalog` | Product list. Reads runtime faults from the `catalog-faults` ConfigMap. HPA scales it from 1 to 3 pods. | Latency, OOM, CPU and readiness scenarios |
| `orders` | Atomically updates reserved inventory and saves orders in SQL. Two replicas, hostname spread and PDB; retains `Recreate` for rollout incidents. | SQL scans, N+1, locks, pool exhaustion, retries and Kubernetes incidents |
| `redis` | Stock `redis:7-alpine`; 5-second recent-order cache | Cache outage with SQL fallback, not lost orders |

**Azure resources:**
- AKS (Free tier, Azure CNI Overlay, Azure Linux nodes)
- ACR
- Log Analytics, with Container Insights and the `kube-audit-admin` audit logs
- Application Insights
- Azure Monitor workspace for managed Prometheus, with an AKS metrics add-on, DCE/DCR and cluster association
- Azure Managed Grafana (Standard X1), linked to the metrics workspace with managed-identity Monitoring Data Reader access; the azd principal receives Grafana Admin
- Azure SQL logical server and S0 database (10 DTUs, 2 GiB), Query Store and SQL diagnostics
- User-assigned managed identity with a federated credential for the orders service account
- Eight Azure Monitor alert rules, plus Prometheus recording and alert rules (below):

| Alert | Type | Signal |
| --- | --- | --- |
| `failed-requests` | App Insights metric | More than 10 failed requests in 5 minutes |
| `slow-requests` | App Insights metric | Average request duration above 2 seconds |
| `pods-not-running` | AKS metric | `kube_pod_status_phase` is Pending or Failed in `contoso` |
| `pod-crashloop` | Log query | `CrashLoopBackOff`, `ImagePullBackOff`, `ErrImagePull` |
| `pod-oomkilled` | Log query | Container last terminated with `OOMKilled` |
| `sql-cpu` | SQL metric | Average CPU above 80% in 5 minutes |
| `sql-workers` | SQL metric | Average worker utilization above 80% in 5 minutes |
| `orders-dependency-errors` | Log query | More than 10 SQL failures or catalog retry log entries in 10 minutes |

Two Prometheus rule groups run in the Azure Monitor workspace, scoped to the cluster. `prom-contoso-recording-*` records per-service SLIs: `contoso:http_requests:rate5m`, `contoso:http_errors:rate5m`, `contoso:http_error_ratio:rate5m`, `contoso:http_request_duration_seconds:p95_5m` and per-container `contoso:container_cpu_throttled:ratio_rate5m`. `prom-contoso-alerts-*` fires Azure Monitor alerts (Sev1/Sev2, auto-resolving after 10 minutes) that the SRE Agent picks up like any other alert:

| Prometheus alert | Sev | Fires when |
| --- | --- | --- |
| `prom-http-error-rate` | 1 | A service's 5xx ratio is above 5% for 3 minutes, with more than 0.1 req/s |
| `prom-http-latency-p95` | 2 | A service's p95 latency is above 2 seconds for 5 minutes |
| `prom-scrape-target-down` | 2 | A PodMonitor target in `contoso` has `up == 0` for 5 minutes |
| `prom-container-restarts` | 2 | A container restarted more than twice in 15 minutes |
| `prom-cpu-throttling` | 2 | More than 25% of a container's CFS periods are throttled for 10 minutes |
| `prom-hpa-maxed` | 2 | An HPA has run at `maxReplicas` for 10 minutes |

## What you need

- An Azure subscription where you are **Owner**, or **Contributor** plus **User Access Administrator**. The template creates role assignments.
- `azd`, `az`, `kubectl` and Git. The project must be in a Git repository with at least one commit.
- Python 3.10+ and [Microsoft ODBC Driver 18](https://learn.microsoft.com/sql/connect/odbc/download-odbc-driver-for-sql-server) on the operator's machine for SQL initialization. The orders image includes the driver.
- The images are built in ACR (`remoteBuild: true`), so you don't need Docker running. If your subscription doesn't allow ACR Tasks, start Docker Desktop and remove the `docker: remoteBuild: true` lines from [azure.yaml](azure.yaml).
- Optional: a GitHub repo containing this code, so the agent can link incidents to commits.

## 1. Deploy

```bash
cd azure-sre-aks
azd auth login
az login                    # SQL bootstrap uses Azure CLI authentication
azd env new sre-aks          # new environment, separate from the App Service demo
azd provision               # provisions AKS, Azure SQL and monitoring
python3 -m venv .venv
.venv/bin/python -m pip install -r src/orders/requirements.txt
chmod +x scripts/init-db.sh
PYTHON=.venv/bin/python ./scripts/init-db.sh <your-public-ipv4>
azd deploy                  # builds images and applies manifests
```

The region must support Azure Managed Grafana and Azure Monitor workspaces. Register `Microsoft.Monitor`, `Microsoft.Insights`, `Microsoft.AlertsManagement`, `Microsoft.Dashboard` and `Microsoft.ContainerService` if they are not already registered. Grafana has a standing cost even without traffic; managed Prometheus is billed for ingestion/query usage.

`init-db.sh` runs `pyodbc` locally, so the operator machine needs [Microsoft ODBC Driver 18 for SQL Server](https://learn.microsoft.com/sql/connect/odbc/download-odbc-driver-for-sql-server) (macOS: `brew tap microsoft/mssql-release && HOMEBREW_ACCEPT_EULA=Y brew install msodbcsql18`).

Provision, initialize, then deploy on the **first deployment or upgrade from the Redis-only demo**. The azd principal is the SQL Entra administrator. Run initialization as that principal after signing in with `az login`. AKS egress IPs are allowlisted; the operator's temporary firewall rule is removed even if initialization fails. There is no `AllowAllWindowsAzureIps` rule. If firewall propagation delays initialization, rerun it. Rerun after changing AKS outbound IPs.

Initialization creates schema/indexes, enables Query Store, grants the workload identity only `SELECT`/`INSERT` on Orders and `SELECT`/`UPDATE` on Inventory, and seeds **20,000 synthetic orders**. It is repeatable and does not delete orders. Set `SEED_ORDERS=0` to skip seeding or up to `100000` for a larger query workload. There is no automatic migration of historical Redis-only orders: export/migrate them separately if needed. Redis now contains only disposable cached reads; cache invalidation failures can leave reads stale for up to 5 seconds.

After initialization, `azd up` can be used for subsequent deployments. If a redeployment resets the fault ConfigMaps, re-enable the scenario after rollout. Schema changes require rerunning initialization before deploying code that depends on them.

Image tags for all three services use the full Git commit ID. The azd hooks set `IMAGE_TAG` before `azd up`, `azd package`, or `azd deploy`; commit any changes under `src/catalog`, `src/orders`, and `src/frontend` before building. Redis uses its existing upstream image tag. Rebuilding the same commit reuses the same tag, so dependency or base-image changes can replace its contents without changing the tag.

Check that everything is running and send baseline traffic for about 10 minutes:

```bash
chmod +x scripts/*.sh
./scripts/scenario.sh status
DURATION=600 ./scripts/load.sh
```

The frontend address is shown at the end of deployment. You can also find it with `kubectl -n contoso get svc frontend`. Orders readiness checks SQL/schema access; liveness does not depend on SQL or Redis.

The scripts write a private kubeconfig to `$TMPDIR/sre-aks-demo.kubeconfig`, so they don't change your default kube context. To run `kubectl` yourself:

```bash
export KUBECONFIG=$TMPDIR/sre-aks-demo.kubeconfig
```

### Prometheus metrics and Grafana

All three FastAPI services expose `/metrics` on their existing port 8000. Azure `azmonitoring.coreos.com/v1` PodMonitors select each service's pods in `contoso`, scrape the named `http` port every 30 seconds, and add an `app` label. HTTP counters, request/response sizes and latency histograms use route templates rather than product IDs; `/health`, `/ready` and `/metrics` are excluded from HTTP metrics. Existing OpenTelemetry telemetry continues to Application Insights.

Infrastructure enables the managed Prometheus add-on and routes `Microsoft-PrometheusMetrics` through a DCE and DCR to **Azure Monitor workspace**, not Log Analytics. The kubelet identity receives Monitoring Metrics Publisher on that DCR. Before applying service manifests, the `azd deploy` hook waits for the Azure PodMonitor CRD and applies [infra/k8s/ama-metrics-settings-configmap.yaml](infra/k8s/ama-metrics-settings-configmap.yaml) in `kube-system`. The AMA settings retain minimal default ingestion and add CPU throttling and HPA/termination metrics for the lab. Annotation scraping stays disabled to avoid duplicate scrapes. No separate Prometheus server or Prometheus Operator is required.

For an existing lab, rerun `azd provision`, then `azd deploy` after committing service changes (the image-tag hook requires a clean service tree). To reapply only AMA settings, run `bash scripts/configure-monitoring.sh`. AMA can restart for 2-3 minutes after a configuration change; allow several minutes and send load before checking ingestion.

```bash
export KUBECONFIG="${TMPDIR:-/tmp}/sre-aks-demo.kubeconfig"
kubectl -n contoso get podmonitors.azmonitoring.coreos.com
kubectl -n kube-system get pods -l rsName=ama-metrics
kubectl -n kube-system get configmap ama-metrics-settings-configmap -o yaml
azd env get-value AZURE_GRAFANA_ENDPOINT
azd env get-value PROMETHEUS_QUERY_ENDPOINT
```

Open the Grafana endpoint, sign in as the azd principal, and select the linked managed Prometheus data source in **Explore**. Check these PromQL queries:

```promql
up{namespace="contoso"}
sum by (app) (rate(http_requests_total{namespace="contoso"}[5m]))
sum by (app) (rate(http_requests_total{namespace="contoso",status="5xx"}[5m]))
sum by (app) (rate(http_request_duration_seconds_sum{namespace="contoso"}[5m]))
  / sum by (app) (rate(http_request_duration_seconds_count{namespace="contoso"}[5m]))
sum by (pod) (rate(container_cpu_cfs_throttled_periods_total{namespace="contoso"}[5m]))
  / sum by (pod) (rate(container_cpu_cfs_periods_total{namespace="contoso"}[5m]))
kube_horizontalpodautoscaler_status_desired_replicas{namespace="contoso"}
```

An `up` value of 1 confirms a successful scrape; application counters appear after application traffic. To inspect an endpoint directly, run `kubectl -n contoso port-forward deployment/catalog 8001:8000` and, in another terminal, `curl http://localhost:8001/products` followed by `curl http://localhost:8001/metrics`. If metrics are absent in the workspace, check AMA pod logs, the DCR association and publisher role rather than only the application endpoint. Grafana's Monitoring Data Reader access to the workspace and Grafana user access are separate permissions; grant teammates Grafana Viewer/Editor as needed. The lab's own recording rules (`contoso:*`) are queryable in Grafana once rules have evaluated for a few minutes. Built-in AKS dashboards rely on the AKS community recording rules, which this lab does not provision; the raw PromQL queries above do not need them.

## 2. Configure SRE Agent

Do these steps in the [SRE Agent portal](https://sre.azure.com/) after `azd provision` and `azd deploy`. You need **SRE Agent Administrator** on the agent to manage connectors and resource scopes, and **Owner** or **User Access Administrator** on `rg-sre-aks` so the portal can assign roles to the agent's managed identity. Menu names follow the current portal (**Build + setup**); some preview features can move.

| Step | What it gives the agent |
| --- | --- |
| [2.1 Resource group](#21-add-the-resource-group) | Azure resources, metrics, AKS and kubectl |
| [2.2 Extra roles](#22-grant-the-extra-roles) | Prometheus data, Grafana, ACR tags |
| [2.3 GitHub](#23-connect-the-github-repository) | Code-level root cause, `file:line` references and PRs |
| [2.4 Knowledge](#24-add-the-knowledge-base) | The lab's runbook and team conventions |
| [2.5 App Insights and Log Analytics](#25-connect-application-insights-and-log-analytics) | Traces, exceptions, Container Insights, audit and SQL logs |
| [2.6 Grafana and Prometheus](#26-connect-azure-managed-grafana-and-prometheus) | PromQL on the `contoso:*` rules, Grafana dashboards |
| [2.7 Incidents](#27-connect-azure-monitor-incidents) | Starts investigations from Azure Monitor and Prometheus alerts |
| [2.8 Custom agent](#28-optional-aks-investigator-custom-agent) | A focused investigator |
| [2.9 Live reports](#29-create-live-reports) | Refreshable operational dashboards |

### 2.1 Add the resource group

1. Select your agent, then **Build + setup** > **Context** > **Managed resources**.
2. Select **Add resource group**, search for `rg-sre-aks` (or `azd env get-value RESOURCE_GROUP`), select it and select **Save**.
3. Keep the permission level at **Reader**. Change it to **Privileged** only when you want the agent to apply approved fixes.
4. Verify in a new chat: *"What Azure resources can you see in rg-sre-aks?"* The answer should list the AKS cluster, ACR, SQL, Application Insights, Log Analytics, the Azure Monitor workspace and Grafana.

### 2.2 Grant the extra roles

Managed resources grant the usual read roles. Run the following for the access they don't cover: Prometheus data, Grafana, kubectl and registry tags. Re-running an existing assignment is harmless.

```bash
az account set --subscription $(azd env get-value AZURE_SUBSCRIPTION_ID)
AGENT_PID=<agent user-assigned identity principal id>
RG_ID=$(az group show -n rg-sre-aks --query id -o tsv)
AKS_ID=$(az aks show -g rg-sre-aks -n $(azd env get-value AZURE_AKS_CLUSTER_NAME) --query id -o tsv)
ACR_ID=$(az acr show -n $(azd env get-value AZURE_CONTAINER_REGISTRY_ENDPOINT | cut -d. -f1) --query id -o tsv)
AMW_ID=$(azd env get-value AZURE_MONITOR_WORKSPACE_ID)
GRAFANA_ID=$(az grafana show -g rg-sre-aks -n $(azd env get-value AZURE_GRAFANA_NAME) --query id -o tsv)

assign() {
  az role assignment create --assignee-object-id $AGENT_PID --assignee-principal-type ServicePrincipal \
    --role "$1" --scope "$2" -o none
}
# read: resources, metrics, logs
for role in "Reader" "Monitoring Reader" "Log Analytics Reader"; do assign "$role" $RG_ID; done
# PromQL on managed Prometheus (Monitoring Reader does not include Prometheus data)
assign "Monitoring Data Reader" $AMW_ID
# Grafana dashboards and the Grafana MCP endpoint; use "Grafana Editor" to let the agent create dashboards
assign "Grafana Viewer" $GRAFANA_ID
# kubectl access (local-account cluster, so this credential has full access inside the cluster)
assign "Azure Kubernetes Service Cluster User Role" $AKS_ID
# registry content: list repositories/tags to confirm a missing image tag (image-pull scenario)
assign "AcrPull" $ACR_ID
```

`AGENT_PID` is the **principal (object) ID**, not the client ID. Find it in the agent's **Settings** > **General** > **Managed identity** link, or run `az resource list --resource-type Microsoft.App/agents --query "[].identity.userAssignedIdentities" -o json`. **Reader** on the resource group shows the registry resource but not its repositories or tags, so the agent also needs **AcrPull** to tell an `ImagePullBackOff` caused by a missing tag apart from an authentication or network problem. AcrPull is read-only: it can't push or delete images.

Use **Contributor** on the resource group instead of Reader if you want the agent to apply fixes. Keep the response plan in **Review** mode so you approve each change.

### 2.3 Connect the GitHub repository

1. Go to **Build + setup** > **Context** > **Code access**, select the **GitHub** tab and select **Add repository**.
2. Enter the repository URL, for example `https://github.com/Ganaka-io/azure-sre-aks` (use your fork if you have one).
3. Choose **OAuth** (sign in with GitHub), a **Personal access token** with read access to the repository, or your organization's **GitHub App**. If no sign-in window appears, allow pop-ups from `sre.azure.com`.
4. Select **Next**, confirm the repository, set the display name `contoso-orders-aks` and add a description such as *"Contoso Orders on AKS: frontend, catalog, orders (FastAPI), Bicep infra and fault scenarios"*. Select **Save**.
5. Verify: *"What does the contoso-orders-aks repository do, and which services does it contain?"* The answer should cite files such as [src/orders/main.py](src/orders/main.py) and [infra/resources.bicep](infra/resources.bicep).

With code connected, the agent can trace scenario 10 (`KeyError: 'price'`) to a line in `create_order`, and, in **Review** mode, open a pull request from a branch you've already pushed: *"Create a PR in https://github.com/Ganaka-io/azure-sre-aks from fix/price-keyerror to main titled 'Handle missing catalog product'"*.

### 2.4 Add the knowledge base

1. Go to **Build + setup** > **Context** > **Knowledge sources** and select **Add file**.
2. Upload [knowledge/contoso-aks-runbook.md](knowledge/contoso-aks-runbook.md). It lists the services, where each signal lives, every alert with its first checks, and the safe fix for each scenario. You can also drag in the whole `knowledge/` folder.
3. Wait until the file shows **Indexed**.
4. Verify: *"What does our runbook say to check first for prom-scrape-target-down?"* The answer should say to confirm the pods are Ready and serving traffic before restarting anything.

After you resolve a scenario, have the agent capture it: *"Create a runbook from the steps we just followed for the catalog error-rate incident and save it to Knowledge settings as catalog-error-rate.md."* Saving under the same file name replaces the earlier version.

### 2.5 Connect Application Insights and Log Analytics

The agent can already query both through its managed identity. Connectors give it persistent context about these specific resources and their MCP query tools, which [live reports](#29-create-live-reports) use.

1. Go to **Build + setup** > **Extensions** > **Connectors** > **Add connector** > **Telemetry** tab.
2. Select **Application Insights**, pick `$(azd env get-value APPLICATIONINSIGHTS_NAME)` from the resource picker, choose the agent's **Managed identity**, enable the read/query tools as **Allow**, and save.
3. Add another connector: **Log Analytics Workspace**, pick `$(azd env get-value LOG_ANALYTICS_WORKSPACE_NAME)`, use the same managed identity, set the query tools to **Allow**, and save.
4. Verify:
   - *"Using Application Insights, show failed requests and exceptions for the last hour, grouped by cloud_RoleName."*
   - *"Using Log Analytics, list containers in the contoso namespace with restarts in KubePodInventory over the last 24 hours, and the latest kubectl changes from AKSAuditAdmin."*

Log Analytics holds Container Insights (`KubePodInventory`, `KubeEvents`, `ContainerLogV2`), AKS audit logs (`AKSAuditAdmin`) and SQL diagnostics (`AzureDiagnostics`). If a query returns *Forbidden*, check the **Log Analytics Reader** and **Monitoring Reader** assignments from 2.2.

### 2.6 Connect Azure Managed Grafana and Prometheus

The agent reads managed Prometheus through Grafana. The Grafana workspace has a built-in MCP endpoint whose tools include `amgmcp_prometheus_query`, `amgmcp_prometheus_list_metric_names`, `amgmcp_prometheus_query_histogram`, `amgmcp_dashboard_search` and Application Insights/Azure Monitor queries. The lab's Grafana already has the Azure Monitor workspace as a Prometheus data source, through its own managed identity.

1. Go to **Connectors** > **Add connector** and select **Azure Managed Grafana**. Select the workspace `$(azd env get-value AZURE_GRAFANA_NAME)` and the agent's managed identity. This identity needs the **Grafana Viewer** role from 2.2.

   If that connector isn't offered in your tenant, add an **MCP** connector instead: transport **Streamable-HTTP**, URL `$(azd env get-value AZURE_GRAFANA_ENDPOINT)/api/azure-mcp`, Microsoft Entra / managed-identity authentication.
2. Enable the Prometheus, dashboard and data source tools as **Allow**. Leave `amgmcp_dashboard_update` and `amgmcp_alert_update` on **Ask** (or disabled) so the agent can't change Grafana without approval.
3. Optional, from the Grafana side: in the Azure portal, open the Grafana resource > **Integrations** > **Azure SRE Agent (Preview)**, select your agent and select **Save**. Users with **SRE Agent Standard User** on the agent can then open it from a dashboard toolbar.
4. Verify:
   - *"Using Grafana, run the PromQL `sum by (app) (contoso:http_requests:rate5m)` for the last 30 minutes."*
   - *"Which Prometheus targets in namespace contoso are down, and what is the p95 latency per app from contoso:http_request_duration_seconds:p95_5m?"*

Prometheus alerts from [the rule groups](#architecture) arrive as Azure Monitor alerts (2.7). The agent then uses these tools to query the same series the rule evaluated.

### 2.7 Connect Azure Monitor incidents

1. **Incidents** > **Connect an incident platform** > **Azure Monitor**. Alerts from managed resource groups, including the `prom-*` Prometheus alerts, flow to the agent.
2. **Incidents** > **Triggers & response plans**: create a plan for **Sev1 and Sev2** alerts, in **Review** mode. All Prometheus alerts in this lab are Sev1/Sev2 so this plan matches them.

### 2.8 Optional: AKS investigator custom agent

Create a custom agent called "AKS investigator" in the agent builder (**Build + setup**). Under **Tools**, add the Application Insights, Log Analytics and Grafana connector tools. Use these instructions:

> Investigate using Container Insights (KubePodInventory, KubeEvents, ContainerLogV2), managed Prometheus in the Azure Monitor workspace (PromQL on `contoso:*` recording rules, `http_requests_total`, `up`, kube-state-metrics and cAdvisor), AKS audit logs (AKSAuditAdmin), Application Insights, Azure SQL metrics/Query Store diagnostics, and kubectl. Follow the Contoso AKS runbook in Knowledge settings and cite code from the contoso-orders-aks repository. Correlate changes with request latency, SQL waits and retry counts. Distinguish application pool exhaustion from SQL worker pressure, CPU throttling from node exhaustion, a broken metrics exporter from an unhealthy service, and a cache outage from data loss. Identify what changed and the probable root cause. Recommend query/transaction/retry fixes before blindly increasing capacity. Do not change resources without approval.

### 2.9 Create live reports

Live reports (preview) are saved dashboards that the agent builds from its connectors. Reloading a report only re-runs the connector queries; creating or editing one, or a model-written summary section, uses active-flow AAUs. Reports can only use connectors you've already added (2.5 and 2.6).

1. Select **Live Reports** > **+ New report**.
2. Paste one of the prompts below, answer the agent's follow-up questions, and review the tools it will use. Approve read-only tools only.
3. When it's saved, open the tile and select **Reload** for fresh data (results can be cached for up to five minutes). Use **Open authoring thread** to change it, and **Copy link to report** to share it with users who have an SRE Agent role.

**Contoso service health (Prometheus via Grafana):**

```text
Build a Live Report called "Contoso Service Health" from my Azure Managed Grafana
connector. Cover the last 3 hours with a time-range selector. Using PromQL, show
per-app request rate (sum by (app) (contoso:http_requests:rate5m)), 5xx ratio
(contoso:http_error_ratio:rate5m) and p95 latency
(contoso:http_request_duration_seconds:p95_5m) as trend charts. Add a status
tile per app that is red when the 5xx ratio is above 5% or p95 is above 2s.
Add a table of scrape targets from up{namespace="contoso"}, CPU throttling from
contoso:container_cpu_throttled:ratio_rate5m, and HPA current versus max replicas.
```

**Contoso incidents and Kubernetes changes (App Insights + Log Analytics):**

```text
Build a Live Report called "Contoso Incidents and Changes" for the last 24 hours.
From Application Insights, show failed requests and exceptions by cloud_RoleName
and the top 10 exception types. From Log Analytics, show container restarts and
OOMKilled or CrashLoopBackOff reasons from KubePodInventory in namespace contoso,
Warning events from KubeEvents, and a table of kubectl patch/update/delete
operations on contoso resources from AKSAuditAdmin with user, verb and object.
```

**Orders SQL health:**

```text
Build a Live Report called "Orders SQL Health" for the last 6 hours from my
Log Analytics connector. Using AzureDiagnostics for the orders database, show
CPU and worker percentage trends, blocking and timeout events, and the top
queries by duration from Query Store runtime statistics. Include a sortable table.
```

Run a scenario from [section 3](#3-run-the-scenarios) with `./scripts/load.sh`, then reload a report to watch the signal change, for example `scenario.sh error-rate on` for the error-ratio tile.

Azure Reader roles do **not** grant SQL data-plane access. This demo exports SQL evidence to Log Analytics (`AzureDiagnostics`) so the agent can investigate without database credentials. For direct Query Store/DMV queries, a database administrator must separately approve network access and suitable Entra database permissions for the agent; S0 has additional DMV permission restrictions. Do not grant the runtime orders identity schema-administrator rights.

## 3. Run the scenarios

Before each scenario, run `./scripts/scenario.sh reset`. Then switch the scenario on and run `./scripts/load.sh` in another terminal. Alerts depend on sustained traffic crossing their thresholds; not every scenario necessarily raises one. Recommendation-only scenarios can be investigated on demand. Prometheus alerts add up to a few minutes of scrape, rule-evaluation and `for` delay on top of the 5-minute rate windows.

| # | Scenario | Trigger | Alert | What the agent should find | Fix |
| --- | --- | --- | --- | --- | --- |
| 1 | **Slow dependency** | `scenario.sh latency on` | `slow-requests`, `prom-http-latency-p95` | App Insights traces show the time is spent in frontend → catalog calls. The ConfigMap `catalog-faults` was patched (audit log). | Revert the ConfigMap |
| 2 | **OOMKilled** | `scenario.sh oom on` | `pod-oomkilled`, later `pod-crashloop`, `prom-container-restarts` | catalog memory climbs to its 256Mi limit, gets `OOMKilled` and restarts repeatedly | Short term: raise the limit or restart. Real fix: the leak in `_price_cache` |
| 3 | **CPU saturation / HPA maxed out** | `scenario.sh cpu on` | `slow-requests`, `prom-hpa-maxed`, possibly `prom-cpu-throttling` | CPU throttling, HPA at `maxReplicas` 3, latency rising | Raise the CPU limit or `maxReplicas`; find the hot code |
| 4 | **Readiness probe failing** | `scenario.sh readiness on` | `failed-requests`, `prom-http-error-rate` (frontend) | catalog pods are Running but not Ready, the `catalog` Service has no endpoints, and frontend logs connection errors | Fix readiness or revert the ConfigMap |
| 5 | **Bad rollout → CrashLoopBackOff** | `scenario.sh crashloop on` | `pod-crashloop`, `failed-requests`, `prom-container-restarts`, `prom-scrape-target-down` | orders crashes on start with `KeyError: 'REDIS_HOST'`. The audit log shows a `kubectl set env` on the deployment. | `kubectl rollout undo deployment/orders` |
| 6 | **ImagePullBackOff (stuck rollout)** | `scenario.sh image-pull on` | `pod-crashloop`, `pods-not-running` | The new catalog pod can't pull tag `does-not-exist`. The old pod still serves traffic, so there's no outage yet. | Roll back the image |
| 7 | **Pending: insufficient CPU** | `scenario.sh pending on` | `pods-not-running`, `failed-requests` | `FailedScheduling: Insufficient cpu`. orders requests 16 CPUs on 2-vCPU nodes. | Restore the resource requests |
| 8 | **Service selector mismatch** | `scenario.sh selector on` | `failed-requests` | The `catalog` Service selector is `app=catalog-v2`, which matches no pods. Pods are healthy, but the Service has no endpoints. | Fix the selector |
| 9 | **Cache dependency down** | `scenario.sh redis-down on` | Not necessarily an error alert | Redis was scaled to 0; cache-error logs and extra latency appear, but checkout persists to SQL and reads fall back to SQL | Restore Redis; verify no order loss rather than assuming a database outage |
| 10 | **Code bug** | `BAD_ORDERS=1 ./scripts/load.sh` | `failed-requests` | `KeyError: 'price'` in orders `create_order`, because a catalog 404 isn't handled. With GitHub connected, the agent can point to [src/orders/main.py](src/orders/main.py). | Code fix / pull request |
| 11 | **Error-rate SLO breach** | `scenario.sh error-rate on` | `prom-http-error-rate` (catalog, then frontend) | `contoso:http_error_ratio:rate5m` rises for catalog; catalog logs `Catalog pricing backend returned an internal error`. `catalog-faults` has `error-percent: 30` (audit log). | Revert the ConfigMap |
| 12 | **Monitoring blind spot** | `scenario.sh scrape-down on` | `prom-scrape-target-down` | `up == 0` for catalog pods while they are Ready and serving traffic; `/metrics` returns 503. The app is healthy; only observability is broken. | Revert `metrics-fail`; don't restart or scale a healthy service |

Scenarios 1–4, 11 and 12 change a ConfigMap that is mounted into the catalog pods. The pods pick up the change in about a minute without restarting, the same way a real configuration push works.

### SQL and real-world application incidents

The frontend includes a **Run order report** button and `/api/reports/orders?prefix=Demo`. Reports return `orders`, `query_mode`, `sql_statements` and `elapsed_ms`. With at least 50 matching rows, the baseline runs **1 statement** and the inefficient mode runs **51**. Both use bound parameters; the deliberately bad query is not SQL injection.

| Scenario | Trigger | Evidence and recommendation |
| --- | --- | --- |
| **Non-optimized report** | `scenario.sh slow-query on` | `LOWER(ProductName)` prevents an index seek; computed sort and 50 separate Inventory queries add scans, sort work and round trips. Compare Query Store reads/CPU/duration and statement counts with baseline. Restore a sargable prefix search and remove N+1 lookups. |
| **Checkout blocked by report** | `scenario.sh sql-blocking on` | Report holds an Inventory update lock for 6 seconds, rolling back on completion. Concurrent checkout of `sku-002` waits on the same row. Find the blocking transaction, shorten transaction scope and move reporting work outside it. |
| **Connection-pool exhaustion** | `scenario.sh pool-exhaustion on` | Each read bypasses cache and occupies a SQL connection for 5 seconds. Each pod has 4 connections, no overflow and a 2-second pool wait. Under concurrency, checkout/report/readiness can fail even without high SQL CPU. Release connections promptly and bound concurrency before enlarging the pool. |
| **Timeout/retry amplification** | `scenario.sh retry-storm on` | Catalog takes 800ms while orders times out after 250ms and retries up to 4 times without jitter. Logs show `catalog_dependency attempt=...`; a failed checkout produces multiple catalog requests. Align timeout budgets, use backoff/jitter and a circuit breaker. |

```bash
./scripts/scenario.sh reset
./scripts/scenario.sh slow-query on
REPORTS=1 CONCURRENCY=4 DURATION=600 ./scripts/load.sh

# Reset before the next incident; wait for ConfigMap propagation.
./scripts/scenario.sh reset
./scripts/scenario.sh pool-exhaustion on
CONCURRENCY=16 DURATION=600 ./scripts/load.sh
```

Use `REPORTS=1 CONCURRENCY=4` for blocking and `CONCURRENCY=4` for retries. Each worker sends concurrent products, checkout and recent-order requests; `REPORTS=1` adds a report. Concurrency is capped at 16 workers and duration at 3600 seconds. A small/fast database might not exceed 2 seconds in the slow-query scenario: inspect the measured 1-versus-51 statements and Query Store, increase the synthetic dataset/concurrency within demo limits if necessary, and do not assume an alert proves a query-plan regression.

### Infrastructure recommendation scenarios

| Scenario | Trigger | Evidence and recommendation |
| --- | --- | --- |
| **Availability regression** | `scenario.sh availability on` | Orders is reduced to one replica with no PDB or hostname spread. The agent should recommend restoring all three. This is a risk assessment, not an automatic node-drain fault; no node is drained. |
| **Autoscaler cannot help** | `scenario.sh hpa-cap on` | Raises `prom-hpa-maxed` after 10 minutes. Catalog CPU load is enabled but HPA is capped at 1. Inspect HPA conditions, desired replicas, limits and node capacity before restoring `maxReplicas=3`. |
| **CPU throttling** | `scenario.sh cpu-throttle on` | Raises `prom-cpu-throttling` after 10 minutes. Catalog is capped at 20m CPU under load. Inspect container CPU limits/throttling rather than scaling AKS nodes first. Restore 100m request / 250m limit and remove the hot loop. |

Each added scenario supports `off`. `reset` restores both fault ConfigMaps, HPA ceiling, CPU settings, orders replicas/PDB/spread, Redis, service selector and catalog image. Runtime flags can take about a minute to propagate; an in-flight SQL wait finishes within its bounded delay/timeout. Reset does **not** remove seeded or real orders, undo arbitrary external changes, or repair unrelated infrastructure.

The baseline intentionally still exposes findings for a wider posture review: Free AKS tier, a shared non-zonal system pool without node autoscaling, `Recreate` orders rollouts (a PDB does not protect these), soft hostname spread rather than zone resilience, a single non-persistent Redis replica, and non-zone-redundant SQL with local backup redundancy. SQL uses a restricted public endpoint; recommend Private Link/private DNS for production. Review costs and compatibility before applying such changes.

## 4. Other things to ask the agent

- "Why are pods in the contoso namespace restarting?"
- "Which deployment changed in the last hour and who changed it?" (uses the `AKSAuditAdmin` table)
- "Show the application map and the slowest dependency in Application Insights."
- "Is my AKS cluster following best practices?" Ask about node pools, PodDisruptionBudgets, resource limits and probes.
- Scheduled task: a daily report of pod restarts, OOM kills and HPA saturation in `contoso`.
- "Why is checkout blocked while SQL CPU is low? Correlate reports and inventory updates."
- "Compare report SQL statement counts and Query Store evidence before and after the latest configuration change."
- "Why did SQL-backed checkout remain available when Redis was stopped?"

## Run locally

The orders service requires initialized SQL, ODBC Driver 18 and an Entra credential (`az login` locally; Workload Identity in AKS). There is no in-memory or Redis-only persistence fallback. Export `SQL_SERVER`/`SQL_DATABASE` from your azd outputs and have an administrator allow your operator IP for the local session; remove that firewall rule afterward.

Install each service's requirements in a virtual environment and run each in its own terminal:

```bash
# Terminal 1 (run Redis separately on localhost:6379)
cd src/catalog
FAULTS_DIR=./faults uvicorn main:app --port 8001

# Terminal 2
mkdir -p /tmp/contoso-orders-faults
for fault in slow-query sql-blocking pool-exhaustion retry-storm; do
  printf 'false\n' > "/tmp/contoso-orders-faults/$fault"
done
cd src/orders
FAULTS_DIR=/tmp/contoso-orders-faults REDIS_HOST=localhost \
  CATALOG_URL=http://localhost:8001 uvicorn main:app --port 8002

# Terminal 3
cd src/frontend
CATALOG_URL=http://localhost:8001 ORDERS_URL=http://localhost:8002 uvicorn main:app --port 8000
```

The orders fault files are `slow-query`, `sql-blocking`, `pool-exhaustion` and `retry-storm`. Missing/invalid configuration is an error, not a silently enabled or disabled fault. Keep runtime fault directories separate from catalog faults.

### Validate without Azure

```bash
.venv/bin/python -m pip install -r tests/requirements.txt
.venv/bin/python -m unittest discover -s tests -v
bicep build infra/main.bicep --stdout > /dev/null
bash -n scripts/init-db.sh scripts/scenario.sh scripts/load.sh
bash -n scripts/configure-monitoring.sh
```

The unit tests mock dependencies; they do not contact Azure. [tests/test_sql_integration.py](tests/test_sql_integration.py) additionally executes real T-SQL, checks transactional rollback, measures the bounded pool timeout and proves lock contention/recovery. Run it only against a **disposable, empty SQL Server test database** by setting `TEST_SQL_CONNECTION_STRING`; it creates schema and test rows. The tests do not validate Azure Entra provisioning, Azure firewall propagation or Azure Monitor ingestion. The unit suite can also run inside the orders image with the repository mounted read-only and `--network none`.

## Cost and cleanup

The main costs are the two `Standard_D2s_v5` nodes, **SQL S0**, the public load balancer, ACR Basic and telemetry ingestion (including SQL Query Store exports). Fault traffic can increase telemetry volume; seeding consumes database storage. Set `nodeVmSize` and `nodeCount` in [infra/main.bicep](infra/main.bicep) to change the node pool. Review the SQL SKU and redundancy settings in [infra/resources.bicep](infra/resources.bicep). Delete everything when you finish:

```bash
azd down --purge
```
