# NIGHT_ROUTER_COMPATIBILITY — Router / Smart Model Manager boundary

Task ID: **NIGHT-GPT3-ROUTER-001** (Issue #77)
Executor: **GPT-3 — Router / Provider Security Engineer**
Model: `deepseek/deepseek-v4.1-flash-1214`
Observed base: live `origin/main` = `7c800d5afee45994a76056e124e344e317f78a57`
Work branch: `gpt3/night-router-077` (offline local checks only; GitHub Actions UNAVAILABLE — billing)

Related live PR heads observed at the same time:

| PR | Head | Branch | Note |
|----|------|--------|------|
| #49 | `ed1017c35f26c06f15e1511782a757ac96beb8fa` | `gpt3/router-rtr-02-05-07` | OPEN, `mergeable=CONFLICTING`, stale base |
| #25 | `24324e5e7568f71e3dac863055dd2993e0a4f14b` | `fix/provider-transport-billing-safety` | stale base `integration/validate-pr23-pr24` |
| #26 | `7b8eed8c5c48414a32ed5d2ced26addd99a7490c` | `fix/router-policy-budget-safety` | stale base `integration/validate-pr23-pr24` |
| #53 | `8cc036d73f299b3637c86ac9ae5356c8d2d519e6` | `fix/mission-budget-ledger-cost` | OPEN; known-cost/unknown-token fix, not duplicated here |
| #73 | `ab6bb28f18c80a6c8767c9c471054dd74c1dc171` | `GPT-5` | OPEN, MERGEABLE; 16 new files, +6851 lines; adapter/manager contract below is pinned to this head |

> During this audit the GPT-5 worktree (`/workspace/opt/data/AI_TEAM/gpt5/ai-team-gpt5`) had
> uncommitted in-progress edits (model_catalog, smart_model_manager, quota_ledger,
> router_adapter, ...). Live `origin/GPT-5` was re-fetched and remained `ab6bb28`.
> Contract statements below are pinned to `ab6bb28`; re-validate against the merged head.

---

## 1. Router contract that callers may rely on

### 1.1 `ModelRouter.generate`

Signature (`llm_router.py`, `ModelRouter.generate`):

```python
generate(role, prompt, system="", max_output_tokens=None, *,
         required_capabilities=("chat",), allow_paid=False,
         project_id=None, task_id=None,
         messages=None, tools=None, timeout_seconds=None) -> Result
```

`Result`: `text, provider, model, input_tokens, output_tokens, total_tokens,
attempts, tool_calls` (`tool_calls` is a tuple, non-empty only on dynamic
(ProviderRegistry) routes; legacy routes never receive tools).

Validated inputs (fail closed with `ValueError`, before any reservation/network):

* `role` ∈ `{"general","planner","coder","reviewer","tester"}`;
* `prompt`/`system` must be `str` (or `None`, normalized to `""`);
  a blank `prompt` is allowed only together with non-empty `messages`;
* `allow_paid` must be `type(x) is bool`;
* `messages`: non-empty sequence of dicts; role ∈
  `{system, developer, user, assistant, tool}`; content is `str`, `None`, or a
  non-empty list of parts `{"type":"text","text":str}` /
  `{"type":"image_url","image_url":{"url": "data:image/..." | "https://..."}}`;
* `tools`: non-empty sequence `{"type":"function","function":{"name":str,"parameters":dict}}`;
* `required_capabilities` ⊆ `{chat, streaming, structured_output, tools, vision,
  json_mode, reasoning, fast}`; `"chat"` is always implied; `tools` implies
  `"tools"` capability, an image part implies `"vision"` capability;
* `max_output_tokens` / `timeout_seconds` are capped by `router_limits`
  (`FREE_OUTPUT_CAPS` per role, `MAX_TIMEOUT_SECONDS = 60`, and config limits).

Message semantics (now identical for legacy and dynamic routes):

* when `messages` is supplied it is the **full role sequence** for the provider
  payload; the `prompt`/`system` shortcut is then not sent;
* **both** `prompt` and all `messages` text are still included in the secret
  scan and token estimate (a secret in `prompt` cannot hide behind `messages`);
* legacy OpenRouter maps `developer → system` and sends the sequence as OpenAI
  chat messages; legacy Gemini maps `assistant → model`, `system`/`developer` →
  `systemInstruction`, and requires at least one `user`/`assistant` turn;
* legacy routes reject `tool` messages and system-only sequences before any
  reservation/network (`RouterConfigError`);
* dynamic routes delegate the unified message/tool/vision contract to
  `ProviderRegistry.complete` → adapter (`ai_team/provider_platform.OpenAICompatibleAdapter`).

Free/paid boundary inside `generate`:

* legacy `gemini`/`openrouter` routes are accepted only when
  `router_policy.confirmed_free_route(provider, model)`, i.e. exact confirmed
  free pairs (`gemini/gemini-3.5-flash-lite`, `openrouter/openrouter/free`,
  `openrouter/*:free`) — a legacy route with `tools`/`vision`/other capability
  is rejected (capabilities are not verified in the legacy catalogue);
* dynamic routes require `ProviderRegistry` definition `enabled is True` and
  `billing_type ∈ {"free","paid"}`; **any other billing class (unknown,
  trial_credits, ...) is rejected** with an explicit rejection reason;
* paid dynamic routes additionally require `role in config["paid_roles"]`
  (owner role approval, re-read from persisted `router.json` at dispatch time
  and again inside the adapter dispatch guard), `allow_paid=True` per call,
  provider `billing_type == "paid"` and `allow_paid == True`;
* `ModelRouter.generate` does **not** read `ai-team-policy.json`. The policy
  file is enforced by `router_policy.approved_routes / free_route_decision /
  restrict_router_config` and by callers such as CLI `ask` and the
  Orchestrator. Every caller that needs the owner role allow-list must apply
  `free_route_decision`/`approved_routes` itself (see §3.1 for the GPT-5 gap).

Retry / fallback / uncertainty invariants:

* same-route retry is limited to `retry_attempts` and only for transient errors
  without an HTTP status; a transient HTTP status, a definite 429, an auth or
  billing error is never retried on the same route;
* definite HTTP 429 (certain — provider answered without executing) cools the
  route down and may move to another **already approved** route within
  `max_fallbacks`; a paid route is never retried or fallen back to;
* 401/403/402, auth/billing/quota category errors stop the whole request
  (`RouterAuthError` / `RouterBillingError`) with no next-route or paid fallback;
* **uncertain_result** (`timeout_uncertain`, `network_uncertain`, transmitted
  408/409/425/5xx, malformed/empty completion, uncertain 429): never retried,
  never fallen back, the ledger reservation is retained (not released), and the
  route is cooled down; the raised `ProviderError.uncertain_result is True`;
* pre-send failures (all routes filtered out, no credentials, no compatible
  route) raise `RouterConfigError` (a `RuntimeError`+`RouterPolicyError`
  subclass, `code="router_configuration"`), classified as certain/not-uncertain,
  and no reservation is created.

Exported exception contract (`ai_team/router_errors.py`):

| Type | `code` | `retryable` | `requires_user_action` | Router behaviour |
|------|--------|-------------|------------------------|------------------|
| `RouterConfigError` | `router_configuration` | False | True | stop; nothing sent |
| `RouterAuthError` | `auth_required` | False | True | stop whole request |
| `RouterBillingError` | `billing_required` | False | True | stop whole request |
| `RouterRateLimitError` | `rate_limited` | True | False | exclude route, cooldown, next approved free route; paid route stops |
| `RouterTransientError` (certain) | `provider_transient` | True | False | route excluded |
| `RouterTransientError(uncertain_result=True)` | `provider_transient` | **False** in `to_record()` | False | terminal: no retry/fallback |

`classify_router_error` uses typed status/category only (never provider text):
401/403 → auth (even if body says quota/billing), 402 → billing, definite 429
→ rate limit, uncertain 429/408/409/425/5xx/timeouts → transient+uncertain,
`quota_exhausted`/`billing_required`/`quota_or_billing` without a 429 status →
billing, `invalid_key`/`permission_denied`/`paid_permission_denied` → auth.
`rate_limit` category is only honoured for `status is None or status == 429`.
`to_record()` never contains provider response text; `retryable` is forced
`False` when `uncertain_result` is true.

### 1.2 `BudgetLedger` (`llm_router.py`)

* `reserve(estimate_tokens, limits, provider=..., model=..., role=...,
  project_id=..., task_id=..., cost_estimate_usd=None, daily_budget_usd=0.0,
  catalog_provider=False, requests_per_minute=None, tokens_per_minute=None) -> reservation_id`
  — atomic per-UTC-day ledger (`flock` + atomic replace, mode 0600). Now validates:
  `estimate_tokens` strict int `1..10^12`; `daily_request_limit` /
  `daily_token_limit` non-negative ints; RPM/TPM positive ints; USD values via
  `_validate_usd` (finite, bool-free, `0..1_000_000`).
* `settle(reservation, actual_tokens, status, finish_reason=None, *,
  actual_cost_usd=None, error_category=None, error_status=None)` — idempotent:
  only a `reserved` event is settled; later calls are no-ops. `actual_tokens=None`
  keeps the reservation charged (`reservation_retained=True`) and closes the
  event. Validation: `status` lowercase identifier, `actual_tokens` strict int
  `0..10^12` (or `None`), `actual_cost_usd` via `_validate_usd` (negative,
  oversized, NaN/inf, bool and strings are rejected with `ValueError`).
* `release(reservation, reason=None)` — **only** `reason="not_sent"` (explicit
  proof) is accepted; anything else raises `ValueError` and keeps the
  reservation charged. Idempotent (`status != "reserved"` is a no-op).
  `generate()` never calls `release()`; unknown-usage failures stay settled as
  `failed` with the reservation retained.
* Stored ledger state is now validated on every lock entry:
  `_validate_stored_financial_state` (previously defined but never called)
  rejects non-finite/negative money, negative/non-int `requests`,
  `used_tokens`, `reserved_tokens`, and malformed event counters; JSON
  `NaN`/`Infinity` constants are rejected via `parse_constant`. Fail-closed
  `RuntimeError`, the ledger is not silently reset.
* RPM/TPM rolling 60-second window spans UTC days and excludes `released`
  events; unknown-usage settled events count their reserved tokens.
* The ledger is bounded: on each reservation only the newest 7 UTC-day records
  are kept (old days are never read again), so the append-only file cannot grow
  until the 2 MiB fail-closed limit.
* `ModelRouter(config=...)`: `None` loads persisted `router.json`; an explicitly
  supplied mapping (even `{}`) is used as-is and never silently replaced by the
  on-disk config.

### 1.3 `ai_team/router_budget.py` (local daily guardrail; used by Orchestrator)

* `reserve_router_budget(prompt_tokens, output_tokens, max_attempts) -> ticket`
  — strict ints; `1..10^9` tokens / `1..1000` attempts; hard ceiling on the
  total reservation; limits from `AI_TEAM_ROUTER_MAX_DAILY_REQUESTS/TOKENS`
  (invalid value fails closed). Ticket now carries `id`, `day`,
  `reserved_tokens`, `per_attempt_tokens`, `reserved_attempts`, `state`.
* `settle_router_budget(ticket, actual_tokens, actual_attempts)` — ticket must
  carry an id and be arithmetically consistent (`reserved_tokens ==
  per_attempt_tokens * reserved_attempts`); a ticket is settled at most once
  (state `reserved → settled` in the same locked JSON); `actual_tokens=None`
  keeps the full reservation and closes the ticket; invalid amounts
  (`bool`/`float`/`NaN`/`inf`/negative/string) raise `ValueError`.
* `release_router_budget(ticket, reason="not_sent", *, not_sent=False)` —
  requires explicit `not_sent=True` proof; otherwise `ValueError`; releasing
  twice or after settle is a no-op and never subtracts another reservation.
* Stored state is validated: NaN/Infinity JSON constants, negative/non-int
  `requests`/`tokens`, unknown ticket states raise `RouterBudgetError`.
* Orchestrator integration is unchanged: it passes the whole returned ticket
  dict to `settle_router_budget(ticket, ...[, attempts])` (no signature break).

### 1.4 `ai_team/router_cooldowns.py`

* Identity `route_key(provider, model)` strips only the Gemini `models/` prefix.
* `mark_route_failed` accepts only transient statuses (`408,409,425,429,5xx`);
  `retry_after` must be finite, bool-free, `>= 0` (capped 24h). Other statuses
  raise `ValueError`.
* Persistent failure escalates 60s→120s→…→24h; **success clears the entry**;
  cooldown expiry alone does not reset the escalation (a half-open failure
  re-opens with the next backoff step).
* Persisted `retry_at` is untrusted input: non-numeric, `bool`, `NaN`/`inf` and
  absurd far-future values are ignored (non-finite/bool) or clamped to
  `now + MAX_BACKOFF_SECONDS` (far-future) so a corrupt file cannot block a
  route forever or crash `cooldown_status()`.
* Persistent read errors fall back to the in-process bucket for the same path
  (a route limited in this process stays limited); unknown routes have no entry.

### 1.5 `ai_team/router_policy.py`

* `confirmed_free_route(provider, model)`: legacy exact pairs; dynamic providers
  only when `providers.json` definition is `enabled=True`, `billing_type=="free"`
  and the exact model is a configured, enabled model of that provider.
  Discovery via `/models` never adds/confirms a model; a provider billing change
  to `unknown`/`paid` immediately revokes free confirmation.
* `approved_routes(role)` reads `ai-team-policy.json` (role allow-list);
  `approved_paid_routes(role, config)` needs `role in config["paid_roles"]`,
  registry provider `billing_type=="paid"`, `allow_paid=True`, model present;
  `restrict_router_config(config, role, allowlist, allow_paid=False)` rejects
  any allow-list pair that is neither confirmed free nor (with `allow_paid`)
  paid approved, then narrows `config["roles"][role]`.
* Policy file schema remains fail-closed: only `schema_version=1` and
  `router_free_routes` with the five roles; unknown top-level fields (e.g.
  legacy `router_paid_routes`) are rejected; `allow_route`/`revoke_route` are
  the only writers; `repair_policy_file` never weakens validation.

---

## 2. Reproducible defects fixed in this task (scope files only)

Each item is covered by `tests/test_router_night_gpt3_regressions.py` (30 tests,
51 subtests). Verified that the new tests fail against the unmodified baseline
(50 failures/subfailures in the budget/ledger/retry-after/cooldown groups) and
pass after the fix.

| # | Defect (baseline behaviour) | Fix |
|---|-----------------------------|-----|
| 1 | `router_budget`: second `settle` for the same ticket subtracted the reservation twice → `300 → 120 → 0` tokens, `2 → 1 → 0` requests | ticket id + persisted `reserved/settled/released` state; repeat calls are no-ops |
| 2 | `router_budget`: second `release` of ticket A wiped ticket B's reservation (`300 → 150 → 0`) | same state guard; release requires `not_sent=True` proof |
| 3 | `router_budget`: `reserve` accepted `NaN` (bypassed the token limit and corrupted state to unreadable), `True`, `1.5`, `inf`; `settle(inf)` wrote `Infinity` and every later `reserve` raised `OverflowError` | strict int validation, JSON `parse_constant` rejection, `allow_nan=False`, absolute ceilings |
| 4 | `router_budget`: ticket values trust (negative/inconsistent reserved amounts could add budget) | ticket validation + `reserved == per_attempt * attempts` |
| 5 | `BudgetLedger.settle(actual_cost_usd=-50)` produced `used_cost_usd=-50` and bypassed the daily USD budget; `1e30` accepted | `_validate_usd` (finite, `0..1e6`, bool/string-free) |
| 6 | `BudgetLedger.settle`: `True`, `-5`, `1.9` tokens silently coerced (`-5 → 0`); `NaN`/`inf` raised `ValueError`/`OverflowError` after partial mutation | strict `actual_tokens` validation before locking |
| 7 | `BudgetLedger.reserve` accepted `True`, `-1000`, `1.5`, `NaN` token estimates (negative reduced `reserved_tokens`) | strict `estimate_tokens` / limit validation |
| 8 | `_validate_stored_financial_state` was dead code; a stored ledger with `used_cost_usd=NaN` or `used_tokens=-1000000` loaded fine (token limit bypass; NaN only failed later on write) | validation invoked on lock entry, extended to counters/events, `parse_constant` rejection |
| 9 | `BudgetLedger.release` defaulted to `reason="not_sent"` and accepted any reason (silent release without proof) | explicit `reason="not_sent"` required; default is rejection |
| 10 | `ProviderError.retry_after` accepted `inf`; a `Retry-After: inf` 429 header made `mark_route_failed` raise `ValueError` (swallowed) → **no cooldown recorded**, the next call hit the provider again immediately | `_safe_retry_after_seconds` in header parsing and `ProviderError.__post_init__`; invalid values → `None` (default 60s backoff, cooldown recorded) |
| 11 | legacy `_call_legacy` ignored `messages`; `generate(..., messages=[...])` sent an empty user message to the provider | unified message translation for legacy OpenRouter/Gemini; tool/system-only messages rejected pre-send |
| 12 | `prompt` was excluded from the secret scan and token estimate whenever `messages` was present (pre-flight `ValueError` bypassed; only the later payload scan caught it) | `scan_text` = prompt + all message texts |
| 13 | dynamic route filter rejected only `billing_type == "unknown"`; any other class (`trial_credits`, ...) reached the reservation path before `_call` rejected it | filter requires `billing_type ∈ {"free","paid"}` |
| 14 | pre-send "no eligible route"/"no credentials" raised plain `RuntimeError`; `classify_router_error` returned `None`, so the GPT-5 manager treats it as **uncertain** (holds quota, forbids retry although nothing was sent) | `RouterConfigError` for pre-send cases; `code="router_configuration"`, not uncertain |
| 15 | `RouterTransientError(uncertain_result=True).to_record()` reported `retryable: true` | `retryable = retryable and not uncertain` |
| 16 | `classify_router_error(status=400, category="rate_limit")` produced `RouterRateLimitError(status=400)` | rate-limit category honoured only for `None`/429 |
| 17 | persisted cooldown `retry_at=1e300` blocked the route forever and crashed `cooldown_status()` with `OverflowError` | `_bounded_retry_at` (clamp to now+24h, ignore bool/NaN/inf) |
| 18 | `router_errors` `record_router_error` calls in credential resolution were not guarded (a diagnostics failure could abort routing) | guarded like the completion path |
| 19 | `role_level_paid` used `role in initial_config.get("paid_roles", [])` (a string value could substring-match); dispatch re-check same | `_paid_roles()` strict list-of-known-roles validation |
| 20 | `prompt`/`system` non-str crashed later with `TypeError` | explicit `ValueError` validation |
| 21 | `BudgetLedger` kept every UTC day forever → append-only `usage.json` grows until the 2 MiB limit makes the Router fail closed | keep newest 7 day records on reservation; old days were never read |
| 22 | `ModelRouter(config={})` used `config or load_config()` → an explicitly supplied empty mapping silently loaded the on-disk `router.json` | `config if config is not None else load_config()` |
| 23 | `BudgetLedger` (`_LedgerLock`) did not reject a symlinked state directory (`${XDG_STATE_HOME}/ai-team`) unlike `router_budget`/`router_cooldowns`; ledger/lock files were written through the symlink | parent-directory symlink check before/after mkdir; fail-closed `RuntimeError` |

Out of scope / not changed: `ai_team/dispatcher.py`, `ai_team/router_adapter.py`,
`ai_team/smart_model_manager.py`, `ai_team/quota_ledger.py`, provider configs,
secrets, existing GPT-4 tests.

---

## 3. GPT-5 (`router_adapter.py`, `smart_model_manager.py`, `quota_ledger.py` at live PR #73 head `2ae2f4c` / `2ae2f4cb017010a6bc933ee77c4cfd3c2ddd2307`; base `7c800d5a`, 58 commits behind current main `9594b4e`; read-only recheck 2026-12-24)

### 3.1 Confirmed contract mismatches / gaps (read-only evidence; GPT-5 owns fixes)

1. **Free approval bypasses the policy role allow-list.**
   `SmartModelRouterAdapter._assert_approvable` for `cost_class in FREE_CLASSES`
   calls only `confirmed_free_route(provider, model)`. It never calls
   `approved_routes(role)` / `free_route_decision`, so a catalog free model that
   is registered in `providers.json` with `billing_type="free"` is dispatched
   even when `ai-team-policy.json` has **no** route for that role.
   Reproduced offline (temp dirs, empty `router_free_routes`):
   `adapter.select(request)` → `free-a/m-a1` (`DAILY_FREE`); `adapter.complete`
   → `text="ok"`. Required for parity: `ModelRouter` callers must pass
   `free_route_decision(role, "ask"|"execution", ...)` or check
   `approved_routes(role)` in addition to `confirmed_free_route`.

2. **`ModelCatalog` and `ProviderRegistry` are two different sources of truth.**
   `confirmed_free_route` for dynamic providers reads
   `${XDG_CONFIG_HOME}/ai-team/providers.json` via `ProviderRegistry`
   (`enabled is True`, `billing_type=="free"`, exact configured model).
   A model present only in the GPT-5 `ModelCatalog` (sqlite) is rejected by the
   adapter (`RouteNotApproved ... не подтверждён бесплатной policy`) even when
   catalog `cost_class` is `DAILY_FREE`. Reproduced offline: without
   `providers.json` entry → `RouteNotApproved`; after adding the same provider +
   model to `providers.json` → approved. Integration must either register
   GPT-5 catalog providers/models into `providers.json` or provide an explicit
   adapter-to-Router mapping contract (do not weaken `confirmed_free_route`).

3. **`TRIAL_CREDITS` is invisible to the Router.**
   Catalog `cost_class == "TRIAL_CREDITS"` can be selected in `EXPLICIT` mode
   with `allow_trial=True`; the adapter accepts it (probe: `adapter.select(...,
   mode="EXPLICIT", allow_trial=True)` → `TRIAL_CREDITS`, `complete` succeeds).
   `ProviderRegistry.billing_type` only allows `free|paid|unknown`; if that
   provider is registered as `free` (needed for the Router to dispatch it),
   `ModelRouter.generate` treats the model as permanently confirmed free.
   No trial accounting/limit exists in Router Policy. Recommendation: either
   keep trial models out of Router dispatch entirely, or add an explicit
   Router-side billing class + policy approval before allowing `allow_trial=True`
   through the adapter. Until then `allow_trial=True` is a policy bypass of the
   "FREE_FIRST never selects TRIAL_CREDITS" invariant at the Router boundary.

4. **Paid path reads disk policy twice with different inputs.**
   `_assert_approvable` calls `approved_paid_routes(role)` (implicit
   `load_config()` from disk), while `_narrow_config` copies `base_config`
   (`base_config` may be supplied by tests/embedding). `ModelRouter.generate`
   re-reads `paid_roles` from persisted `router.json` (or falls back to the
   in-memory config only when no file exists) and re-validates via
   `_paid_authorize_paid`. With a disk config that lacks the role in
   `paid_roles`, the adapter approval can disagree with the Router (Router fails
   closed). Pass the same config to `approved_paid_routes(role, base_config)` or
   document the disk-only rule.

5. **Pre-send Router failures are now typed.** `RouterConfigError`
   (`code="router_configuration"`, `not uncertain`, `retryable=False`) is raised
   when no route is eligible or credentials are missing before any send. The
   manager currently only special-cases `auth_required`/`billing_required`; a
   `router_configuration` error with `status is None` falls into the "certain
   network failure" branch (`mark_route_network_failed` + switch route). Treat
   `router_configuration` as a pre-send route rejection (route blocked /
   `requires_user_action`), not as a network cooldown.

6. **Tool-call propagation is still missing; finish reason/request ID are now forwarded.**
   At live PR #73 head `2ae2f4c`, `RunnerResult` contains `request_id` and
   `finish_reason`, and `_ModelRouterRunner.run` forwards both from the Router
   result. However, `RunnerResult` has no `tool_calls` field and the runner
   does not forward `Result.tool_calls`; a tool loop through the adapter cannot
   see Router tool calls. If manager tool execution is required, add a field to
   `RunnerResult` (GPT-5 scope).

7. **Uncertain-result accounting is now present at the live PR #73 head.**
   Static recheck shows `ModelCatalog.record_execution(..., uncertain=True)`
   increments `uncertain_results`, and the manager's `finally` branch calls
   `ledger.finish(..., uncertain=True)` when `sent` is true but settlement did
   not complete. The earlier QA-73-02 finding appears fixed in this head; keep
   a regression test on the successor and verify it survives the current-main
   port. Router-side uncertain errors still must not be retried or released.

8. **`QuotaLedger` input validation and idempotency remain open at live PR #73
   head.** `_positive_int` accepts floats/strings through `int(value)` and does
   not catch `OverflowError` for `float("inf")`. `reserve(request_id=...)`
   persists `request_id` but performs no lookup/deduplication before inserting
   a new reservation; SmartModelManager passes `request.task_id` as
   `request_id`. On the positive side, `finish()` now debits actual token usage
   above the reservation (and retains full reservation when usage is unknown).
   GPT-5 should port strict parsing, idempotency/replay semantics, and the
   actual-over-reserved debit together with focused tests.

9. **Cooldown is marked twice across the Router/Manager boundary.**
   `ModelRouter.generate` marks 429/network cooldowns, then
   `SmartModelManager.complete` marks the same route again after the runner
   returns an error. With the adapter's single-route config (`max_fallbacks=0`),
   one 429 can increment failures twice and produce an excessive cooldown.
   Establish one owner for cooldown accounting and add a mock-transport
   end-to-end regression (GPT-5 owns the manager side; GPT-3 owns Router side).

10. **Reported task-id fallback/replay edge case (not independently reproduced
    in this read-only recheck).** Issue #98 reports fallback blocked after the
    first route failure when `request.task_id` is set. The live head passes
    `request.task_id` as the quota `request_id`, while `reserve()` currently
    has no request-id lookup. GPT-5 should reproduce this on its current-main
    successor and reconcile it with the request-id idempotency fix above.

### 3.2 Interfaces GPT-5 can rely on from this task

* `ModelRouter.generate` narrowed single-route config with `max_fallbacks=0`,
  `retry_attempts=0`: exactly one provider attempt; no hidden retry/fallback.
* `Result` fields and `tool_calls` tuple as in §1.1; `attempts` is the global
  attempt counter for the call.
* `ProviderError` (`provider`, `message`, `transient`, `status`, `retry_after`,
  `category`, `uncertain_result`, `not_sent`, diagnostics, `model`) and the typed
  `Router*` errors with `to_record()` for persistence.
* `not_sent=True` is positive evidence, not a synonym for `category="network"`:
  built-in pre-dispatch guards and positively classified pre-connect
  DNS/refused failures may set it; generic custom adapter/platform errors and
  uncertain transport failures must leave it false. Router budget release
  requires this explicit marker, no HTTP status, and no uncertainty.
* Router cooldown store (`ai_team/router_cooldowns.py`) is the same store the
  manager reads/writes: route key is `provider/model` (Gemini `models/` prefix
  stripped); 429/quota route exclusion is shared.
* `free_route_decision(role, purpose, config=..., policy=...)` /
  `approved_routes(role)` / `restrict_router_config(...)` are the owner
  allow-list boundary; `confirmed_free_route` alone is only "is this pair a
  confirmed free pair in the Router registry".
* Local budget: `ai_team/router_budget.py` ticket/settle/release contract
  (§1.3); `BudgetLedger` is the per-call usage ledger (§1.2).

---

## 4. PR triage (#25, #26, #49) — no blind cherry-pick / wholesale merge

| PR | Base | Commits not in main | Main commits not in branch | Verdict |
|----|------|---------------------|----------------------------|---------|
| #49 `gpt3/router-rtr-02-05-07` @ `ed1017c` | `main` (merge-base `9487f08`) | 5 | 16 | **CONFLICTING/stale.** Diff vs merge-base deletes ~3500 test lines and is based on an older main. Do not merge/cherry-pick blind. Unique idea: positive `not_sent` proof on `AdapterError`/`ProviderError` + release only on proof. Main has no `not_sent` attribute on `AdapterError`/`ProviderError` and `generate()` never calls `ledger.release()`. Port only as a re-derived, tested change on current main (and keep `release(..., reason="not_sent")` proof contract). |
| #26 `fix/router-policy-budget-safety` @ `7b8eed8` | `integration/validate-pr23-pr24` (`23f4a2d`) | 8 | 163 | **Stale duplicate.** 163 main commits missing; 2-dot diff removes ~2000 lines from `llm_router.py`/`router_cooldowns.py`/`router_policy.py`. Its paid-authorization/policy-budget content is already in main via `baace0f` / `c33d7ee` merge line. Do not merge. |
| #25 `fix/provider-transport-billing-safety` @ `24324e5` | `integration/validate-pr23-pr24` | 6 | 163 | **Stale duplicate** of transport/paid-dispatch hardening already merged into main (`baace0f` / `c33d7ee`). Do not merge. |
| #53 `fix/mission-budget-ledger-cost` @ `8cc036d` | `main` | n/a | n/a | OPEN/MERGEABLE; fixes booking known `actual_cost_usd` when tokens are unknown (one branch in `BudgetLedger.settle`). Not duplicated here; our stricter validation composes with it. Rebase/review before merge. |
| #73 `GPT-5` @ `ab6bb28` | `main` | 1 (6851 insertions) | 0 | Clean new modules; no overlap with this task's files. Contract review in §3. Do not merge until §3.1 items 1–5 are addressed or waived by GPT-2. |

---

## 5. Historical local verification of frozen PR #91 source (offline)

**Important provenance:** the results below were recorded on the earlier PR #91
source branch (`gpt3/night-router-077`, based on `7c800d5a`), before the
current-main successor was created. They are historical evidence for that
source candidate only; they are **not** test results for PR #103 or its
`9594b4e` base. PR #103's new connection-state / positive-`not_sent` changes
and the 10 appended regression tests have not been executed locally in this
session. See the current-main successor addendum below and PR #103 for the
pending validation gate.

Environment: `/workspace/opt/data/AI_TEAM/optimize/venv-3.13/bin/python`
(Python 3.13.18, pytest 9.2.0). No network calls, no provider calls; GitHub
Actions is UNAVAILABLE (billing/spending limit) and was not invoked.

Commands / results after the fix:

* `python -m pytest -q tests/test_router_night_gpt3_regressions.py`
  — **34 passed, 51 subtests passed**
* Router-focused subset
  (`test_router_budget`, `test_router_policy`, `test_router_cooldowns`,
  `test_router_audit`, `test_router_reliability`, `test_router_selection`,
  `test_llm_router_usage`, `test_llm_router_diagnostics`, `test_universal_router`,
  `test_openrouter_gemini_reliability`, `test_model_route_safety`,
  `test_free_router_guardrails`, `test_provider_diagnostics`,
  `test_task_router_diagnostics`, `test_release_security_regressions`,
  `test_tool_runtime`, `test_vision_router`, plus the new file)
  — **311 passed, 119 subtests passed**
* `python -m compileall -q llm_router.py ai_team/router_budget.py
  ai_team/router_cooldowns.py ai_team/router_errors.py ai_team/router_policy.py`
  — exit 0
* Full suite `python -m pytest -q` — **1087 passed, 283 subtests passed** with
  3 deselected GPT-4 orchestrator tests (see below). The full unfiltered run
  aborts early with `KeyboardInterrupt` inside
  `tests/test_ai_team_orchestrator.py`: those tests globally patch
  `time.sleep` (including `subprocess.communicate`'s polling loop) or set
  `side_effect=KeyboardInterrupt`; when the `git` subprocess poll loop hits the
  mock, the test is timing-dependent. Reproduced on the **stashed baseline**
  (`test_watch_waits_for_cooldown_before_resuming` fails identically; the
  heartbeat test passed on one baseline run and aborted on another). These are
  pre-existing timing flakes in GPT-4-owned test files, not modified here; no
  Router production change is involved.
* Python 3.11.18 (CI-relevant): same full command with the same 3 deselections
  — **1087 passed, 283 subtests passed**.
* Python 3.12.16: regression file + router-focused subset
  (`test_router_night_gpt3_regressions`, `test_router_budget`,
  `test_router_policy`, `test_router_cooldowns`, `test_llm_router_usage`,
  `test_universal_router`, `test_release_security_regressions`)
  — **142 passed, 81 subtests passed**.

Baseline proof that the regression tests target real defects: with the four
production files reverted to `origin/main`, the then-30-test regression file
failed **50 tests/subfailures** in the budget/ledger/retry-after/cooldown
groups. The 3 later tests (ledger day pruning, ledger release proof, explicit
`config={}`) were added after committing the first fix set and each fails
against the previous production code; all pass after the fix.

NOT VERIFIED / BLOCKED:
* GitHub Actions: UNAVAILABLE (billing/spending limit) — not run, not awaited.
* Python 3.11 local suite matches except the same 3 deselected flaky orchestrator
  tests; no CI run exists to confirm the 3.11/3.12/3.13 matrix.
* Live provider/network calls: forbidden by task and not performed.
* PR #73 contract observations are pinned to `ab6bb28`; GPT-5's worktree showed
  uncommitted in-progress edits during the audit — re-check at merge time.


## Current-main successor addendum (2026-12-24)

The successor branch ports the compatible offline hardening from PR #91 onto
main `9594b4ee3d703aa985d88e29113932154a413682`, without rebasing or modifying
PR #91 / PR #49. It also closes two gaps identified during the current review:

- Dynamic model eligibility rejects `ModelSpec.connection_state == "unavailable"`.
  The state is re-read after credential resolution in both Router and
  ProviderRegistry, before adapter dispatch.
- A reservation is released only when `ProviderError.not_sent is True`, there is
  no HTTP status, and the error is not uncertain. Positive proof is carried by
  built-in pre-dispatch guards (secret scan, incompatible model, paid dispatch
  guard), the unavailable-model guard after credential resolution, and
  positively classified pre-connect DNS/refused transport failures. Generic
  custom `AdapterError(category="network")` and unmarked `ProviderPlatformError`
  from custom registries remain untrusted; sent/uncertain requests retain reservations.

The GPT-3-owned regression file is the only test-path exception authorized by
Hub #45 comment 8016153672. Existing GPT-4 test files remain untouched.
