# Azure SRE Agent Demo – Contoso Orders on AKS

Three small Python (FastAPI) microservices and Redis running on AKS. Each Kubernetes failure scenario can be switched on and off, so [Azure SRE Agent](https://learn.microsoft.com/azure/sre-agent/overview) can investigate it.

## Architecture

```mermaid
flowchart LR
    U[Users / load.sh] -->|LoadBalancer| F[frontend x2]
    F --> C[catalog<br/>HPA 1-3]
    F --> O[orders]
    O --> C
    O --> R[(redis)]
    CM[[ConfigMap<br/>catalog-faults]] -.mounted.-> C
    F & C & O -- OpenTelemetry --> AI[Application Insights]
    AKS[AKS Container Insights<br/>+ audit logs] --> LA[Log Analytics]
    AI --> LA
    ALERTS[Azure Monitor alerts] --> SRE[Azure SRE Agent]
```

| Service | What it does | Used for |
| --- | --- | --- |
| `frontend` | Web page and `/api/*` gateway. Public `LoadBalancer` service with 2 replicas. | Entry point; turns upstream failures into 502s |
| `catalog` | Product list. Reads runtime faults from the `catalog-faults` ConfigMap. HPA scales it from 1 to 3 pods. | Latency, OOM, CPU and readiness scenarios |
| `orders` | Creates orders, looks up prices in catalog, stores orders in Redis. Uses `Recreate` strategy. | Crash loop, Pending pods, dependency failure and code bug scenarios |
| `redis` | Stock `redis:7-alpine` image | Dependency outage |

**Azure resources:**
- AKS (Free tier, Azure CNI Overlay, Azure Linux nodes)
- ACR
- Log Analytics, with Container Insights and the `kube-audit-admin` audit logs
- Application Insights
- Five alert rules:

| Alert | Type | Signal |
| --- | --- | --- |
| `failed-requests` | App Insights metric | More than 10 failed requests in 5 minutes |
| `slow-requests` | App Insights metric | Average request duration above 2 seconds |
| `pods-not-running` | AKS metric | `kube_pod_status_phase` is Pending or Failed in `contoso` |
| `pod-crashloop` | Log query | `CrashLoopBackOff`, `ImagePullBackOff`, `ErrImagePull` |
| `pod-oomkilled` | Log query | Container last terminated with `OOMKilled` |

## What you need

- An Azure subscription where you are **Owner**, or **Contributor** plus **User Access Administrator**. The template creates role assignments.
- `azd`, `az`, `kubectl` and Git. The project must be in a Git repository with at least one commit.
- The images are built in ACR (`remoteBuild: true`), so you don't need Docker running. If your subscription doesn't allow ACR Tasks, start Docker Desktop and remove the `docker: remoteBuild: true` lines from [azure.yaml](azure.yaml).
- Optional: a GitHub repo containing this code, so the agent can link incidents to commits.

## 1. Deploy

```bash
cd azure-sre-aks
azd auth login
azd env new sre-aks          # new environment, separate from the App Service demo
azd up                       # provisions AKS + monitoring, builds images, applies manifests
```

Image tags for all three services use the full Git commit ID. The azd hooks set `IMAGE_TAG` before `azd up`, `azd package`, or `azd deploy`; commit any changes under `src/catalog`, `src/orders`, and `src/frontend` before building. Redis uses its existing upstream image tag. Rebuilding the same commit reuses the same tag, so dependency or base-image changes can replace its contents without changing the tag.

Check that everything is running and send baseline traffic for about 10 minutes:

```bash
chmod +x scripts/*.sh
./scripts/scenario.sh status
DURATION=600 ./scripts/load.sh
```

The frontend address is shown at the end of `azd up`. You can also find it with `kubectl -n contoso get svc frontend`.

The scripts write a private kubeconfig to `$TMPDIR/sre-aks-demo.kubeconfig`, so they don't change your default kube context. To run `kubectl` yourself:

```bash
export KUBECONFIG=$TMPDIR/sre-aks-demo.kubeconfig
```

## 2. Configure SRE Agent

1. In the [SRE Agent portal](https://sre.azure.com/), add `rg-sre-aks` to the agent's managed resources.
2. Grant the agent's managed identity access to the cluster and the resource group:

   ```bash
   az account set --subscription $(azd env get-value AZURE_SUBSCRIPTION_ID)
   AGENT_PID=<agent user-assigned identity principal id>
   RG_ID=$(az group show -n rg-sre-aks --query id -o tsv)
   AKS_ID=$(az aks show -g rg-sre-aks -n $(azd env get-value AZURE_AKS_CLUSTER_NAME) --query id -o tsv)

   # read: resources, metrics, logs
   for role in "Reader" "Monitoring Reader" "Log Analytics Reader"; do
     az role assignment create --assignee-object-id $AGENT_PID --assignee-principal-type ServicePrincipal --role "$role" --scope $RG_ID
   done
   # kubectl access (local-account cluster, so this credential has full access inside the cluster)
   az role assignment create --assignee-object-id $AGENT_PID --assignee-principal-type ServicePrincipal \
     --role "Azure Kubernetes Service Cluster User Role" --scope $AKS_ID
   ```

   Use **Contributor** on the resource group instead of Reader if you want the agent to apply fixes. Keep the response plan in **Review** mode so you approve each change.
3. **Incidents** > **Connect an incident platform** > **Azure Monitor**.
4. **Incidents** > **Triggers & response plans**: create a plan for Sev1 and Sev2 alerts, in **Review** mode.
5. Optional: create a custom agent called "AKS investigator" with these instructions:
   > Investigate using Container Insights (KubePodInventory, KubeEvents, ContainerLogV2), AKS audit logs (AKSAuditAdmin), Application Insights and kubectl. Identify what changed, who changed it, and the probable root cause. Propose a mitigation; do not change resources without approval.

## 3. Run the scenarios

Before each scenario, run `./scripts/scenario.sh reset`. Then switch the scenario on, run `./scripts/load.sh` in another terminal, and wait 5–10 minutes for the alert.

| # | Scenario | Trigger | Alert | What the agent should find | Fix |
| --- | --- | --- | --- | --- | --- |
| 1 | **Slow dependency** | `scenario.sh latency on` | `slow-requests` | App Insights traces show the time is spent in frontend → catalog calls. The ConfigMap `catalog-faults` was patched (audit log). | Revert the ConfigMap |
| 2 | **OOMKilled** | `scenario.sh oom on` | `pod-oomkilled`, later `pod-crashloop` | catalog memory climbs to its 256Mi limit, gets `OOMKilled` and restarts repeatedly | Short term: raise the limit or restart. Real fix: the leak in `_price_cache` |
| 3 | **CPU saturation / HPA maxed out** | `scenario.sh cpu on` | `slow-requests` | CPU throttling, HPA at `maxReplicas` 3, latency rising | Raise the CPU limit or `maxReplicas`; find the hot code |
| 4 | **Readiness probe failing** | `scenario.sh readiness on` | `failed-requests` | catalog pods are Running but not Ready, the `catalog` Service has no endpoints, and frontend logs connection errors | Fix readiness or revert the ConfigMap |
| 5 | **Bad rollout → CrashLoopBackOff** | `scenario.sh crashloop on` | `pod-crashloop`, `failed-requests` | orders crashes on start with `KeyError: 'REDIS_HOST'`. The audit log shows a `kubectl set env` on the deployment. | `kubectl rollout undo deployment/orders` |
| 6 | **ImagePullBackOff (stuck rollout)** | `scenario.sh image-pull on` | `pod-crashloop`, `pods-not-running` | The new catalog pod can't pull tag `does-not-exist`. The old pod still serves traffic, so there's no outage yet. | Roll back the image |
| 7 | **Pending: insufficient CPU** | `scenario.sh pending on` | `pods-not-running`, `failed-requests` | `FailedScheduling: Insufficient cpu`. orders requests 16 CPUs on 2-vCPU nodes. | Restore the resource requests |
| 8 | **Service selector mismatch** | `scenario.sh selector on` | `failed-requests` | The `catalog` Service selector is `app=catalog-v2`, which matches no pods. Pods are healthy, but the Service has no endpoints. | Fix the selector |
| 9 | **Dependency down** | `scenario.sh redis-down on` | `failed-requests` | orders logs `Failed to save order to Redis`. The redis deployment was scaled to 0. | Scale redis back to 1 |
| 10 | **Code bug** | `BAD_ORDERS=1 ./scripts/load.sh` | `failed-requests` | `KeyError: 'price'` in orders `create_order`, because a catalog 404 isn't handled. With GitHub connected, the agent can point to [src/orders/main.py](src/orders/main.py). | Code fix / pull request |

Scenarios 1–4 change a ConfigMap that is mounted into the catalog pods. The pods pick up the change in about a minute without restarting, the same way a real configuration push works.

## 4. Other things to ask the agent

- "Why are pods in the contoso namespace restarting?"
- "Which deployment changed in the last hour and who changed it?" (uses the `AKSAuditAdmin` table)
- "Show the application map and the slowest dependency in Application Insights."
- "Is my AKS cluster following best practices?" Ask about node pools, PodDisruptionBudgets, resource limits and probes.
- Scheduled task: a daily report of pod restarts, OOM kills and HPA saturation in `contoso`.
- Autonomous mode: run scenario 9 and let the agent scale redis back up on its own.

## Run locally

```bash
docker run -d -p 6379:6379 redis:7-alpine
cd src/catalog  && pip install -r requirements.txt && FAULTS_DIR=./faults uvicorn main:app --port 8001 &
cd src/orders   && pip install -r requirements.txt && REDIS_HOST=localhost CATALOG_URL=http://localhost:8001 uvicorn main:app --port 8002 &
cd src/frontend && pip install -r requirements.txt && CATALOG_URL=http://localhost:8001 ORDERS_URL=http://localhost:8002 uvicorn main:app --port 8000
```

## Cost and cleanup

The main costs are the two `Standard_D2s_v5` nodes, the public load balancer, ACR Basic and Log Analytics ingestion. Set `nodeVmSize` and `nodeCount` in [infra/main.bicep](infra/main.bicep) to change the node pool. Delete everything when you finish:

```bash
azd down --purge
```
