# GPT-2 integration plan for Model Catalog / Smart Model Manager

Scope: integrate the isolated GPT-5 library without changing protected
components.  If a required wiring point is protected, stop and report it; do not
relax permissions, budgets, quotas, cooldown/retry/fallback, paid controls or
the free-route allow-list.

## 1. Construction and lifecycle

1. Create one `ModelCatalog` per AI TEAM process/state home:
   `ModelCatalog(state_home=..., registry=existing_provider_registry, source=...)`
   (use the existing registry when available; `source` only for a custom
   official catalog adapter).
2. Create one `QuotaLedger` with the same persistent state home/DB as the rest
   of AI TEAM (or an explicitly coordinated quota ledger) so shared quotas are
   global across agents.
3. Create one `SmartModelManager(catalog, ledger=..., default_concurrency=...)`.
   Reuse the manager per process; do not create a manager per request.
4. On startup, optionally run discovery for enabled providers with credentials
   (`catalog.discover_provider`) and refresh the dashboard.  Discovery is not a
   model call and does not require an LLM.
5. On shutdown, close the catalog/ledger connections if the existing app owns
   them; do not mutate shared state outside the documented APIs.

## 2. Routing integration (preferred)

Replace the model-choice point in the existing Dispatcher/agent execution with:

```python
from ai_team.router_adapter import SmartModelRouterAdapter
from ai_team.smart_model_manager import SelectionRequest

adapter = SmartModelRouterAdapter(
    manager,
    router_factory=existing_model_router_factory,  # returns existing ModelRouter
    base_config=existing_router_config,            # do not rewrite policy/limits
)

request = SelectionRequest(
    role="coder",                 # or planner/reviewer/tester/general
    prompt=user_prompt,
    agent_id=agent_id,
    task_id=task_id,
    project_id=project_id,
    max_output_tokens=...,
    required_capabilities=frozenset({"chat"}),
    messages=messages,            # optional; preserve existing message shape
    tools=tools,                  # optional; adapter adds "tools" capability
)

result = adapter.complete(
    request,
    mode="FREE_FIRST",            # default; EXPLICIT only when the caller
                                 # explicitly allows paid and approval exists
    allow_paid=False,             # keep paid routes out of automatic fallback
)
```

`SmartModelRouterAdapter` narrows the router config to the selected route for
that call, passes messages/tools/vision, sets `max_fallbacks=0` /
`retry_attempts=0` so the manager owns fallback/uncertainty, and enforces the
existing paid approval/free allow-list.  The existing `ModelRouter` remains the
execution engine; no second router is introduced.

If the existing dispatcher cannot accept an adapter result/route metadata,
keep the existing call path and inject only the selected route/metadata through
the smallest compatible interface; report the exact mismatch to GPT-2.

## 3. Telegram / Progress Dashboard

Attach the bridge to the existing event bus/controller:

```python
from ai_team.telegram_model_bridge import TelegramModelEventBridge

bridge = TelegramModelEventBridge(
    sender=existing_telegram_send,  # existing controller function; no token here
    on_error=lambda exc: log_warning("model event bridge", exc),
)
bridge.start(existing_model_event_bus)
# on shutdown: bridge.stop()
```

The manager must be the emitter (it already emits `model.selected`,
`model.switched`, `quota.exhausted`, `route.blocked`, `route.recovered`,
`catalog.updated`, `completion.completed` via `ModelEventBus`).  For a task
running on the existing path, emit the same `ModelEvent`s from the wrapper when
the route changes; do not duplicate GPT-4's progress work — use
`progress_event`/the neutral event contract and the existing dashboard.

On model switch during a task, the bridge sends the `model.switched` card
(from/to, reason, quota/cooldown/attempts) to the existing Telegram progress
dashboard.  `render_status` can be sent periodically/on demand with
`{"agent_id": result}` assignments and recent switch events.

## 4. Configuration and safety

- FREE_FIRST remains the default.  Paid routes are separate and require
  `allow_paid=True` plus the existing paid approval/allow-list; the adapter
  refuses unconfirmed free routes and unapproved paid routes.
