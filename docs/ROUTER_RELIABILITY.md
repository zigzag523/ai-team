# Router Reliability and Orchestrator Integration Contract

## Scope

The automatic free Router accepts only exact owner-approved provider/model pairs from Gemini and OpenRouter. A configured key is not evidence that a model is free. Paid routes, Codex, and Tooken Club are not Router fallback candidates.

This document describes the Router-side contract and the small Orchestrator change still required in Chat #1's PR #16. PR #15 and PR #16 are not modified by this work.

## Typed terminal errors

`ai_team.router_errors.classify_router_error()` classifies from typed attributes and HTTP status, not from exception text:

| HTTP status | Router type | Stable code | Automatic retry |
| --- | --- | --- | --- |
| 401 | `RouterAuthError` | `auth_required` | No |
| 403 | `RouterAuthError` | `auth_required` | No |
| 402 | `RouterBillingError` | `billing_required` | No |
| 429 | `RouterRateLimitError` | `rate_limited` | Only another approved free route; never the cooling route |
| 408, 409, 425, 500, 502, 503, 504 | `RouterTransientError` | `provider_transient` | Route-level cooldown/fallback policy |

Status semantics take precedence over body-derived categories. In particular, a 403 remains an authentication/permission stop even if the provider body contains quota wording. The original provider response body is never copied into the structured task record.

Each typed error exposes `to_record()` (also available through `router_error_record(exc)`). Its versioned, JSON-safe shape is:

```json
{
  "schema_version": 1,
  "type": "RouterAuthError",
  "code": "auth_required",
  "status": 403,
  "provider": "gemini",
  "model": null,
  "retryable": false,
  "requires_user_action": true,
  "retry_after": null
}
```

The actual values are generated from the exception; the example is illustrative. It contains no key, prompt, response, or raw provider message.

## Required Chat #1 adapter

The Router can preserve the error type and emit the structured record, but it cannot persist a task-specific error without the task context owned by the Orchestrator. At the PR #16 head inspected for this change, the TaskStore keeps unknown top-level fields during load/save, and the existing per-task/global locking remains outside the Router boundary. The Orchestrator adapter should:

1. Catch `RouterAuthError` / `RouterBillingError` at the Router boundary before converting them to a generic `RuntimeError`.
2. Construct `router_error_record(exc)` and persist it as an optional `router_error` object in the same TaskStore write that sets `status="router_paused"` and `pause_stage`.
3. In the shared `_watch_delay` router-paused branch, inspect `router_error.code`, `retryable`, and `requires_user_action` before any route/cooldown lookup. For `auth_required` and `billing_required`, return the existing manual-action result (`delay=None`). Do not call `resume_task`.
4. Keep the same guard in the common delay path used by both `watch` and `watch-all`. The task remains persisted as `router_paused`; watch-all should skip it and continue to other tasks.
5. Keep `quota_paused` handling separate. It is not a Router auth/billing error and retains its existing quota reset flow.
6. Clear the structured stop record only after an explicit owner action has corrected the relevant key, permission, billing entitlement, or exact free-route policy. A watcher must never clear it itself.

At the inspected PR #16 head, `TaskStore._validate()` copies the task dictionary (`result = dict(value)`) and therefore preserves unknown top-level fields such as `router_error`, but it does not validate their shape or allowed values. The optional field is therefore storage-compatible today, but not schema-validated. Chat #1 should add bounded validation for exactly the version-1 fields above while retaining records that do not contain `router_error`. Preserve the existing TaskStore schema compatibility, per-task lock, global lock, `WorktreeLifecycle` binding, and existing `lock_root` behavior. The Router does not need a new lock or a new task-status value.

### Current integration gap

There are two layers to the remaining integration defect:

- In PR #4's current `.codex/tools/ai_team_orchestrator.py::_router_generate`, the caught exception is converted to a generic `RuntimeError` after a text-based diagnostic pass. `RouterAuthError` / `RouterBillingError` are therefore not persisted as structured records or reliably translated into the task's `router_paused` status.
- At the inspected PR #16 head, the Router boundary likewise does not preserve the typed error in TaskStore. Its shared `_watch_delay` uses text checks for `401/403/404` and omits `402`. `watch-all` calls the same helper and inherits the gap. With no matching cooldown, the helper can return a zero delay and allow another resume attempt.

Therefore the Router-side typed error API is implemented, but the end-to-end P0 guarantee (durable `router_paused` until owner intervention, including both `watch` and `watch-all`) is **not complete** until Chat #1 adds the adapter and TaskStore validation above in its own branch. Do not treat `to_record()` alone as persistence. This Router PR does not alter PR #15 or PR #16.

## Retry-After and cooldown behavior

- Numeric `Retry-After` values and HTTP-date values are parsed by the HTTP adapter.
- Invalid or absent headers produce no provider-supplied delay; the local exponential backoff is used.
- Retry delays are bounded to 24 hours by both the typed helper and persistent cooldown writer.
- Cooldowns are stored per exact provider/model route in the private local state directory and survive process/module restart.
- A route with an active cooldown is excluded before the Orchestrator invokes ModelRouter. A later fallback may only select another route already present in the exact Gemini/OpenRouter allow-list.
- Authentication and billing errors do not create a rate-limit cooldown and must not trigger another route attempt.

## Model selection

Complexity classification is local and makes no extra model request. The ranking function only receives the already filtered Gemini/OpenRouter routes:

- `simple`: lightweight Flash/Lite/Mini/Small/Fast identifiers first.
- `normal`: balanced identifiers first; planner/reviewer roles receive a deterministic preference for reasoning identifiers.
- `complex`: reasoning/Pro/Thinking/Deep/Large identifiers first.
- Unknown identifiers preserve configured order; the heuristic does not claim to verify model capability or pricing.

The exact allow-list remains the authority. Ranking cannot authorize a provider/model pair, and a key alone cannot authorize a route.

## Validation boundaries

Router unit/regression tests can prove HTTP classification, no fallback on 401/403/402, Retry-After parsing, cooldown persistence, and route selection. The full watcher guarantee additionally requires Chat #1 to add TaskStore and `watch`/`watch-all` integration tests against the structured field. No live provider request is needed for any of these checks.
