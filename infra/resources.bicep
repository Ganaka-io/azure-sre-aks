param location string
param tags object
param resourceToken string
param nodeVmSize string
param nodeCount int
param principalId string

var appNamespace = 'contoso'
var acrPullRoleId = '7f951dda-4ed3-4680-a7ca-43fe172d538d'
var monitoringDataReaderRoleId = 'b0d8363b-8ddd-447d-831f-62ca05bff136'
var metricsPublisherRoleId = '3913510d-42f4-4e42-8a64-420c390055eb'
var grafanaAdminRoleId = '22926164-76b3-42b3-bc55-97df8dab3e41'

resource monitorWorkspace 'Microsoft.Monitor/accounts@2023-04-03' = {
  name: 'amw-${resourceToken}'
  location: location
  tags: tags
  properties: {
    publicNetworkAccess: 'Enabled'
  }
}

resource grafana 'Microsoft.Dashboard/grafana@2025-08-01' = {
  name: 'grafana-${resourceToken}'
  location: location
  tags: tags
  identity: { type: 'SystemAssigned' }
  sku: { name: 'Standard', size: 'X1' }
  properties: {
    apiKey: 'Disabled'
    publicNetworkAccess: 'Enabled'
    zoneRedundancy: 'Disabled'
    grafanaIntegrations: {
      azureMonitorWorkspaceIntegrations: [
        { azureMonitorWorkspaceResourceId: monitorWorkspace.id }
      ]
    }
  }
}

resource grafanaReader 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(monitorWorkspace.id, grafana.id, monitoringDataReaderRoleId)
  scope: monitorWorkspace
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', monitoringDataReaderRoleId)
    principalId: grafana.identity.principalId
    principalType: 'ServicePrincipal'
  }
}

resource grafanaAdmin 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(grafana.id, principalId, grafanaAdminRoleId)
  scope: grafana
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', grafanaAdminRoleId)
    principalId: principalId
  }
}

resource logAnalytics 'Microsoft.OperationalInsights/workspaces@2023-09-01' = {
  name: 'log-${resourceToken}'
  location: location
  tags: tags
  properties: {
    sku: { name: 'PerGB2018' }
    retentionInDays: 30
  }
}

resource appInsights 'Microsoft.Insights/components@2020-02-02' = {
  name: 'appi-${resourceToken}'
  location: location
  tags: tags
  kind: 'web'
  properties: {
    Application_Type: 'web'
    WorkspaceResourceId: logAnalytics.id
  }
}

resource acr 'Microsoft.ContainerRegistry/registries@2023-07-01' = {
  name: 'cr${resourceToken}'
  location: location
  tags: tags
  sku: { name: 'Basic' }
  properties: {
    adminUserEnabled: false
  }
}

resource aks 'Microsoft.ContainerService/managedClusters@2024-02-01' = {
  name: 'aks-${resourceToken}'
  location: location
  tags: tags
  identity: { type: 'SystemAssigned' }
  sku: {
    name: 'Base'
    tier: 'Free'
  }
  properties: {
    dnsPrefix: 'aks-${resourceToken}'
    azureMonitorProfile: {
      metrics: {
        enabled: true
      }
    }
    oidcIssuerProfile: {
      enabled: true
    }
    securityProfile: {
      workloadIdentity: {
        enabled: true
      }
    }
    agentPoolProfiles: [
      {
        name: 'system'
        mode: 'System'
        count: nodeCount
        vmSize: nodeVmSize
        osType: 'Linux'
        osSKU: 'AzureLinux'
        type: 'VirtualMachineScaleSets'
      }
    ]
    networkProfile: {
      networkPlugin: 'azure'
      networkPluginMode: 'overlay'
      loadBalancerSku: 'standard'
    }
    addonProfiles: {
      omsagent: {
        enabled: true
        config: {
          logAnalyticsWorkspaceResourceID: logAnalytics.id
          useAADAuth: 'true'
        }
      }
    }
  }
}

resource ordersIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: 'id-orders-${resourceToken}'
  location: location
  tags: tags
}

resource ordersFederation 'Microsoft.ManagedIdentity/userAssignedIdentities/federatedIdentityCredentials@2023-01-31' = {
  parent: ordersIdentity
  name: 'orders-aks'
  properties: {
    issuer: aks.properties.oidcIssuerProfile.issuerURL
    subject: 'system:serviceaccount:${appNamespace}:orders'
    audiences: ['api://AzureADTokenExchange']
  }
}

