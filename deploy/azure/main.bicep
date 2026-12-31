// Org Atlas on Azure Container Apps with a zero-secret user-assigned Managed Identity.
//
// Deploys: managed identity, Log Analytics + Application Insights, Container Apps environment,
// the Org Atlas Container App (MCP + REST), scheduled `org-atlas sync <connector>` jobs, and
// Azure Database for PostgreSQL Flexible Server (Entra-only auth, pgvector allow-listed).
// Optionally grants the identity access to an existing Azure AI Search service, Azure OpenAI
// resource, and Azure Container Registry in the same resource group.
//
// See docs/deploy-azure.md for the end-to-end guide (including the Microsoft Graph grant).

targetScope = 'resourceGroup'

@description('Azure region for all resources.')
param location string = resourceGroup().location

@description('Short prefix used to name resources.')
@minLength(3)
@maxLength(16)
param namePrefix string = 'orgatlas'

@description('Container image, e.g. myregistry.azurecr.io/org-atlas:0.2.0.')
param image string

@description('Optional existing Azure Container Registry name (same resource group) to pull the image with the managed identity.')
param containerRegistryName string = ''

@description('Entra tenant that issues user tokens for the MCP/REST API.')
param tenantId string = tenant().tenantId

@description('Client ID (application ID) of the Entra app registration that represents the Org Atlas API (token audience).')
param apiClientId string

@description('Optional existing Azure AI Search service name (same resource group). Empty = use pgvector search in Postgres.')
param searchServiceName string = ''

@description('Use the Azure AI Search Azure OpenAI vectorizer for query-time embeddings (requires openAiAccountName).')
param searchIntegratedVectorization bool = false

@description('Optional existing Azure OpenAI / Foundry account name (same resource group) for embeddings.')
param openAiAccountName string = ''

@description('Azure OpenAI embedding deployment name.')
param openAiEmbeddingDeployment string = 'text-embedding-3-small'

@description('Embedding model behind the deployment (used by the integrated vectorizer).')
@allowed(['text-embedding-3-small', 'text-embedding-3-large', 'text-embedding-ada-002'])
param openAiEmbeddingModel string = 'text-embedding-3-small'

@description('Embedding dimensions stored in pgvector / Azure AI Search when Azure OpenAI is used.')
param embeddingDimensions int = 1536

@description('PostgreSQL Flexible Server compute SKU.')
param postgresSkuName string = 'Standard_B1ms'

@description('PostgreSQL Flexible Server tier matching the SKU.')
@allowed(['Burstable', 'GeneralPurpose', 'MemoryOptimized'])
param postgresTier string = 'Burstable'

@description('Connectors to run as scheduled Container Apps Jobs (microsoft_graph, azure_devops, jira).')
param syncConnectors array = ['microsoft_graph']

@description('Cron schedule (UTC) for the sync jobs.')
param syncCron string = '0 2 * * *'

@description('Azure DevOps organization URL for the azure_devops connector, e.g. https://dev.azure.com/contoso.')
param azureDevOpsOrgUrl string = ''

@description('Jira base URL for the jira connector.')
param jiraBaseUrl string = ''

@description('Jira Cloud account email (with jiraApiToken).')
param jiraEmail string = ''

@description('Jira Cloud API token or Data Center PAT. Stored as a Container Apps secret.')
@secure()
param jiraApiToken string = ''

@description('Jira REST API version: 3 = Cloud, 2 = Data Center / Server.')
@allowed(['2', '3'])
param jiraApiVersion string = '3'

var suffix = uniqueString(resourceGroup().id, namePrefix)
var appName = '${namePrefix}-app'
var databaseName = 'orgatlas'
var useSearch = !empty(searchServiceName)
var useOpenAi = !empty(openAiAccountName)
var useRegistry = !empty(containerRegistryName)
var useJira = !empty(jiraBaseUrl)
var useJiraToken = useJira && !empty(jiraApiToken)

// Built-in role definition IDs
var roles = {
  searchIndexDataContributor: '8ebe5a00-799e-43f5-93ac-243d3dce84a7'
  searchServiceContributor: '7ca78c08-252a-4471-8644-bb5ff32d4ba0'
  cognitiveServicesOpenAiUser: '5e0bd9bd-7b93-4f28-af87-19fc36ad61bd'
  acrPull: '7f951dda-4ed3-4680-a7ca-43fe172d538d'
}

resource identity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: '${namePrefix}-id'
  location: location
}

resource logs 'Microsoft.OperationalInsights/workspaces@2023-09-01' = {
  name: '${namePrefix}-logs-${suffix}'
  location: location
  properties: {
    sku: { name: 'PerGB2018' }
    retentionInDays: 30
  }
}

resource appInsights 'Microsoft.Insights/components@2020-02-02' = {
  name: '${namePrefix}-ai-${suffix}'
  location: location
  kind: 'web'
  properties: {
    Application_Type: 'web'
    WorkspaceResourceId: logs.id
  }
}

