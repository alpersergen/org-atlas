using 'main.bicep'

// Copy to main.local.bicepparam (git-ignored by convention) and fill in your values.
param image = 'myregistry.azurecr.io/org-atlas:0.2.0'
param containerRegistryName = 'myregistry'
param apiClientId = '00000000-0000-0000-0000-000000000000'

// Optional Azure-native retrieval (existing resources in the same resource group)
param searchServiceName = ''
param openAiAccountName = ''
param openAiEmbeddingDeployment = 'text-embedding-3-small'
param searchIntegratedVectorization = false

param syncConnectors = ['microsoft_graph']
param syncCron = '0 2 * * *'
param azureDevOpsOrgUrl = ''
param jiraBaseUrl = ''