resource sqlServer 'Microsoft.Sql/servers@2023-08-01' = {
  name: 'sql-${resourceToken}'
  location: location
  tags: tags
  properties: {
    version: '12.0'
    minimalTlsVersion: '1.2'
    publicNetworkAccess: 'Enabled'
    administrators: {
      administratorType: 'ActiveDirectory'
      azureADOnlyAuthentication: true
      login: 'azd-schema-operator'
      sid: principalId
      tenantId: subscription().tenantId
    }
  }
}

// No broad Azure-services firewall rule: init-db.sh allows only AKS egress IPs.
resource sqlDatabase 'Microsoft.Sql/servers/databases@2023-08-01' = {
  parent: sqlServer
  name: 'orders'
  location: location
  tags: tags
  sku: {
    name: 'S0'
    tier: 'Standard'
    capacity: 10
  }
  properties: {
    maxSizeBytes: 2147483648
    zoneRedundant: false
    requestedBackupStorageRedundancy: 'Local'
  }
}

resource sqlDiagnostics 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'sql-to-log-analytics'
  scope: sqlDatabase
  properties: {
    workspaceId: logAnalytics.id
    logs: [
      { category: 'QueryStoreRuntimeStatistics', enabled: true }
      { category: 'QueryStoreWaitStatistics', enabled: true }
      { category: 'Errors', enabled: true }
      { category: 'Timeouts', enabled: true }
      { category: 'Blocks', enabled: true }
      { category: 'Deadlocks', enabled: true }
    ]
    metrics: [
      { category: 'AllMetrics', enabled: true }
    ]
  }
}

resource acrPull 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(acr.id, aks.id, acrPullRoleId)
  scope: acr
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', acrPullRoleId)
    principalId: aks.properties.identityProfile.kubeletidentity.objectId
    principalType: 'ServicePrincipal'
  }
}

// Container Insights: pod inventory, Kubernetes events and container logs into Log Analytics.
resource containerInsightsDcr 'Microsoft.Insights/dataCollectionRules@2022-06-01' = {
  name: 'MSCI-${location}-${aks.name}'
  location: location
  tags: tags
  kind: 'Linux'
  properties: {
    dataSources: {
      extensions: [
        {
          name: 'ContainerInsightsExtension'
          extensionName: 'ContainerInsights'
          streams: ['Microsoft-ContainerInsights-Group-Default']
          extensionSettings: {
            dataCollectionSettings: {
              interval: '1m'
              namespaceFilteringMode: 'Off'
              enableContainerLogV2: true
            }
          }
        }
      ]
    }
    destinations: {
      logAnalytics: [
        {
          name: 'ciworkspace'
          workspaceResourceId: logAnalytics.id
        }
      ]
    }
    dataFlows: [
      {
        streams: ['Microsoft-ContainerInsights-Group-Default']
        destinations: ['ciworkspace']
      }
    ]
  }
}

resource containerInsightsDcra 'Microsoft.Insights/dataCollectionRuleAssociations@2022-06-01' = {
  name: 'ContainerInsightsExtension'
  scope: aks
  properties: {
    dataCollectionRuleId: containerInsightsDcr.id
  }
}

resource prometheusDce 'Microsoft.Insights/dataCollectionEndpoints@2022-06-01' = {
  name: 'MSProm-${location}-${aks.name}'
  location: location
  tags: tags
  kind: 'Linux'
  properties: {
    networkAcls: { publicNetworkAccess: 'Enabled' }
  }
}

resource prometheusDcr 'Microsoft.Insights/dataCollectionRules@2022-06-01' = {
  name: 'MSProm-${location}-${aks.name}'
  location: location
  tags: tags
  kind: 'Linux'
  properties: {
    dataCollectionEndpointId: prometheusDce.id
    dataSources: {
      prometheusForwarder: [
        {
          name: 'prometheus'
          streams: ['Microsoft-PrometheusMetrics']
          labelIncludeFilter: {}
        }
      ]
    }
    destinations: {
      monitoringAccounts: [
        { name: 'metrics', accountResourceId: monitorWorkspace.id }
      ]
    }
    dataFlows: [
      { streams: ['Microsoft-PrometheusMetrics'], destinations: ['metrics'] }
    ]
  }
}