resource postgres 'Microsoft.DBforPostgreSQL/flexibleServers@2024-08-01' = {
  name: '${namePrefix}-pg-${suffix}'
  location: location
  sku: {
    name: postgresSkuName
    tier: postgresTier
  }
  properties: {
    version: '16'
    storage: { storageSizeGB: 32 }
    authConfig: {
      activeDirectoryAuth: 'Enabled'
      passwordAuth: 'Disabled'
      tenantId: tenantId
    }
    network: { publicNetworkAccess: 'Enabled' }
    highAvailability: { mode: 'Disabled' }
  }
}

resource postgresVectorExtension 'Microsoft.DBforPostgreSQL/flexibleServers/configurations@2024-08-01' = {
  parent: postgres
  name: 'azure.extensions'
  properties: {
    value: 'VECTOR'
    source: 'user-override'
  }
}

// Allows connections from Azure services (Container Apps). Use VNet integration for private access.
resource postgresAllowAzure 'Microsoft.DBforPostgreSQL/flexibleServers/firewallRules@2024-08-01' = {
  parent: postgres
  name: 'AllowAzureServices'
  properties: {
    startIpAddress: '0.0.0.0'
    endIpAddress: '0.0.0.0'
  }
  dependsOn: [postgresVectorExtension]
}

resource postgresDb 'Microsoft.DBforPostgreSQL/flexibleServers/databases@2024-08-01' = {
  parent: postgres
  name: databaseName
  dependsOn: [postgresAllowAzure]
}

// The managed identity is the Entra administrator, so Org Atlas can CREATE EXTENSION vector and its tables.
module postgresAdmin 'postgres-admin.bicep' = {
  name: '${namePrefix}-pg-admin'
  params: {
    serverName: postgres.name
    principalId: identity.properties.principalId
    principalName: identity.name
    tenantId: tenantId
  }
  dependsOn: [postgresDb]
}

resource search 'Microsoft.Search/searchServices@2023-11-01' existing = if (useSearch) {
  name: useSearch ? searchServiceName : 'unused'
}

resource openAi 'Microsoft.CognitiveServices/accounts@2023-05-01' existing = if (useOpenAi) {
  name: useOpenAi ? openAiAccountName : 'unused'
}

resource registry 'Microsoft.ContainerRegistry/registries@2023-07-01' existing = if (useRegistry) {
  name: useRegistry ? containerRegistryName : 'unused'
}

resource searchDataRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (useSearch) {
  name: guid(resourceGroup().id, searchServiceName, identity.id, roles.searchIndexDataContributor)
  scope: search
  properties: {
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.searchIndexDataContributor)
  }
}

resource searchServiceRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (useSearch) {
  name: guid(resourceGroup().id, searchServiceName, identity.id, roles.searchServiceContributor)
  scope: search
  properties: {
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.searchServiceContributor)
  }
}

resource openAiRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (useOpenAi) {
  name: guid(resourceGroup().id, openAiAccountName, identity.id, roles.cognitiveServicesOpenAiUser)
  scope: openAi
  properties: {
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.cognitiveServicesOpenAiUser)
  }
}

// The integrated vectorizer calls Azure OpenAI as the search service's system-assigned identity.
resource searchToOpenAiRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (useSearch && useOpenAi && searchIntegratedVectorization) {
  name: guid(resourceGroup().id, searchServiceName, openAiAccountName, roles.cognitiveServicesOpenAiUser)
  scope: openAi
  properties: {
    principalId: search!.identity.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.cognitiveServicesOpenAiUser)
  }
}

resource acrPullRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (useRegistry) {
  name: guid(resourceGroup().id, containerRegistryName, identity.id, roles.acrPull)
  scope: registry
  properties: {
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.acrPull)
  }
}

resource environment 'Microsoft.App/managedEnvironments@2024-03-01' = {
  name: '${namePrefix}-env'
  location: location
  properties: {
    appLogsConfiguration: {
      destination: 'log-analytics'
      logAnalyticsConfiguration: {
        customerId: logs.properties.customerId
        sharedKey: logs.listKeys().primarySharedKey
      }
    }
  }
}

var appFqdn = '${appName}.${environment.properties.defaultDomain}'

var secrets = concat(
  [{ name: 'appinsights-connection-string', value: appInsights.properties.ConnectionString }],
  useJiraToken ? [{ name: 'jira-token', value: jiraApiToken }] : []
)

var registries = useRegistry ? [{ server: registry!.properties.loginServer, identity: identity.id }] : []

