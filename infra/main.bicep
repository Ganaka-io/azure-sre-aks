targetScope = 'subscription'

@minLength(1)
@maxLength(64)
@description('Name of the azd environment, used to name resources.')
param environmentName string

@minLength(1)
@description('Azure region for all resources.')
param location string

@description('VM size for the AKS node pool.')
param nodeVmSize string = 'Standard_D2s_v5'

@description('Number of AKS nodes.')
param nodeCount int = 2

@description('Microsoft Entra object ID of the operator who initializes the SQL schema.')
param principalId string

var tags = { 'azd-env-name': environmentName }
var resourceToken = toLower(uniqueString(subscription().id, environmentName, location))

resource rg 'Microsoft.Resources/resourceGroups@2024-03-01' = {
  name: 'rg-${environmentName}'
  location: location
  tags: tags
}

module resources 'resources.bicep' = {
  name: 'resources'
  scope: rg
  params: {
    location: location
    tags: tags
    resourceToken: resourceToken
    nodeVmSize: nodeVmSize
    nodeCount: nodeCount
    principalId: principalId
  }
}

output AZURE_LOCATION string = location
output RESOURCE_GROUP string = rg.name
output AZURE_AKS_CLUSTER_NAME string = resources.outputs.aksName
output AZURE_CONTAINER_REGISTRY_ENDPOINT string = resources.outputs.acrLoginServer
output APPLICATIONINSIGHTS_CONNECTION_STRING string = resources.outputs.appInsightsConnectionString
output APPLICATIONINSIGHTS_NAME string = resources.outputs.appInsightsName
output LOG_ANALYTICS_WORKSPACE_NAME string = resources.outputs.logAnalyticsName
output SQL_SERVER string = resources.outputs.sqlServerFqdn
output SQL_SERVER_NAME string = resources.outputs.sqlServerName
output SQL_DATABASE string = resources.outputs.sqlDatabaseName
output ORDERS_IDENTITY_CLIENT_ID string = resources.outputs.ordersIdentityClientId
output ORDERS_IDENTITY_PRINCIPAL_ID string = resources.outputs.ordersIdentityPrincipalId
output AZURE_MONITOR_WORKSPACE_NAME string = resources.outputs.monitorWorkspaceName
output AZURE_MONITOR_WORKSPACE_ID string = resources.outputs.monitorWorkspaceId
output PROMETHEUS_QUERY_ENDPOINT string = resources.outputs.prometheusQueryEndpoint
output AZURE_GRAFANA_NAME string = resources.outputs.grafanaName
output AZURE_GRAFANA_ENDPOINT string = resources.outputs.grafanaEndpoint