resource prometheusDcra 'Microsoft.Insights/dataCollectionRuleAssociations@2022-06-01' = {
  name: 'MSProm-${location}-${aks.name}'
  scope: aks
  properties: {
    dataCollectionRuleId: prometheusDcr.id
  }
}

resource prometheusPublisher 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(prometheusDcr.id, aks.id, metricsPublisherRoleId)
  scope: prometheusDcr
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', metricsPublisherRoleId)
    principalId: aks.properties.identityProfile.kubeletidentity.objectId
    principalType: 'ServicePrincipal'
  }
}

// Kubernetes audit logs let the agent see who ran kubectl changes.
resource aksDiagnostics 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'send-to-log-analytics'
  scope: aks
  properties: {
    workspaceId: logAnalytics.id
    logAnalyticsDestinationType: 'Dedicated'
    logs: [
      { category: 'kube-audit-admin', enabled: true }
      { category: 'kube-controller-manager', enabled: true }
      { category: 'kube-scheduler', enabled: true }
    ]
  }
}

var metricAlerts = [
  {
    name: 'sql-cpu'
    description: 'Orders SQL CPU exceeds 80 percent; inspect Query Store before scaling'
    scope: sqlDatabase.id
    namespace: 'Microsoft.Sql/servers/databases'
    metric: 'cpu_percent'
    aggregation: 'Average'
    operator: 'GreaterThan'
    threshold: 80
    severity: 2
    dimensions: []
  }
  {
    name: 'sql-workers'
    description: 'Orders SQL worker utilization exceeds 80 percent'
    scope: sqlDatabase.id
    namespace: 'Microsoft.Sql/servers/databases'
    metric: 'workers_percent'
    aggregation: 'Average'
    operator: 'GreaterThan'
    threshold: 80
    severity: 2
    dimensions: []
  }
  {
    name: 'failed-requests'
    description: 'Contoso Orders: more than 10 failed requests in 5 minutes'
    scope: appInsights.id
    namespace: 'microsoft.insights/components'
    metric: 'requests/failed'
    aggregation: 'Count'
    operator: 'GreaterThan'
    threshold: 10
    severity: 1
    dimensions: []
  }
  {
    name: 'slow-requests'
    description: 'Contoso Orders: average request duration above 2 seconds'
    scope: appInsights.id
    namespace: 'microsoft.insights/components'
    metric: 'requests/duration'
    aggregation: 'Average'
    operator: 'GreaterThan'
    threshold: 2000
    severity: 2
    dimensions: []
  }
  {
    name: 'pods-not-running'
    description: 'Pods in the ${appNamespace} namespace are Pending or Failed'
    scope: aks.id
    namespace: 'Microsoft.ContainerService/managedClusters'
    metric: 'kube_pod_status_phase'
    aggregation: 'Average'
    operator: 'GreaterThan'
    threshold: 0
    severity: 2
    dimensions: [
      { name: 'phase', operator: 'Include', values: ['Pending', 'Failed'] }
      { name: 'namespace', operator: 'Include', values: [appNamespace] }
    ]
  }
]

resource metricAlertRules 'Microsoft.Insights/metricAlerts@2018-03-01' = [
  for alert in metricAlerts: {
    name: 'alert-${alert.name}-${resourceToken}'
    location: 'global'
    tags: tags
    properties: {
      description: alert.description
      severity: alert.severity
      enabled: true
      scopes: [alert.scope]
      evaluationFrequency: 'PT1M'
      windowSize: 'PT5M'
      autoMitigate: true
      targetResourceType: alert.namespace
      criteria: {
        'odata.type': 'Microsoft.Azure.Monitor.SingleResourceMultipleMetricCriteria'
        allOf: [
          {
            criterionType: 'StaticThresholdCriterion'
            name: alert.metric
            metricName: alert.metric
            metricNamespace: alert.namespace
            operator: alert.operator
            threshold: alert.threshold
            timeAggregation: alert.aggregation
            dimensions: alert.dimensions
          }
        ]
      }
    }
  }
]

