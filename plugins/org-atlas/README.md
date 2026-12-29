# Org Atlas Plugin

This bundle provides an example MCP connection, agent skill, and guidance for
using a running [Org Atlas](../../README.md) server. Your client must support
the bundle's configuration format and Streamable HTTP MCP; setup and variable
substitution depend on the client.

## Setup

1. Start the server with `org-atlas serve` (or `uv run org-atlas serve` from
   a configured source checkout).
2. Create a personal token with
   `org-atlas token create --handle YOUR_HANDLE --label "My IDE"`.
   Save the printed token securely.
3. Configure `ORG_ATLAS_URL` as `http://127.0.0.1:8765/mcp` and
   `ORG_ATLAS_TOKEN` as the token in your client's environment. Adjust
   `mcp_config.json` if your client uses a different configuration format.
4. Enable the plugin according to your client's instructions. Ask it to look up
   an owner or show an org chart to verify the connection.

Never commit a real token. The included skill recommends short, non-sensitive
summaries for inferred updates and reserves confirmation for an explicit user
request. The client decides whether and when to follow those instructions.
