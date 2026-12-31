// Sets an Entra principal as administrator of a PostgreSQL Flexible Server.
// A separate module because the administrator resource name must be the principal's object ID.

param serverName string
param principalId string
param principalName string
param tenantId string

@allowed(['ServicePrincipal', 'User', 'Group'])
param principalType string = 'ServicePrincipal'

resource server 'Microsoft.DBforPostgreSQL/flexibleServers@2024-08-01' existing = {
  name: serverName
}

resource admin 'Microsoft.DBforPostgreSQL/flexibleServers/administrators@2024-08-01' = {
  parent: server
  name: principalId
  properties: {
    principalType: principalType
    principalName: principalName
    tenantId: tenantId
  }
}