var logAlerts = [
  {
    name: 'orders-dependency-errors'
    description: 'Repeated SQL failures or catalog retry amplification in orders'
    severity: 2
    query: 'ContainerLogV2 | where PodNamespace == "${appNamespace}" and ContainerName == "orders" | where LogMessage has_any ("SQL report failed", "Failed to commit order to SQL", "Failed to read orders from SQL", "catalog_dependency") | summarize Failures=count() | where Failures > 10'
  }
  {
    name: 'pod-crashloop'
    description: 'Containers in ${appNamespace} are in CrashLoopBackOff or cannot pull their image'
    severity: 1
    query: 'KubePodInventory | where Namespace == "${appNamespace}" | where ContainerStatusReason in ("CrashLoopBackOff", "ImagePullBackOff", "ErrImagePull", "CreateContainerConfigError") | summarize by Name, ContainerName, ContainerStatusReason'
  }
  {
    name: 'pod-oomkilled'
    description: 'Containers in ${appNamespace} were OOMKilled'
    severity: 2
    query: 'KubePodInventory | where Namespace == "${appNamespace}" | where ContainerLastStatus has "OOMKilled" | summarize by Name, ContainerName'
  }
]

resource logAlertRules 'Microsoft.Insights/scheduledQueryRules@2023-12-01' = [
  for alert in logAlerts: {
    name: 'alert-${alert.name}-${resourceToken}'
    location: location
    tags: tags
    properties: {
      displayName: 'alert-${alert.name}-${resourceToken}'
      description: alert.description
      severity: alert.severity
      enabled: true
      scopes: [logAnalytics.id]
      evaluationFrequency: 'PT5M'
      windowSize: 'PT10M'
      autoMitigate: true
      criteria: {
        allOf: [
          {
            query: alert.query
            timeAggregation: 'Count'
            operator: 'GreaterThan'
            threshold: 0
            failingPeriods: {
              numberOfEvaluationPeriods: 1
              minFailingPeriodsToAlert: 1
            }
          }
        ]
      }
    }
  }
]

// Recording rules run in the Azure Monitor workspace; alerts query the recorded series, so rules stay short.
var promScopes = [monitorWorkspace.id, aks.id]
var promResolve = { autoResolved: true, timeToResolve: 'PT10M' }

resource prometheusRecordingRules 'Microsoft.AlertsManagement/prometheusRuleGroups@2023-03-01' = {
  name: 'prom-contoso-recording-${resourceToken}'
  location: location
  tags: tags
  properties: {
    description: 'Contoso service SLIs recorded from managed Prometheus'
    scopes: promScopes
    clusterName: aks.name
    enabled: true
    interval: 'PT1M'
    rules: [
      {
        record: 'contoso:http_requests:rate5m'
        expression: 'sum by (cluster, namespace, app) (rate(http_requests_total{namespace="${appNamespace}"}[5m]))'
      }
      {
        record: 'contoso:http_errors:rate5m'
        expression: 'sum by (cluster, namespace, app) (rate(http_requests_total{namespace="${appNamespace}", status="5xx"}[5m])) or on (cluster, namespace, app) (0 * sum by (cluster, namespace, app) (rate(http_requests_total{namespace="${appNamespace}"}[5m])))'
      }
      {
        record: 'contoso:http_error_ratio:rate5m'
        expression: '(sum by (cluster, namespace, app) (rate(http_requests_total{namespace="${appNamespace}", status="5xx"}[5m])) or on (cluster, namespace, app) (0 * sum by (cluster, namespace, app) (rate(http_requests_total{namespace="${appNamespace}"}[5m])))) / sum by (cluster, namespace, app) (rate(http_requests_total{namespace="${appNamespace}"}[5m]))'
      }
      {
        record: 'contoso:http_request_duration_seconds:p95_5m'
        expression: 'histogram_quantile(0.95, sum by (cluster, namespace, app, le) (rate(http_request_duration_seconds_bucket{namespace="${appNamespace}"}[5m])))'
      }
      {
        record: 'contoso:container_cpu_throttled:ratio_rate5m'
        expression: 'sum by (cluster, namespace, pod, container) (rate(container_cpu_cfs_throttled_periods_total{namespace="${appNamespace}", container!=""}[5m])) / sum by (cluster, namespace, pod, container) (rate(container_cpu_cfs_periods_total{namespace="${appNamespace}", container!=""}[5m]))'
      }
    ]
  }
}

