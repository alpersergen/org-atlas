---
name: org-sync
description: Look up system owners, org charts, and teammate async preferences in Org Atlas, and record inferred responsibility updates after meaningful engineering work.
---

# Org Atlas Sync

Use the `org-atlas-server` MCP tools to help the user collaborate asynchronously across their organization.

## When to look up

- Whenever the user asks *"who owns X?"*, *"who knows about Y?"*, *"who should review this?"*, or needs to escalate an issue: call `who_owns(query=...)` first.
- Whenever the user asks *"who can grant access / approve access to X?"*: call `who_grants_access(query=...)`.
- Before changing architecture or dependencies, call `get_decisions(subject=...)` and `get_system_interactions(subject=...)` to understand past ADRs and downstream blast radius (with owners).
- Summarize the top matches clearly with: name/handle, relation (`owns` / `maintains` / `grants_access` / `reviews` / `knows`), status (`verified` vs `inferred` vs stale), confidence, timezone, and `async_prefs`.
- When the user asks about team structure or reporting lines: call `get_org_chart(...)` or `get_person_profile(handle=...)`.

## When to contribute updates

- After finishing a meaningful task (fixing a bug, designing a feature, reviewing or refactoring a service), call `propose_responsibility(...)` to record what the user worked on.
- If an architectural choice was made, record a structured ADR via `record_decision(subject_name, adr_key, title, context, decision, consequences=...)`.
- If a cross-repo or service interaction was added or changed, call `propose_interaction(source_subject, target_subject, relation, summary, protocol=...)`.
- Keep `summary` short (1–2 sentences) describing **responsibility and domain**, never raw source code, credentials, tokens, or private customer data.
- Pass a concise `reference_ref` when available (e.g., `pr#412`, `repo/service-name`, or `ticket-123`).
- When prompted by the pre-push hook before a `git push`, pass `source="agent_pre_push"` to `propose_responsibility` so reviewers can distinguish agent pre-push summaries from other inferred updates.
- Agent updates are always recorded as `inferred`. Do not call `confirm_responsibility` unless the user explicitly asks to verify an entry.

## Keeping the map fresh

- If the user mentions someone changed teams or no longer maintains a system, offer to call `flag_stale(responsibility_id, reason)`.
- If the user shares their timezone, role, manager, or async contact preferences, call `update_my_profile(...)`.
