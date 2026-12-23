# Model Catalog & Smart Model Manager (GPT-5)

Status: isolated implementation on branch `GPT-5`.  It is a library plus a
read-only CLI; it does not modify the protected Router Policy, quotas,
cooldown/retry/fallback, paid-provider controls, TokenClub configuration or
existing worktrees.  Wiring into the Dispatcher/Telegram controller is a
separate integration step documented in `GPT2_INTEGRATION_PLAN.md`.

## 1. Components

| Component | File | Responsibility |
|---|---|---|
| `ModelCatalog` | `ai_team/model_catalog.py` | Versioned SQLite catalog, provider/model discovery, metadata, quotas, ratings, cost classification, removed-model grace, JSON export, diagnostics, CLI |
| `QuotaLedger` | `ai_team/quota_ledger.py` | Atomic quota reservations, concurrency limits, uncertain outcomes, release, usage/cost ledger, restart recovery |
| `SmartModelManager` | `ai_team/smart_model_manager.py` | Unified selection, role ratings, FREE_FIRST, quota-aware fallback, uncertainty handling, concurrency, shared quotas, Telegram events |
| `SmartModelRouterAdapter` | `ai_team/router_adapter.py` | Adapts the manager to an existing `ModelRouter`/provider adapter; narrows router config, passes messages/tools/vision, enforces paid approval |
| `TelegramModelEventBridge` | `ai_team/telegram_model_bridge.py` | Projects model events through the neutral `progress_event` contract to an injected Telegram sender; secret-free, bounded |
| `model_report` / `model_cli` | `ai_team/model_report.py`, `ai_team/model_cli.py` | Status cards, catalog summary/diagnostics, JSON export, read-only CLI |

The manager reuses the existing provider platform's discovery adapters via
`ModelCatalog(registry=...)`.  It does not create a second router or replace
the existing `ModelRouter`; `SmartModelRouterAdapter` is an adapter in front of
the existing router.

## 2. Discovery

`ModelCatalog.discover_provider(provider_id)`:

1. Resolves the provider from the catalog/registry and checks credentials.
2. Calls the configured `ModelSource` or the existing registry adapter's
   `/models` (or official catalog endpoint).  The source may return strings or
   mappings with `id`, `display_name`, capabilities, context window, pricing,
   quota hints and terms.
3. Applies the IDs/metadata transactionally: new models get
   `availability="discovered"` and `verified=false`; models missing for
   `missing_checks_limit` consecutive checks (default 2) are marked `removed`
   and kept visible with `removed_at`; a missing model is not deleted.
4. Updates `last_checked_at`, `last_status`, `last_error`, `missing_checks`
   for the provider and each model.
5. Returns a `DiscoveryResult` with `new_models` and `removed_models`.

Discovery never claims that a model in `/models` is working.  New models are
`discovered`/unverified, not `available`/verified.  The status card reports
`available/probed` and `discovered/unverified` separately.  The manager may use
a discovered model as a candidate with `unverified=true` and a runtime fallback;
hardened deployments can set `SelectionRequest.allow_unverified=False` to require
a probe/successful call.  A runtime 429/network failure or explicit
unavailability still excludes the route and triggers fallback.

Provider-specific enrichment (Gemini/OpenRouter/Cerebras catalogs, rate-limit
endpoints, tokenizer/context endpoints) is an interface, not a claim: the
generic path uses the provider's `/models` and whatever metadata the adapter
returns.  Do not advertise a provider as supported until its adapter is
implemented and tested.

## 3. Cost classification

`classify_cost` is pure and deterministic.  Inputs are provider billing type,
input/output price per million tokens, pricing source, the primary quota and a
`provider_confirmed_free` flag.

- `PERMANENT_FREE`: provider is confirmed free (billing type free or explicit
  provider confirmation), quota has no expiry/period limit, and it is not a
  trial.  A permanent-looking quota without a confirmed source is **not**
  permanent.
- `DAILY_FREE`: free quota with a daily period (and no shorter expiry).
- `MONTHLY_FREE`: free quota with a monthly period.
- `TRIAL_CREDITS`: trial credits or a short/limited trial quota; trial credits
  are never treated as a permanent free tier and are not spent without an
  explicit separate permission.
- `PAID`: provider billing type paid or non-zero prices, or a paid quota.
- `UNKNOWN`: insufficient/conflicting evidence.

Every stored tariff carries `source`, `checked_at`/updated time,
`limitations`, `known_limits`, quota period/reset and terms/notes where known.
`ModelCatalog.set_quota` recomputes the affected model's cost class after a
quota change; `configure_model` recomputes after metadata/terms changes.  A
model is never marked free merely because it appears in the catalog.  Trial
credits are excluded from FREE_FIRST unless a separate explicit permission is
configured (tested).

## 4. FREE_FIRST and paid separation

Default mode is `FREE_FIRST`:

- Confirmed free routes have priority.
- Trial-credit routes are not automatic free routes.
- Paid routes are not included in automatic FREE_FIRST fallback.
- TokenClub/paid routes remain separately explicitly allowed options; the
  adapter requires `allow_paid=True` and an approved paid route for execution.
- The manager fails closed when no allowed route exists and reports
  `quota_exhausted`/no eligible route; it does not silently use paid models.