resource prometheusAlertRules 'Microsoft.AlertsManagement/prometheusRuleGroups@2023-03-01' = {
  name: 'prom-contoso-alerts-${resourceToken}'
  location: location
  tags: tags
  properties: {
    description: 'Contoso Prometheus alerts for the SRE Agent'
    scopes: promScopes
    clusterName: aks.name
    enabled: true
    interval: 'PT1M'
    rules: [
      {
        alert: 'prom-http-error-rate'
        expression: 'contoso:http_error_ratio:rate5m > 0.05 and on (cluster, namespace, app) contoso:http_requests:rate5m > 0.1'
        for: 'PT3M'
        severity: 1
        annotations: {
          summary: '{{ $labels.app }} 5xx ratio above 5%'
          description: '{{ $labels.app }} in {{ $labels.namespace }} returns 5xx for {{ $value | humanizePercentage }} of requests (Prometheus http_requests_total).'
        }
        resolveConfiguration: promResolve
      }
      {
        alert: 'prom-http-latency-p95'
        expression: 'contoso:http_request_duration_seconds:p95_5m > 2'
        for: 'PT5M'
        severity: 2
        annotations: {
          summary: '{{ $labels.app }} p95 latency above 2s'
          description: '{{ $labels.app }} p95 request latency is {{ $value | humanizeDuration }} (Prometheus http_request_duration_seconds).'
        }
        resolveConfiguration: promResolve
      }
      {
        alert: 'prom-scrape-target-down'
        expression: 'up{namespace="${appNamespace}"} == 0'
        for: 'PT5M'
        severity: 2
        annotations: {
          summary: 'Prometheus cannot scrape {{ $labels.pod }}'
          description: 'The PodMonitor target {{ $labels.pod }} ({{ $labels.app }}) has failed scrapes for 5 minutes. Check whether the container is running and /metrics responds.'
        }
        resolveConfiguration: promResolve
      }
      {
        alert: 'prom-container-restarts'
        expression: 'increase(kube_pod_container_status_restarts_total{namespace="${appNamespace}"}[15m]) > 2'
        for: 'PT1M'
        severity: 2
        annotations: {
          summary: '{{ $labels.container }} in {{ $labels.pod }} is restarting'
          description: '{{ $labels.container }} restarted {{ $value }} times in 15 minutes. Check kube_pod_container_status_last_terminated_reason and container logs.'
        }
        resolveConfiguration: promResolve
      }
      {
        alert: 'prom-cpu-throttling'
        expression: 'contoso:container_cpu_throttled:ratio_rate5m > 0.25'
        for: 'PT10M'
        severity: 2
        annotations: {
          summary: '{{ $labels.container }} in {{ $labels.pod }} is CPU throttled'
          description: '{{ $value | humanizePercentage }} of CFS periods are throttled. Compare the CPU limit with actual usage before scaling nodes.'
        }
        resolveConfiguration: promResolve
      }
      {
        alert: 'prom-hpa-maxed'
        expression: 'kube_horizontalpodautoscaler_status_current_replicas{namespace="${appNamespace}"} >= on (cluster, namespace, horizontalpodautoscaler) kube_horizontalpodautoscaler_spec_max_replicas{namespace="${appNamespace}"}'
        for: 'PT10M'
        severity: 2
        annotations: {
          summary: 'HPA {{ $labels.horizontalpodautoscaler }} is at maxReplicas'
          description: 'HPA {{ $labels.horizontalpodautoscaler }} has run at its replica ceiling for 10 minutes; it cannot add capacity.'
        }
        resolveConfiguration: promResolve
      }
    ]
  }
}

output aksName string = aks.name
output acrLoginServer string = acr.properties.loginServer
output appInsightsConnectionString string = appInsights.properties.ConnectionString
output appInsightsName string = appInsights.name
output logAnalyticsName string = logAnalytics.name
output sqlServerFqdn string = sqlServer.properties.fullyQualifiedDomainName
output sqlServerName string = sqlServer.name
output sqlDatabaseName string = sqlDatabase.name
output ordersIdentityClientId string = ordersIdentity.properties.clientId
output ordersIdentityPrincipalId string = ordersIdentity.properties.principalId
output monitorWorkspaceName string = monitorWorkspace.name
output monitorWorkspaceId string = monitorWorkspace.id
output prometheusQueryEndpoint string = monitorWorkspace.properties.metrics.prometheusQueryEndpoint
output grafanaName string = grafana.name
output grafanaEndpoint string = grafana.properties.endpoint