var baseEnv = concat(
  [
    // DefaultAzureCredential picks the user-assigned identity via AZURE_CLIENT_ID.
    { name: 'AZURE_CLIENT_ID', value: identity.properties.clientId }
    { name: 'ORG_ATLAS_AUTH_PROVIDER', value: 'azure_entra' }
    { name: 'ORG_ATLAS_AZURE_TENANT_ID', value: tenantId }
    { name: 'ORG_ATLAS_AZURE_CLIENT_ID', value: apiClientId }
    { name: 'ORG_ATLAS_ALLOWED_HOSTS', value: appFqdn }
    { name: 'ORG_ATLAS_STORAGE_PROVIDER', value: 'postgres' }
    {
      name: 'ORG_ATLAS_POSTGRES_DSN'
      value: 'host=${postgres.properties.fullyQualifiedDomainName} dbname=${databaseName} user=${identity.name}'
    }
    { name: 'ORG_ATLAS_POSTGRES_USE_ENTRA_AUTH', value: 'true' }
    { name: 'ORG_ATLAS_TELEMETRY_EXPORTER', value: 'azure_monitor' }
    { name: 'APPLICATIONINSIGHTS_CONNECTION_STRING', secretRef: 'appinsights-connection-string' }
    { name: 'ORG_ATLAS_SEARCH_PROVIDER', value: useSearch ? 'azure_ai_search' : 'store' }
    { name: 'ORG_ATLAS_EMBEDDING_PROVIDER', value: useOpenAi ? 'azure_openai' : 'local' }
    { name: 'ORG_ATLAS_EMBEDDING_DIMENSIONS', value: string(useOpenAi ? embeddingDimensions : 256) }
  ],
  useSearch
    ? [
        { name: 'ORG_ATLAS_AZURE_SEARCH_ENDPOINT', value: 'https://${searchServiceName}.search.windows.net' }
        {
          name: 'ORG_ATLAS_AZURE_SEARCH_INTEGRATED_VECTORIZATION'
          value: string(searchIntegratedVectorization && useOpenAi)
        }
      ]
    : [],
  useOpenAi
    ? [
        { name: 'ORG_ATLAS_AZURE_OPENAI_ENDPOINT', value: openAi!.properties.endpoint }
        { name: 'ORG_ATLAS_AZURE_OPENAI_EMBEDDING_DEPLOYMENT', value: openAiEmbeddingDeployment }
        { name: 'ORG_ATLAS_AZURE_OPENAI_EMBEDDING_MODEL', value: openAiEmbeddingModel }
      ]
    : []
)

var syncEnv = concat(
  baseEnv,
  !empty(azureDevOpsOrgUrl) ? [{ name: 'ORG_ATLAS_AZURE_DEVOPS_ORG_URL', value: azureDevOpsOrgUrl }] : [],
  useJira
    ? [
        { name: 'ORG_ATLAS_JIRA_BASE_URL', value: jiraBaseUrl }
        { name: 'ORG_ATLAS_JIRA_API_VERSION', value: jiraApiVersion }
      ]
    : [],
  useJira && !empty(jiraEmail) ? [{ name: 'ORG_ATLAS_JIRA_EMAIL', value: jiraEmail }] : [],
  useJiraToken
    ? [
        {
          name: jiraApiVersion == '3' ? 'ORG_ATLAS_JIRA_API_TOKEN' : 'ORG_ATLAS_JIRA_BEARER_TOKEN'
          secretRef: 'jira-token'
        }
      ]
    : []
)

resource app 'Microsoft.App/containerApps@2024-03-01' = {
  name: appName
  location: location
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: { '${identity.id}': {} }
  }
  properties: {
    managedEnvironmentId: environment.id
    configuration: {
      ingress: {
        external: true
        targetPort: 8765
        transport: 'auto'
        allowInsecure: false
      }
      secrets: secrets
      registries: registries
    }
    template: {
      containers: [
        {
          name: 'org-atlas'
          image: image
          args: ['serve']
          env: baseEnv
          resources: { cpu: json('0.5'), memory: '1Gi' }
          probes: [
            {
              type: 'Liveness'
              httpGet: { path: '/health', port: 8765 }
              periodSeconds: 30
            }
            {
              type: 'Readiness'
              httpGet: { path: '/health', port: 8765 }
              periodSeconds: 10
            }
          ]
        }
      ]
      scale: {
        minReplicas: 1
        maxReplicas: 3
      }
    }
  }
  dependsOn: [postgresAdmin, acrPullRole]
}

resource syncJobs 'Microsoft.App/jobs@2024-03-01' = [
  for connector in syncConnectors: {
    name: take('${namePrefix}-sync-${replace(connector, '_', '-')}', 32)
    location: location
    identity: {
      type: 'UserAssigned'
      userAssignedIdentities: { '${identity.id}': {} }
    }
    properties: {
      environmentId: environment.id
      configuration: {
        triggerType: 'Schedule'
        replicaTimeout: 3600
        replicaRetryLimit: 1
        scheduleTriggerConfig: {
          cronExpression: syncCron
          parallelism: 1
          replicaCompletionCount: 1
        }
        secrets: secrets
        registries: registries
      }
      template: {
        containers: [
          {
            name: 'sync'
            image: image
            args: ['sync', connector]
            env: syncEnv
            resources: { cpu: json('0.5'), memory: '1Gi' }
          }
        ]
      }
    }
    dependsOn: [postgresAdmin, acrPullRole]
  }
]

output appUrl string = 'https://${app.properties.configuration.ingress.fqdn}'
output mcpEndpoint string = 'https://${app.properties.configuration.ingress.fqdn}/mcp'
output identityName string = identity.name
output identityPrincipalId string = identity.properties.principalId
output identityClientId string = identity.properties.clientId
output postgresHost string = postgres.properties.fullyQualifiedDomainName
output syncJobNames array = [for (connector, i) in syncConnectors: syncJobs[i].name]