Cerebras is classified from the connected account's real tariff.  A trial credit
balance is not a permanent free tier and is not spent on tests without separate
permission.

## 5. Routing and fallback

`SmartModelManager.select_route` scores candidates by:

- agent role/task profile (planner/coding/review/testing/general);
- complexity and required context/tools/vision/reasoning;
- role-specific ratings (Planner/Coder/Reviewer/Tester) with a cautious
  fallback rating when no measurement exists (`basis="fallback"`, not reported
  as measured);
- actual availability/cooldown/removed/auth/billing state;
- remaining quota and concurrency/parallelism limits;
- latency/cost when known;
- explicit exclusions and user-requested models.

Selection is not "largest/best model"; it is the best *allowed and available*
candidate for the task.  `auto/planner`, `auto/coding`, `auto/review`,
`auto/testing`, `auto/general` and plain `auto` map to role profiles; an
explicit model/provider still goes through the same policy/quota checks.

Fallback (OmniRoute-style):

1. Choose the best allowed candidate.
2. Check known limits/quota/concurrency and reserve quota atomically.
3. Execute once.
4. On quota exhaustion/429/rate limit, exclude the route for the cooldown
   period (or until the reported reset) and select the next suitable model.
5. Record the reason, attempts and the replacement route.
6. On uncertainty (timeout/connection after send, ambiguous provider error),
   keep the reservation/quota held, do not blindly retry, and require an
   operator release or a confirmed recovery before reuse.
7. On 401/403/billing/payment errors, do **not** auto-switch; fail/notify for
   the operator decision.
8. Return a route to candidates only after a confirmed recovery (quota reset,
   successful probe/call, or explicit cooldown expiry with fresh evidence).

Shared quotas are enforced by the `QuotaLedger` per provider/API key with atomic
reservations; concurrent agents cannot overdraw a token/REQUEST quota.  The
ledger uses SQLite transactions and a process lock; it persists reservations,
usage and costs, so a restart does not lose them.  The manager also tracks
per-model/provider telemetry and latest cost/latency.

`QuotaLedger` rules:

- reserve/finish are transactional; failures are fail-closed.
- `uncertain=True` holds the reservation until `release_uncertain`; it is not
  refunded automatically.
- a restart reopens the same SQLite state and sees remaining quota/usage.
- concurrency is per provider/API key (shared across models on that key).

## 6. Events, Telegram and status

The manager emits `ModelEvent` objects through `ModelEventBus`:
`model.selected`, `model.switched`, `quota.exhausted`, `route.blocked`,
`route.recovered`, `catalog.updated`, `completion.completed`.
`ai_team/model_events.progress_event` maps these to the neutral Progress
Dashboard contract (`model_selected`, `model_switched`, `quota_exhausted`,
`route_blocked`, `route_recovered`, `catalog_updated`, `completion_completed`).

`TelegramModelEventBridge` subscribes to the bus and calls an injected
`sender(str)` with a bounded, secret-free HTML-escaped text card (no Telegram
bot token or network code in the library).  It includes the chosen model, the
reason, quota/cooldown/attempt data, and switch details.  `model_report.render_status`
builds the full dashboard: connected providers, discovered/available/free/
removed counts, quota lines, per-agent chosen model and reason, and recent
switches.  The bridge is ready to be attached to the existing Telegram
controller; the actual bot-token/send call remains in the existing component.

## 7. Export and diagnostics

- `ModelCatalog.export_json(path)` writes a JSON snapshot with providers,
  models, quotas, ratings, counts and diagnostics.
- `ModelCatalog.diagnostics()` flags unknown pricing, unverified models,
  stale/removed models, quotas missing, and provider errors.
- `python -m ai_team.model_cli [--state-home PATH] [--json FILE] [--diagnostics]`
  prints a summary or diagnostics and optionally exports JSON.  It is
  read-only and never calls a model.

## 8. Tests

Run (mock-only; no real provider/paid requests):

```bash
python -m pytest tests/test_model_catalog.py \
  tests/test_discovery_registry.py \
  tests/test_smart_model_manager.py \
  tests/test_router_adapter.py \
  tests/test_quota_ledger.py \
  tests/test_model_cli.py -q
```

Coverage includes provider discovery (registry/source), metadata merging,
removed/grace behavior, discovery failure, cost classification (including
trial credits and unknown tariffs), FREE_FIRST without paid routes, quota
exhaustion/429 fallback, uncertain outcomes, cooldown recovery, shared token
quotas across agents, concurrent quota reservations, restart recovery, adapter
narrowing/tools/vision, paid approval in EXPLICIT mode, unconfirmed-route
rejection, Telegram event forwarding/escaping, status cards, CLI export and
diagnostics.

## 9. Known limitations

- Provider-specific catalog/rate-limit endpoints are not implemented beyond the
  generic `/models`/registry path; enrichment is an interface.
- A `/models` entry is not a proof of execution; new models are
  `discovered`/unverified.  Use `allow_unverified=False` or a probe for
  strict proof-of-availability policies.
- Telegram delivery requires an injected sender/bot configuration in the
  existing controller; the library does not store or use bot tokens.
- The adapter requires an existing router/config shape; exact wiring into the
  Dispatcher/Telegram components is GPT-2's integration step.
- Ratings may be fallback/unknown when no measurements exist; they are labeled
  as such and never presented as measured results.