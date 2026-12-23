# Router diagnostics

## Scope

AI Team keeps one bounded, local diagnostic journal for errors raised by legacy Router routes and by adapters registered through ProviderRegistry. Gemini's legacy API path, OpenRouter's OpenAI-compatible path, and future Registry adapters use the same normalized record contract.

The diagnostic layer is observational. It does not choose routes, enable providers, change policy/budgets, issue provider probes, or retry requests.

## CLI

Read recent diagnostics:

    python llm_router.py errors

Filter the stored history:

    python llm_router.py errors --provider gemini
    python llm_router.py errors --model gemini-3.5-flash-lite
    python llm_router.py errors --role planner
    python llm_router.py errors --task-id 0123456789
    python llm_router.py errors --provider openrouter --role coder --limit 50

The output is read-only and performs no API request. The CLI also shows legacy BudgetLedger error records so that installations with older usage logs do not lose visibility.

## Telegram

- /routererrors shows the latest local Router failures.
- /routererrors <task_id> filters the diagnostic journal to a single task.
- Task summaries include the latest diagnostic entries recorded with their task_id.
- The command reads the local CLI only; it does not call provider APIs.

## Record contract

Each normalized record is versioned and uses null where a safe value was not supplied:

- provider, model, role, task_id;
- request_id, generation_id, phase;
- http_status, provider_code, error_type, error_category;
- a fixed, human-readable description;
- retry_after, finish_reason, certainty, retry_allowed;
- occurred_at.

No exception message is copied into the record. A provider's safe code/type/request identifiers may be retained after allow-list validation. Values are length-limited and checked for secret-shaped content.

## Error categories

The normalizer distinguishes at least:

- invalid_api_key, insufficient_permissions;
- model_not_found, model_unavailable;
- billing_required, rate_limit, quota_exhausted;
- provider_5xx, network_error, timeout, tls_ssl_error;
- malformed_json, empty_response, missing_choices, encoding_error;
- unsupported_format, content_safety_block, provider_configuration;
- request_rejected, unknown_error.

Specific HTTP status and provider error codes take precedence over generic adapter categories. Provider-specific codes for exhausted quota, model unavailability, and content/safety filters are retained as classifications without storing the response body.

## Certainty and retry rule

- certain: a definite HTTP result or a transport failure explicitly known to have happened before connection.
- uncertain: the request may have been processed but no reliable completion result was received.
- unknown: available metadata cannot establish whether the request was processed.

retry_allowed is true only for a definite rate-limit response (HTTP 429, not quota/billing exhaustion) or a provable pre-send transport failure. An uncertain result is always non-retryable. An explicit safety refusal is recorded as a certain provider result but also remains non-retryable. This journal never triggers a retry; the existing Router retry/fallback policy remains authoritative.

## Local storage and security

The journal is stored at:

    $XDG_STATE_HOME/ai-team/router-errors.json

or, if XDG_STATE_HOME is unset:

    ~/.local/state/ai-team/router-errors.json

The directory is restricted to mode 0700, the journal and lock to 0600, and writes use a lock plus atomic replacement. History is limited to 300 records, 4 KiB per record, and a 1 MiB input file. Corrupt or oversized history is not overwritten.

The journal never stores:

- API keys, access tokens, or Authorization headers;
- prompts, user content, or request bodies;
- raw provider response bodies or exception messages;
- arbitrary headers or personal data.

Only fields from the diagnostic allow-list are serialized. If writing diagnostics fails, the Router request path continues unchanged.

## Provider status in Supervisor

Supervisor displays local provider metadata and recent diagnostic categories only. not_probed means no successful live probe has been recorded by this diagnostics view; it is not an availability assertion. A configured key, enabled provider, or catalogue entry is not proof that a particular model is reachable. The status formatter does not call health_check, discover_models, or any provider endpoint.

## Compatibility and boundaries

The Router usage ledger remains the source of token/budget accounting; this journal is not a replacement. The CLI keeps reading legacy ledger error rows. TaskStore schema version is unchanged: the separate journal is indexed by task_id, so old schema-v1 task files remain readable.

Existing Router policy, free-route allow-list, paid-route approvals, request limits, budget accounting, same-route retry limits, fallback limits, and the uncertain-result no-retry barrier are not changed by the diagnostics layer. New adapters inherit the shared path by raising AdapterError; ProviderRegistry adds provider/model/phase metadata at that common boundary.
