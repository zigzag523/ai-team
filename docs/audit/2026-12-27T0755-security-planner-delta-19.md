# SECURITY-PLANNER · DELTA #19 — 2026-12-27T0755+06 (2026-12-27T01:56Z)

run `security-planner-20261227T0755Z` · base main `26b29258b5813073b2c4ebef6687bb10ed13d4a3` (#217 squash 15:11:40Z) · PR #218 head `ce594af1ab2daf35c7d23245b394095ad4e3d1ea` (open, CLEAN, no review) · CLAIM: none · READ-ONLY + this audit file.

**Hub-комментарий не опубликован:** `gh api` POST к issues/45 заблокирован cron-политикой remote-write (`approvals.cron_mode: deny`); повторно не пробовал. Тело ниже / в этом файле.

**Статус: REVIEW / IDLE** — новых чистых security-дефектов нет; N-1, N-2/S-1, S-2 (конкретный repro), S-8 сохраняются; PR #218 — GOV_HOLD (гovernance, не security). 0 open Issues; 1 open PR; 0 claims/locks. Новые коммиты/commits на PR-ветке — нет.

## 1) Свежее состояние (01:45–01:58Z)

- `origin/main == local main == 26b2925`; 0 коммитов после #217; tag `v0.1.0` `5b75ee97` +1; CI main 12/12 @15:11:42Z (no new runs).
- Локальный HEAD `ce594af` (PR #218, 1 commit ahead of main), working tree clean except untracked `17:00Z` (junk, not secret) и `docs/audit/`; 0 коммитов на PR-ветке после `ce594af`; `git diff --check` clean.
- PR #218: open, non-draft, base `26b2925`, 11f/+257/−39, MERGEABLE/CLEAN, 0 reviews, CI 16 SUCCESS/3 NEUTRAL/1 netlify-без-вывода, update 00:42:02Z — без новых коммитов. **Не main.**
- 0 open Issues; 1 open PR (#218); `state.json` 36 tasks, 0 in_progress/0 locked/0 claims (updated_at 2026-12-25T04:26:40Z, stale registry — известный governance-дефект, не security).
- Hub #45: последние комментарии — chief inventory #36 (`8109049282`), execution-planner #35 (`8109178729`, N-4), router #37 (`8109015969`), merge-gate #56 (`8108572463`), planner-qa #52 (`8107928892`); новых claim/lock/assignment после 00:51:50Z нет.
- `coordination.validate` 0 errors/8 warnings, exit 0; `scripts/health_check.py` OK; локальный full suite на `ce594af` 1427/466, 0 failed (99.86 s); main clean 1422/466 (BH-33). CI ≠ Termux/VPS.

## 2) N-1 — Orchestrator exception leak (сохраняется, clean main `26b2925`)

`.codex/tools/ai_team_orchestrator.py:955-959` (generic generate → `RouterPausedError` с `str(exc)`, 400-char без redaction) и `:995-1002` (budget/policy reserve → `message = str(exc)`, full raw); `safe_error_summary` импортирован, но не используется в этих ветках. Probe `/opt/data/cache/scratch/probe_orch_leak.py`: 5/5 режимов (`generic`/`budget`/`policy`/`budget_reserve`/`policy_reserve`) → `LEAKS_TOKEN True` (synthetic token only; значение не печаталось). Generic generate-исключение production-reachable; reserve latent, но нарушает инвариант «no raw provider text». Severity **Medium**. Нужен маленький security PR + synthetic 5-mode regression + FP-контроли; без raw `str(exc)`.

## 3) N-2/S-1 — residual attribution (сохраняется; T1 закрывает только E)

- `DefaultLauncher.terminate(live, None)` → killed (supervisor.py:225-229, `process_matches(None)=True`); `reap_group_after_crash` при unreadable `read_stat` → killed (guard только при `leader is not None`); `process_reaper.reap_process/reap_tree/reap_group(None)` → killed (None = unknown). **T/R/P/U residual подтверждены** (probe на PR head).
- T1 (`reap_group_after_crash`, live leader + identity None/mismatch → forbidden) закрывает только **E**; A/C/F/G остаются. One unified S-1 PR (None→forbidden/opt-in, identity-aware terminate/dispatcher, unreadable stat, positive control, observability, F-05 rows).
- Пересечение с N-4: N-4 fix manifest (execution-planner #35) требует `process_reaper.reap_process(holder.pid, expected_starttime=..., grace, kill_grace)` — identity-checked, **no bare pgid**, protected/self/parent исключения. S-1 unified PR и N-4 затрагивают `ai_team/dispatcher.py` (+возможно `process_reaper.py`/`leases.py`) → **сериализовать, не параллельно**; один владелец файла. N-4 — reliability/liveness (stuck busy/false idle), не security; но решим это только identity-checked reaping, иначе S-1-регресс.

## 4) S-2 — redaction container under key: конкретный repro (новое доказательство, не новый дефект)

Synthetic probe `/opt/data/cache/scratch/probe_redaction3_20261227.py` (Py3.13 org venv, PR head, offline; только синтетические значения, не печатались):

| input (JSON string) | `contains_secret_like_text` | `runtime_monitor.redact` |
|---|---|---|
| `{"api_key": "<plain>"}` | True | masked |
| `{"api_key": ["<plain>"]}` | **False** | **leaks (raw)** |
| `{"api_key": {"v": "<plain>"}}` | **False** | **leaks (raw)** |
| `{"meta": {"api_key": ["<plain>"]}}` | **False** | **leaks (raw)** |
| `api_key: <plain>` (bare) | True | masked |

- `dict`/`list`/`tuple`/`bytes` как **объект** входа redact → не leak (маскируются/рекурсия); leak — именно **JSON-строка** с контейнером под ключом.
- Root cause: `contains_secret_like_text` (и канонический `secret_scan`) возвращает False для контейнера под ключом (#164 residual); `redact` применяет только `SECRET_PATTERNS` к строке, без key-aware структурной проверки. Это сочетание #164 (detector gap) + #165 (redaction boundary), не отдельная причина.
- Severity **Low–Medium** (требуется секрет под ключом в JSON-строке, переданном в redact; пути logs/events/attachments реально могут прийти как JSON-строка). Доказательство: table above; no live/paid.
- Действие: включить в unified redaction PR (#164/#165 serial after #164) — нормализовать JSON-структуры/контейнеры под ключом, использовать `contains_secret_like_text` на строке после распарсивания/рекурсии, synthetic regression + FP-контроли; не только `runtime_monitor`.

## 5) Остатки (reconfirmed)

- **S-8:** `SmartModelManager(route_guard=...)` optional, unwired; adapter `router_adapter.py` enforces separately; production adapter path safe, direct manager default still allows unallowlisted free route. Wire+test или documented gap; misleading comment.
- **T2 model_catalog:** explicit `billing["class"]`/`cost_class` → `CatalogError` (API break; in-repo caller нет; `clear_block` billing не передаёт). Нужен acceptance/CHANGELOG/API note; Low compat, fail-closed.
- **T3 check-provider:** exit 1 + «недоступно» на ветке; S-7 clean на PR head закрыт (main всё ещё exit 0 — не main).
- **T5 isolate:** owner-authored default off + ADR-0005; warning не enforcement; unattended `run`/`plan` без `--isolate` пишет в main worktree; `watch-all` только isolate=true. Owner decision; документировать residual.
- **#217 missing_choices:** `missing_choices` не в retry set → терминален после 1 вызова; low, scope не принят; #217 не закрывает (diff только CLI).
- **#164:** canonical `secret_scan` container-under-key False + quoted 257/300 False; residual сохраняется; `#164` — F-05-blocked (см. §6).

## 6) F-05 governance (уточнение, не новый дефект)

`coordination/OWNERSHIP.md` (2026-12-25) содержит F-05 owner rows для #165 (`project_memory.py`/`task_store.py`/`acceptance.py`/log redaction → GPT-11, GPT-2 decision; `runtime_monitor.py` → GPT-6) и #172 (`config_health.py`/`runtime_monitor.py` → GPT-6), но **нет строки для `secret_scan.py`/`tests/test_appsec_redaction.py` (#164)**. Следствие: #164 остаётся F-05-blocked; #165/#172 имеют owner rows, но **0 claims/locks** и #165 всё ещё требует GPT-2 decision + serial after #164; #172 может идти под GPT-6 после claim. `secret_scan.py` row — нужен GPT-1/GPT-2 (или exception), иначе #164 не заявится.

## 7) PR #218 — GOV_HOLD, не security finding

Merge-gate #56 @01:23Z и chief inventory #36: механические гейты чисты (non-draft, base main, 11f/+257 ≤800/20, MERGEABLE/CLEAN, CI, diff без секретов/чужого scope, 0 blocking-комментариев, 0 reviews/reviewDecision пустой, автор `AI Team <ai-team@local>` ≠ repo identity/claim не подтверждён). HOLD — governance (T2 API break, T5 default change/ADR-0005 самописан, T1 только E, нет owner/GPT-2 acceptance), **не новый security finding**. Safe order из merge-gate: T4 small → T1+full S-1/N-2 (security) → T2 → T3 → T5; security priority остаётся N-1 + unified S-1 до любых изменений supervisor/reaper.

## 8) Executed / not executed / next

**Executed:** fresh fetch/SHA/tag/ancestry; Hub scan (latest #35/#36/#37/#56/#52); PR #218 metadata/CI/diff-scope; local full suite (latest, no rerun); N-1 probe (5 modes); S-1 residual probe (T/R/P/U); S-2 redaction probe 2 (object containers) + probe 3 (JSON-string key variants); greps (`route_guard`, `configure_model`, `reap_group`, `process_matches`, `secret_scan`/OWNERSHIP); `coordination.validate`/health/diff-check; OWNERSHIP/state.json inspection.

**Not executed:** edits/commits/push/PR/Issue/merge/close/label/claim/lock/worktree/force-push/direct main; Hub comment (cron deny); live/paid/Telegram/Termux/production/deploy; secrets synthetic/not printed.

**Next (owner/GPT-2):** (1) N-1 small security PR + synthetic 5-mode + FP regression (unassigned; owner row/handoff или GPT-2 exception); (2) unified S-1 PR incl. N-2/A/C/F/G + F-05 rows, **сериализовать с N-4** на `dispatcher.py` (N-4 identity-checked only); (3) redaction container-under-key в unified #164/#165 PR (JSON-string repro), serial after #164; (4) `secret_scan.py` owner row для #164; (5) T2/T5 governance + route_guard wire/reword; (6) registry/docs refresh (state.json 25th/41af1785/16 false-open; MERGE_QUEUE отсутствует; jobs 10/10 vs docs PAUSED), hygiene `17:00Z`/`docs/audit`/S-7 test; (7) AC-4/AC-5/cron/stranded.

**Classification:** 0 open Issues; 1 open PR (not main, CI green, no review, GOV_HOLD); 0 new clean security defects beyond N-1; N-2/S-1, S-2 container repro, S-8 persist; F-05 rows for #165/#172 exist, #164 still blocked; no duplicates. Local full suite/CI green on PR head; CI ≠ Termux/VPS; secrets synthetic/not printed.