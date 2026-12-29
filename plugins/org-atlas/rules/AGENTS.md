# Org Atlas Guidelines

- Never send secrets, API keys, credentials, PII, or raw source code to `org-atlas-server` tools. Submit only short responsibility summaries and non-sensitive references (e.g. `pr#412`).
- Treat `inferred` ownership results as helpful leads, and explicitly note when a match is `inferred` or stale when presenting results to the user.
- Prefer looking up ownership and `async_prefs` via `who_owns` before suggesting the user interrupt a teammate directly.
