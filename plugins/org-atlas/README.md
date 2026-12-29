# Org Atlas Plugin

Connects your AI agent to a running [Org Atlas](../../README.md) MCP server so it can:
- Discover who owns or knows a service/domain before pinging teammates async
- Browse the org chart and teammate contact preferences
- Submit concise, `inferred` responsibility updates based on your work

## Setup

1. Start your local or team Org Atlas server (`uv run org-atlas serve`).
2. Mint a personal bearer token:
   ```bash
   uv run org-atlas token create --handle <your-handle> --label "My IDE"
   ```
3. Configure these environment variables when enabling the plugin:
   - `ORG_ATLAS_URL`: e.g. `http://127.0.0.1:8765/mcp`
   - `ORG_ATLAS_TOKEN`: the token printed in step 2
