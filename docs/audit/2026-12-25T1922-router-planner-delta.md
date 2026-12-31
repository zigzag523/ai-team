# Router & Provider Platform Planner — RECOVERY delta

**Routine/Run:** `router-planner` · `router-planner-20261225T1922Z` · 2026-12-25T19:22Z (UTC+06 2026-12-26 01:22)
**Phase:** RECOVERY, read-only inventory. **Claim:** none (нет Hub `CLAIM_REQUEST`/assignee/lock).
**Base main:** `abbae4f823d60672a7b84a79db6b58a98640dacb` (#121 merged 2026-12-25T16:42:01Z; `git log abbae4f..origin/main` пусто; нет коммитов после 17:45Z).
**Источники:** Hub #45 до 19:20:11Z; GitHub Issues/PRs (81/42 open); `coordination/STATUS.md`, `TASKS.md`, `DECISIONS.md`, `OWNERSHIP.md`, `PROTOCOL.md`, `LOG.md`, `state.json`; code inspection `ai_team/router_request.py`, `ai_team/router_budget.py`, `llm_router.py`, `ai_team/config_health.py`; `tests/test_router_request.py`; отчёты bug-hunter #17/#18, merge-gate #16/#17, chief-planner #10, security-planner, execution-planner 19:02Z.
**Секреты:** только синтетические фикстуры; значения не печатались.

## 1. Delta с 18:21Z (прошлый router-planner отчёт)

1. **Новых коммитов/PR/Issues после 18:00Z нет.** `git fetch` → `origin/main = abbae4f`; `git log abbae4f..origin/main` пусто. `gh pr list` 42 open, `gh issue list` 81 open; 0 assignees/claims; 0 Proposed/Ready/In Progress. #205 — единственный новый intake (17:57:20Z), обновлён 18:21:56Z (label `bug,Blocked`, `Proposed` снят), 0 assignees.
2. **Hub-активность после 18:21Z:** bug-hunter TEST-HEALTH #18 (19:20:11Z), merge-gate delta #17 (19:10Z), chief-planner DELTA #10 (18:54Z), security-planner (19:00Z), executor-2 (18:24Z), planner-qa (18:22Z). Новых коммитов/PR/Issues в этих отчётах нет.
3. **bug-hunter TEST-HEALTH #18 (новая деталь):** PR #204 merged 15:35:22Z; его py3.11 job failed 15:36:28Z с `OSError: [Errno 39] Directory not empty` в teardown `test_heartbeat_is_written_for_supervisor_monitoring` (daemon thread heartbeat пишет в `TemporaryDirectory` во время cleanup). Определение: **FLAKY/TEST (known), не product/config/infra**; #204 не менял тесты/supervision/telegram_controller; main CI 12/12 success @16:42:04Z; full suite @abbae4f 1256/433, 0 failed, 82.68 s. Механизм не воспроизведён локально (scratch 4/4), но известен в `VALIDATION_REPORT.md:103`/`LOG.md:52`. Для test owner: stop/join или не стартовать daemon thread в этом тесте; `ai_team/telegram_controller.py` — GPT-4/TRACK-PR-071, owner row для теста отсутствует.
4. **merge-gate #17 (19:10Z):** 0 ELIGIBLE / 0 merge/close; fresh inventory 42 PR/81 issues; head drift 0/42; 34 MERGEABLE/8 CONFLICTING; 5 CLEAN/29 UNSTABLE/8 DIRTY; 0 claims. #205 BLOCKED F-05 (нет owner row для `tests/test_router_request.py`; source row `router_request.py`/`router_patch.py` → GPT-3 per `OWNERSHIP.md:213`). #203: base `a5ac958` (4 behind abbae4f), 24 files/+1673/−57, MERGEABLE/CLEAN, но mixed `only_cooling_down`, size/scope/no claim. #186: validator 10 errors/8 warnings exit 1, base `41af1785` 5 behind. #123: duplicate #71 + GPT-4 telegram scope + base 17 behind. 0 PR/issue updates after 18:00Z.
5. **execution-planner delta 19:02Z (процессный finding, не merge):** 16:41Z batch использован `merge_batch.sh`, который требует base=main, но пропустил 9 PR, без Hub record/CLAIM, `mergedBy=zigzag523` → ad-hoc/manual bypass единого gated path. Content audit: #5 metrics module отсутствует на main; #11/#13 добавляют старый 262-line `worktrees.py`, который вернёт регрессию 353-line main; #26 wholesale no (`llm_router.py` 1347 deletions); #135 head `5231ef04` = #123 head, отдельный main-delivery нет. Не делать mass revert/reopen без evidence/GPT-2.
6. **Моя code inspection на `abbae4f` подтверждает точные Router-дефекты** (детали в §2):
   - #205 F1: `ai_team/router_request.py:441` `reasons=(str(exc),)` и `:460` `... {exc}`; `grep -c redact|SECRET_PATTERNS|contains_secret_like_text` = 0; модуль не импортируется production (`tool_runtime.router_request_fn` → `ModelRouter.generate`) → LATENT, HIGH if #111 wires.
   - #198: `router_request.py:486` вызывает `release(ticket, "not_sent")` позиционно; реальный `release_router_budget` в `ai_team/router_budget.py:186-195` имеет keyword-only `not_sent` и при `not_sent is not True` raises `ValueError`; `router_request.py:487-490` глотает ошибку → reservation leaks. Тест `tests/test_router_request.py:103-104` использует `fake_budget.release(self, ticket, reason)` и проверяет фейк, а не real primitive; 19/19 проходят (0.44 s, перезапущено 19:22Z), пока дефект жив.
   - #199: `router_request.py:133-146` вызывает `load_config()`/`load_policy()` без typed pause; corrupt `router.json` → `JSONDecodeError`/`RuntimeError`, corrupt policy → `RouterPolicyError` (bug-hunter 18:09/18:45, 3/3). Нужен typed pause на consumer boundary, а не ослабление core loaders.
   - #184: `router_request.py:456-470` цикл ловит `Exception` и делает `continue` без проверки `uncertain_result`/`RouterTransientError`; `llm_router.py:1736-1810` в `generate` корректно terminalит uncertain/transient, но `router_request.execute` — отдельный transport loop и этого не учитывает. Bug-hunter 3/3: route 1 `RouterTransientError(uncertain_result=True)` → route 2 dispatched, `ok`, 2 calls.
   - #203 blocker **не router-core**: `only_cooling_down` живёт в `ai_team/config_health.py:361` на `fix/termux-launch-readiness`. Docstring: "True when a role is set up correctly and only waits out a provider limit", но реализация возвращает True при `not ready` и любом cooldown item не в `missing`; mixed missing key + cooldown для другой пары → True. Тест `tests/test_launch_readiness.py:112-114` покрывает key present vs all-missing, но не mixed. Router hunk PR #203 (`router_patch.py`/policy) security-clean per security-planner 17:58Z; это blocker config_health/scope/size/stale, не router-core.
7. **Registry по-прежнему stale:** `coordination/state.json` `updated_at 2026-12-25T04:26:40Z`, main `41af1785`, 36 tasks/16 open PRs; нет строк #121/#184/#203/#205/#186–#189 и closures. `STATUS.md`/`TASKS.md`/`PR_INVENTORY.md` 15:00:33Z, `LOG.md` 12:12:08Z, `OWNERSHIP.md` 15:38:11Z (source rows only; нет test row для `tests/test_router_request.py`). GPT-1 refresh needed; этой Routine coordination-файлы не правила.

## 2. Router domain audit на main `abbae4f`

### 2.1 #205 — F1 unredacted exception text (единственный actionable Router intake)

- `ai_team/router_request.py:441`: `reasons=(str(exc),) + decision.reasons` для `RouterBudgetError` (budget exhausted).
- `ai_team/router_request.py:460`: `failures.append(f"{route['provider']}/{route['model']}: {type(exc).__name__}: {exc}")` для любого transport exception.
- Публичные поля `RouteDecision.reasons` / `RouteFailure.reasons`; `grep` redaction = 0. Synthetic repro (security-planner/bug-hunter): budget error с passphrase len 56 → reasons; transport exception с Bearer len 79/102 → failure reasons. Не секрет-лексикон, а live exception text.
- Модуль не импортируется production (`tool_runtime.router_request_fn` использует `ModelRouter.generate`) → LATENT; HIGH если #111 подключит `router_request`.
- Не дубль #184/#134/#136/#137/#199/#164/#165; #205 scope: `router_request.py` + focused regression tests, new serial branch from `abbae4f`, ≤800/20, без rebase/amend #121.
- #121 merged, но governance deviation: 0 approvals, 883>800, без ADR-0002/Hub record. Это не блокирует content fix (new branch, не amend).

### 2.2 #198 — reservation leak на `transport=None` (PR A, contract gap)

- Production: `router_request.py:486` `release(ticket, "not_sent")`; `ai_team/router_budget.py:186-195` `release_router_budget(ticket, reason="not_sent", *, not_sent=False)`; при `not_sent is not True` raises `ValueError("release допустим только при доказанном not-sent...")`; `router_request.py:487-490` `except Exception: pass`.
- Фейк в `tests/test_router_request.py:103-104`: `def release(self, ticket, reason)` принимает positional и просто пишет в `released`; тест `test_missing_transport_pauses_and_releases_reservation` (305-311) проверяет `budget.released[0][1] == "not_sent"` на фейке, а не real 0/0. Поэтому 19/19 green, а leak жив.
- Bug-hunter #17/#18: live `execute(transport=None)` → ledger `1/513` (attempts 1, local eval 513); control с `not_sent=True` → `0/0`. Regression обязана bind real `release_router_budget` (или keyword-only contract stub) и assert 0/0 после `execute(transport=None)`.
- Это часть P0 PR A, не отдельный тикет.

### 2.3 #199 — corrupt config/policy вместо typed pause (PR A)

- `router_request.py:133-146`: `config = request.config if ... else load_config()`, `policy = ... else load_policy()` без try/except; `plan`/`execute` не оборачивают загрузку.
- Bug-hunter 18:09/18:45 (3/3): corrupt `router.json` → `RuntimeError ... JSONDecodeError`; corrupt policy → `RouterPolicyError`; valid control → ok.
- Требование: consumer-level typed pause (`PauseCause.CONFIG_INVALID`/существующий тип) для corrupt/invalid; missing files остаются safe/generic; не ослаблять `llm_router.load_config`/`router_policy.load_policy` в core.
- Часть PR A, не отдельный тикет.

### 2.4 #184 — uncertain first attempt не терминален в `router_request.execute` (PR A/PR B)

- `router_request.py:456-470`: `except Exception as exc: failures.append(...); continue` — fallback на следующую route без `uncertain_result`/`is_uncertain_router_error`.
- `llm_router.py:1736-1810`: `generate` корректно terminalит `is_uncertain or terminal_transient_http` (raise), но `router_request.execute` не вызывает `generate` и не проверяет flags.
- Bug-hunter 3/3: route 1 `RouterTransientError(uncertain_result=True)` → route 2 dispatched, `ok`, 2 calls. Требование: первая uncertain/transient попытка terminal; no same-route/next-route fallback; cooldown/mark_route_failed; typed failure reasons.
- Часть PR A (или PR B, если #184 после #198/#199); serial по одному файлу.

### 2.5 #203 — blocker config_health, не router-core

- `fix/termux-launch-readiness:ai_team/config_health.py:361` `only_cooling_down`: `not health.get("ready") and any((provider,model) not in missing for cooldown...)`. Docstring обещает "role set up correctly and only waits out a provider limit"; mixed missing key + cooldown другой пары даёт True.
- `tests/test_launch_readiness.py:112-114`: ключ present vs все missing; mixed не покрыт.
- PR #203: 24 files/+1673/−57, base `a5ac958` 4 behind abbae4f, MERGEABLE/CLEAN, но stale + size/scope/no claim; router hunk security-clean. Не мержить в текущем виде; fix predicate + mixed regression + rebase/split/scope/claim или successor.

### 2.6 Остальные Router/platform PR (незавершённые)

- **#25** provider transport/billing safety: non-main base `integration/validate-pr23-pr24`, 147 behind; не merge/cherry-pick wholesale; carry forward только missing behavior.
- **#26** router policy/budget/cooldown: non-main base, 147 behind; **wholesale no** — `llm_router.py` 1347 deletions; не merge.
- **#49** RTR-02/05/07 fail-closed: frozen/conflicting, no new CI; не vehicle.
- **#73** model catalog/quota/FREE-first: size >800/20f, stale old CI; not eligible; umbrella #111.
- **#103** draft revert #100/#101: conflicting, revert, не vehicle.
- **#186** docs/registry: validator 10/8 exit 1, base 5 behind; не Router core.
- **#121** merged; governance deviation record/disposition, не re-land.
- **#111** umbrella issue для slice 1; не PR.

## 3. #205 — spec + vertical ticket draft (не публиковать в RECOVERY)

Это черновик по `to-spec`/`to-tickets`; публикация Issue/label `Proposed` отложена до post-Recovery (фаза запрещает Issues) и до owner/GPT-2 disposition + GPT-1 F-05 test row.

**Problem Statement.** Public `RouteDecision.reasons`/`RouteFailure.reasons` могут содержать raw exception text, включая секреты (passphrase/Bearer), при budget-exhausted или transport-failure. Сейчас это LATENT, но станет HIGH, если #111 заведёт `router_request` в production; #121 уже merged, а модуль не wired.

**Solution.** Никогда не persist raw exception text: прогонять candidate text через shared detector/redactor, при secret-like заменять на typed placeholder, сохранять provider/model/exception class для triage; для `RouterBudgetError` — стабильный typed reason + optional redacted diagnostic; для transport failure — provider/model/exception class + redacted message. Regression на synthetic passphrase/Bearer; non-secret control unchanged; FREE_FIRST/policy не трогать.

**User Stories (сокращённо):**
1. Как пользователь/ops, я вижу в `RouteDecision.reasons`/`RouteFailure.reasons` типизированную причину и не секрет.
2. Как security, я гарантирую, что synthetic passphrase/Bearer не попадают в public reasons/logs/CLI/Telegram.
3. Как developer, я получаю provider/model/exception class для triage без raw text.
4. Как tester, я проверяю budget-exhausted и transport-failure с synthetic secrets и non-secret control.
5. Как router, я сохраняю FREE_FIRST fail-closed и не меняю выбор маршрута.
6. Как maintainer, я не ломаю #121/#111 и не re-landing merged slice.
7. Как owner/GPT-2, я получаю ≤800/20 PR с references #205/#121/#111 и planner-qa 16/16.
8. как operator, я вижу, что non-secret ошибки остались прежними.

**Implementation Decisions:**
- Shared detector/redactor (существующий `contains_secret_like_text`/redactor) + `_public_reason` helper; не новые модули/архитектурные слои.
- `RouterBudgetError`: typed reason (budget exhausted) + redacted optional; не `str(exc)`.
- Transport failure: provider/model/exception class + redacted message; не `{exc}`.
- Поведение для non-secret — unchanged; FREE_FIRST/policy/selection не меняются.
- New serial branch from `abbae4f`, ≤800/20, без rebase/amend #121; GPT-3 source + GPT-4 tests; PR references #205/#121/#111.
- Ф-05: нужен owner row для `tests/test_router_request.py` (GPT-1) или GPT-2 exception; иначе BLOCKED.

**Testing Decisions:**
- Focused: synthetic passphrase/Bearer на budget-exhausted и transport-failure; assert public reasons не содержат secret-like substring и сохраняют typed context; non-secret control unchanged; `pytest tests/test_router_request.py -q`; full suite; compileall/diff-check; CI 3.11–3.13; planner-qa 16/16; no live/paid/Telegram/production.
- Prior art: `tests/test_router_request.py` 19 tests, `tests/test_appsec_redaction.py` 10/7; но #205 нужно именно public reasons, а не helper-only.

**Out of Scope:** #184/#134/#136/#137/#199/#164/#165; изменение `llm_router.generate`; re-land #121; paid routes; новый архитектурный слой.

**Further Notes:** #205 body 3023 chars, 16/16 content; BLOCKED F-05; label `bug,Blocked`, 0 assignees; no fix on main. После owner/GPT-2 + GPT-1 row → planner-qa re-validate → Ready/claim → PR A serial с #198/#199/#184.

**Vertical ticket (local draft):**
- Title: `Redact public RouteRequest reasons (#205)`.
- Blocked by: `None (after F-05 owner row/GPT-2 disposition)`.
- What to build: end-to-end redaction/typed reasons in `router_request.py` + focused regression; не layer-by-layer.
- Acceptance: (1) synthetic passphrase/Bearer не в public reasons; (2) typed context preserved; (3) non-secret behavior unchanged; (4) focused/full/CI/compileall/diff-check green; (5) no secrets in commit/PR; (6) PR references #205/#121/#111, ≤800/20, serial from abbae4f, no rebase/amend #121; (7) planner-qa 16/16.
- Status: `Proposed` (локально; не публиковать в RECOVERY).

## 4. Что выполнено / не выполнено

**Выполнено:**
- Fresh inventory: `origin/main = abbae4f`, 0 commits after 17:45Z, 42 open PR/81 open issues, 0 assignees/claims, 0 Proposed/Ready/In Progress; #205 labels/body/updatedAt.
- Code inspection: #205 :441/:460, #198 :486 + `router_budget.py:186-195` + fake test :103-104, #199 :133-146, #184 :456-470 vs `llm_router.py:1736-1810`, #203 `config_health.py:361` + test :112-114; `grep -rn router_request --include=*.py .` без tests — только runtime_monitor counters и `tool_runtime.router_request_fn` (def), нет импорта `ai_team.router_request`.
- Focused `pytest tests/test_router_request.py -q` → **19 passed in 0.44 s** (19:22Z).
- Registry timestamps/contents; #205 content 16/16 per planner-qa, BLOCKED F-05.
- Hub comment `8074504353` posted 19:23:41Z (delta + #205 spec/ticket draft not published); Hub read through 19:20:11Z before it; no new PR/issue/commit.

**Не выполнено (по RECOVERY):**
- Исходники/тесты/`coordination/**` не тронуты; no commit/push/PR/Issue/merge/close/claim/lock; no branch/worktree deletion; no force-push/direct main; no live/paid/Telegram/Termux/production/deploy; secrets not printed.
- #205 не исправлен; нет owner/GPT-2 disposition; #198/#199/#184 не исправлены; #203 не исправлен; registry не обновлён.

## 5. Следующее действие / блокеры

1. **Owner/GPT-2:** record/disposition #121 + 11 non-main merges/13-PR batch; approve #205 ownership (`router_request.py` GPT-3 + test row/exception) и P0 PR A; refresh registry/docs to `abbae4f`.
2. **GPT-1:** F-05 test row для `tests/test_router_request.py` (или GPT-2 exception) + registry refresh; затем planner-qa re-validate #205 → Ready/claim.
3. **Router-planner/executor:** PR A from `abbae4f`, ≤800/20, serial: #205 redaction/typed reasons; #198 real keyword-only `release_router_budget` + 0/0; #199 typed pause; #184 terminality. GPT-3 source/GPT-4 tests; focused/full/CI; PR `Closes #205` (и related #198/#199/#184); no rebase/amend #121. Then PR B: #184 + #134/#136/#137.
4. **#203:** fix mixed `only_cooling_down` + mixed regression; rebase/split/scope/claim или successor; не мержить в текущем виде.
5. **#186:** fix validator roster или close; rebase (5 behind).
6. **Registry/hygiene:** GPT-1 refresh; #90/#124 flake ledger; #204 py3.11 ENOTEMPTY known flake; untracked `17:00Z`/`docs/audit/` pre-existing.

**Блокеры:** нет claim/owner для #205; #203 governance/size/stale/mixed predicate; #186 validator; #121 follow-up не зарегистрирован; registry mirror gap; 11 non-main merges/13-PR batch без GPT-2 record; 16:41Z manual batch bypass.

**STATUS: REVIEW** — 0 claimable/0 action для этой Routine; #205 требует owner/GPT-2 disposition + F-05 test row до фикса; 0 eligible PR.
