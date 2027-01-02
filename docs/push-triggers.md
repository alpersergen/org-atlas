# Push Triggers (Optional)

In addition to scheduled pulls (`org-atlas sync ...`) and ad-hoc MCP calls, Org Atlas supports **three optional push-trigger workflows** so responsibility knowledge stays fresh automatically.

Every push-triggered update is:
- Recorded as **`inferred`** (never silently overwriting `verified` ownership).
- Tagged with a visible **`source` label** (surfaced as `latest_source` in the Web UI, REST API, and MCP tools).
- Deduplicated by **`(source, reference_ref)`** so retries and replays are safe.

---

## 1. CI/CD PR-Merge REST API (`ci:pr_merge`)

Recommended as the primary team-wide trigger: fires only on merged PRs (no WIP noise, no local developer setup).

### Endpoints

Both require `Authorization: Bearer <token>` (use a dedicated service token or Entra ID token):

- **`POST /api/responsibilities`** — record a single inferred responsibility update with a custom `source` label (`201` on insert, `200` with `deduplicated: true` on replay).
- **`POST /api/responsibilities/pr-merge`** — record `maintains` for the PR author and `reviews` for approving reviewers in one call (always returns `200` with `recorded` and `skipped` arrays).

### GitHub Actions example

```yaml
name: Notify Org Atlas on PR merge

on:
  pull_request:
    types: [closed]
    branches: [main]

jobs:
  org-atlas:
    if: github.event.pull_request.merged == true
    runs-on: ubuntu-latest
    steps:
      - name: Record merged PR in Org Atlas
        env:
          ORG_ATLAS_URL: ${{ secrets.ORG_ATLAS_URL }}
          ORG_ATLAS_TOKEN: ${{ secrets.ORG_ATLAS_TOKEN }}
        run: |
          jq -n \
            --arg repo "${{ github.repository }}" \
            --arg pr "${{ github.event.pull_request.number }}" \
            --arg title "${{ github.event.pull_request.title }}" \
            --arg author "${{ github.event.pull_request.user.login }}" \
            '{repo: $repo, pr_number: $pr, title: $title, author_handle: $author, source: "ci:pr_merge"}' \
          | curl -fsSL -X POST "$ORG_ATLAS_URL/api/responsibilities/pr-merge" \
            -H "Authorization: Bearer $ORG_ATLAS_TOKEN" \
            -H "Content-Type: application/json" \
            -d @-
```

### Azure Pipelines example

```yaml
steps:
  - script: |
      curl -fsSL -X POST "$(ORG_ATLAS_URL)/api/responsibilities/pr-merge" \
        -H "Authorization: Bearer $(ORG_ATLAS_TOKEN)" \
        -H "Content-Type: application/json" \
        -d "{
          \"repo\": \"$(Build.Repository.Name)\",
          \"pr_number\": \"$(Build.BuildId)\",
          \"title\": \"$(Build.SourceVersionMessage)\",
          \"author_handle\": \"$(Build.RequestedForEmail)\",
          \"source\": \"ci:pr_merge\"
        }"
    displayName: Notify Org Atlas
    condition: and(succeeded(), eq(variables['Build.SourceBranch'], 'refs/heads/main'))
```

---

## 2. Git Pre-Commit / Pre-Push Hooks (`git_hook:pre_commit`, `git_hook:pre_push`)

Optional local git hooks that submit a concise, secret-free summary built strictly from git metadata (repo name, branch, commit subject, changed file areas — **never raw diff or file contents**). Hooks **fail open** by default so being offline or missing a token never blocks your commit or push.

### Option A: Built-in installer

```bash
export ORG_ATLAS_URL=http://127.0.0.1:8765
export ORG_ATLAS_TOKEN=oa_...

# Install pre-commit hook (label defaults to git_hook:pre_commit)
org-atlas hook install --hook pre-commit

# Or install pre-push hook with a custom label
org-atlas hook install --hook pre-push --label team_hook:backend

# Remove a managed hook (never deletes third-party hooks)
org-atlas hook uninstall --hook pre-commit

# Scan and push ADRs (.md), .org-atlas.json, and internal dependencies from CI
org-atlas scan . --url "$ORG_ATLAS_URL" --token "$ORG_ATLAS_TOKEN"
```

`org-atlas hook submit` also scans and syncs repo ADRs and interactions when
present (pass `--no-sync-repo` to disable).

Pass `ORG_ATLAS_SKIP_HOOK=1` to bypass the hook for a single command.

### Option B: `pre-commit` framework

This repo ships [`.pre-commit-hooks.yaml`](../.pre-commit-hooks.yaml). Add to your `.pre-commit-config.yaml`:

```yaml
repos:
  - repo: https://github.com/alpersergen/org-atlas
    rev: <latest-tag>
    hooks:
      - id: org-atlas-pre-commit   # stages: [pre-commit], label: git_hook:pre_commit
      # or:
      - id: org-atlas-pre-push     # stages: [pre-push], label: git_hook:pre_push
```

### Passing an explicit summary

If you (or an agent) want to send a custom summary manually:

```bash
org-atlas hook submit --label agent_pre_push --summary "Refactored webhook retry backoff and dead-letter queue alerts."
```

---

## 3. Agent Pre-Push Summary Hook (`agent_pre_push`)

Prompts your AI coding agent right before `git push` to write a **1–2 sentence, secret-free summary** of what it worked on and log it via `propose_responsibility(source="agent_pre_push")` (or `org-atlas hook submit --label agent_pre_push --summary "..."`).

- **One-nudge fail-open:** The hook only nudges once per `HEAD` commit SHA. If the agent logs the update, the retry pushes immediately. If Org Atlas is unavailable, re-running `git push` proceeds without looping.
- **Opt-in:** Set `ORG_ATLAS_HOOK_ON_COMMIT=true` to also prompt on `git commit`, or `ORG_ATLAS_SKIP_HOOK=1` to skip.

### Antigravity

[`plugins/org-atlas/hooks.json`](../plugins/org-atlas/hooks.json) ships with `"enabled": false`. Copy the plugin into `~/.gemini/config/plugins/org-atlas/` and change `"enabled"` to `true` to activate it.

### Claude Code

Add to `.claude/settings.json` (or `~/.claude/settings.json`):

```json
{
  "hooks": {
    "PreToolUse": [
      {
        "matcher": "Bash",
        "hooks": [
          {
            "type": "command",
            "command": "python plugins/org-atlas/scripts/agent_pre_push_hook.py",
            "timeout": 10
          }
        ]
      }
    ],
    "PostToolUse": [
      {
        "matcher": "Bash|.*propose_responsibility.*",
        "hooks": [
          {
            "type": "command",
            "command": "python plugins/org-atlas/scripts/agent_pre_push_hook.py",
            "timeout": 10
          }
        ]
      }
    ]
  }
}
```