- Trial credits are not automatic; a separate explicit permission is required.
  Do not spend trial balances on probes/tests.
- Keep the free-route allow-list, Router Policy, budgets, quotas,
  cooldown/retry/fallback and `uncertain_result` behavior unchanged.  The
  manager reads/uses quotas; it does not rewrite protected policy files.
- Do not connect TokenClub or enable paid-provider bypasses.
- Unknown tariffs stay `UNKNOWN`; no free claim from catalog presence.
- 401/403/billing/payment errors are not auto-switched; uncertain outcomes
  hold quota and require operator release/confirmed recovery.
- Preserve existing message/tool/streaming interfaces; the adapter augments
  capabilities and passes them through.

## 5. Verification before enabling

1. Run the GPT-5 test suite (mock-only; no real paid requests):
   ```bash
   python -m pytest tests/test_model_catalog.py tests/test_discovery_registry.py \
     tests/test_smart_model_manager.py tests/test_router_adapter.py \
     tests/test_quota_ledger.py tests/test_model_cli.py -q
   ```
2. Add an integration smoke test with mock providers: two free providers, one
   paid provider, quota exhaustion on the first, switch to the second, status
   card includes counts/reason, and paid is never used in FREE_FIRST.
3. Verify the existing dispatcher still executes a normal request with the
   adapter (same messages/tools/streaming behavior) and that a 401 does not
   trigger a paid/auto switch.
4. Verify shared quota concurrency with at least two agents on one API key and
   restart recovery (quota/usage preserved).
5. Check the Telegram dashboard receives the switch event without duplicate
   GPT-4 progress updates.

## 6. What is already integrated vs. what remains

Integrated in GPT-5 branch:
- catalog, quota ledger, smart manager, router adapter, event bridge, report,
  CLI, tests and docs.

Exact contract for GPT-2/GPT-3 wiring (no protected file edits required):
- Construct one `ModelCatalog(state_home=..., registry=...)`, one
  `QuotaLedger(state_home=...)` (same persistent state home as AI TEAM) and one
  `SmartModelManager(catalog, ledger=...)` per process; share them across
  agents/threads.  Both stores use SQLite WAL and are safe across processes.
- Wrap the existing `ModelRouter` in `SmartModelRouterAdapter(manager,
  router_factory=existing_factory, base_config=existing_config)`.  The adapter
  re-checks Router Policy/paid approval for every fallback route before creating
  a router; keep `base_config` unmodified (the adapter deep-copies and narrows
  `max_fallbacks=0`, `retry_attempts=0`).
- Catch `UncertainResult`: do **not** retry or fall back; keep the task
  blocked/quarantined.  Only an explicit operator action may call
  `ledger.release_uncertain(reservation_id)` (the manager blocks that route
  with `uncertain_pending` while the ledger reservation is uncertain).
- Catch `RouteBlocked`/`RouteNotApproved`: stop and notify the owner; do not
  switch to paid/TokenClub or relax policy.
- Catch `RouteUnavailable` (`quota_exhausted`, `all_routes_cooled`,
  `quota_ledger_error`): surface the reason/attempts/cooldown; never bypass
  budgets or silently use a paid route.
- Attach `TelegramModelEventBridge(sender=existing_sender)` to the manager's
  `ModelEventBus`; it filters secrets/prompts, escapes HTML, de-duplicates
  event IDs and contains sender failures.  `catalog.updated`/`completion.completed`
  events can be forwarded through `progress_event`.
- On shutdown call `catalog.close()` and `ledger.close()` if this process owns
  them; do not mutate policy/config files from the library.

Prepared interface, requires GPT-2 wiring:
- replacing the dispatcher's model-choice point with `SmartModelRouterAdapter`
  (or the minimal route/metadata injection if the dispatcher cannot accept it);
- constructing the catalog/ledger/manager at process startup and attaching the
  event bridge to the existing Telegram controller/bus;
- any provider-specific catalog/rate-limit adapters beyond the generic
  `/models`/registry path.

Not changed: Router Policy, free-route allow-list, budgets, quotas,
cooldown/retry/fallback, `uncertain_result`, paid controls, TokenClub, other
agents' worktrees/branches.