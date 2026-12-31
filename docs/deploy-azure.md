# Deploying Org Atlas on Azure

This guide deploys Org Atlas to **Azure Container Apps** with a **user-assigned Managed Identity**.
No secrets are needed for Azure services: the identity calls Microsoft Entra ID, Microsoft Graph,
Azure Database for PostgreSQL, Azure AI Search, Azure OpenAI, and Azure DevOps.

What [`deploy/azure/main.bicep`](../deploy/azure/main.bicep) creates:

| Resource | Purpose |
| --- | --- |
| User-assigned managed identity | One identity for the server and the sync jobs (`AZURE_CLIENT_ID` is set for `DefaultAzureCredential`) |
| Log Analytics + Application Insights | Container logs and Org Atlas OpenTelemetry metrics/traces (`ORG_ATLAS_TELEMETRY_EXPORTER=azure_monitor`) |
| Container Apps environment + app | `org-atlas serve` with HTTPS ingress, `/health` probes, and `ORG_ATLAS_ALLOWED_HOSTS` set to the app FQDN |
| Container Apps Jobs | One scheduled `org-atlas sync <connector>` job per entry in `syncConnectors` |
| PostgreSQL Flexible Server | Entra-only auth (password auth disabled); the managed identity is the Entra admin, and `VECTOR` is allowed in `azure.extensions` |
| Role assignments (optional) | Search Index Data Contributor + Search Service Contributor on AI Search, Cognitive Services OpenAI User on Azure OpenAI, AcrPull on ACR |

## Prerequisites

- Azure CLI 2.60+ with Bicep (`az bicep install`)
- A resource group: `az group create -n org-atlas-rg -l westeurope`
- Optional: an Azure Container Registry, an Azure AI Search service, and an Azure OpenAI resource with an embedding deployment, all in the **same resource group**

## 1. Build and push the image

```bash
az acr build -r <registry> -t org-atlas:0.2.0 .
```

Or build it locally with `docker build -t <registry>.azurecr.io/org-atlas:0.2.0 .` and push it.
To build an image with fewer extras, set `--build-arg EXTRAS="postgres,azure,oidc"`.

## 2. Register the API in Entra ID

Clients (MCP hosts, agents, scripts) sign users in and send access tokens for this app.

```bash
az ad app create --display-name "Org Atlas API" --sign-in-audience AzureADMyOrg
APP_ID=<appId from the output>
az ad app update --id $APP_ID --identifier-uris "api://$APP_ID"
# Org Atlas validates v2.0 tokens (audience = client ID)
az rest --method PATCH --uri "https://graph.microsoft.com/v1.0/applications(appId='$APP_ID')" \
  --body '{"api":{"requestedAccessTokenVersion":2}}'
```

In the portal, go to **Expose an API** and add a scope such as `access_as_user`, then grant your client apps access to it.
The caller's handle comes from `preferred_username` (the UPN). This matches the handles that the Microsoft Graph sync creates.

## 3. Deploy

```bash
cp deploy/azure/main.example.bicepparam deploy/azure/main.local.bicepparam   # edit values
az deployment group create -g org-atlas-rg \
  -f deploy/azure/main.bicep -p deploy/azure/main.local.bicepparam
```

The outputs include `appUrl`, `mcpEndpoint`, `identityPrincipalId`, and the names of the sync jobs.

## 4. Grant Microsoft Graph permissions to the identity

Bicep cannot easily grant Graph *application* permissions. Run this once as a Privileged Role Administrator or Global Administrator:

```bash
MI_ID=<identityPrincipalId output>
GRAPH_SP=$(az ad sp show --id 00000003-0000-0000-c000-000000000000 --query id -o tsv)
for PERM in User.Read.All; do   # add MailboxSettings.Read for ORG_ATLAS_AZURE_GRAPH_INCLUDE_TIMEZONE
  ROLE=$(az ad sp show --id 00000003-0000-0000-c000-000000000000 \
    --query "appRoles[?value=='$PERM'].id" -o tsv)
  az rest --method POST \
    --uri "https://graph.microsoft.com/v1.0/servicePrincipals/$MI_ID/appRoleAssignments" \
    --body "{\"principalId\":\"$MI_ID\",\"resourceId\":\"$GRAPH_SP\",\"appRoleId\":\"$ROLE\"}"
done
```

## 5. Optional connector setup

- **Azure DevOps:** set `azureDevOpsOrgUrl` and add `azure_devops` to `syncConnectors`. In Azure DevOps, open
  **Organization settings → Users**, add the managed identity (search for its name), and give it Basic access and
  Reader permissions on the projects. No PAT is needed.
- **Jira:** set `jiraBaseUrl`, `jiraApiVersion` (`3` for Cloud, `2` for Data Center/Server), `jiraEmail` (Cloud), and
  `jiraApiToken` (stored as a Container Apps secret), then add `jira` to `syncConnectors`.
  Jira Cloud usually hides email addresses, so map account IDs to handles with `ORG_ATLAS_IDENTITY_MAP`
  (add it to the job's environment variables).

## 6. Azure-native retrieval (optional)

Set `searchServiceName` and `openAiAccountName` to switch from pgvector to **Azure AI Search** hybrid retrieval
(BM25 + vectors + semantic ranker), with embeddings from **Azure OpenAI**:

- Postgres remains the system of record, and Azure AI Search is a derived index.
  Run `org-atlas reindex` (for example with `az containerapp job start` or a one-off job) after you switch.
- `searchIntegratedVectorization=true` adds an Azure OpenAI vectorizer to the index, so query text is embedded inside
  Azure AI Search. Documents are still embedded by Org Atlas with the same deployment. Turn on the search service's
  **system-assigned identity** first; the template then grants it Cognitive Services OpenAI User.
- If the semantic ranker isn't enabled on your tier, Org Atlas falls back to non-semantic hybrid queries
  (`ORG_ATLAS_AZURE_SEARCH_SEMANTIC_FALLBACK=true`).

## 7. First run

```bash
az containerapp job start -g org-atlas-rg -n orgatlas-sync-microsoft-graph   # initial org chart
curl https://<appUrl>/health
```

Point MCP clients at `<mcpEndpoint>` and have them send Entra access tokens for `api://<APP_ID>/access_as_user`.

## Operations

- **Telemetry:** in Application Insights, look for the metrics `org_atlas.mcp.tool.duration` (per tool and outcome),
  `org_atlas.auth.failures` (per provider and reason), and `org_atlas.search.sync_errors` (dual-write failures between Postgres and the search index).
- **Networking:** the template allows Azure services through the Postgres firewall so setup stays simple. For production,
  use VNet integration (a Container Apps environment with a custom VNet and a Postgres private endpoint) and disable public access.
- **Scaling:** the app scales between 1 and 3 replicas. All state lives in Postgres or AI Search, so replicas are stateless.
- **Token lifetime:** Entra tokens for Postgres are only checked when a connection opens. Org Atlas reconnects with a fresh token
  after a connection closes.
