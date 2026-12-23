# Security audit report — Gitleaks

**Date:** 2026-12-22  
**Repository:** `zigzag523/ai-team`  
**Audit type:** local secret-pattern scan (Gitleaks)  
**Status:** **NOT CLEARED — manual classification required**

## Executive summary

Gitleaks reported:

- **11 findings** in the checked working-tree files.
- **17 findings** in the Git history reachable from the locally available refs.
- All reported findings are classified by Gitleaks as `generic-api-key`.
- Every reported path is under `tests/`.
- No secret values are reproduced in this report. The report does not establish that the findings are real credentials, and it does not establish that they are all false positives.

The working-tree and history counts describe different scan scopes and may overlap. They must **not** be added together as a count of unique secrets.

**Conclusion:** the repository is not security-cleared. Findings require review against the test intent and expected fixture values before they can be allowlisted or treated as incidents.

## Environment and repository state

- Device/environment: Android Termux on POCO X7 Pro; scan executed in Debian 13 (Trixie) via proot.
- Architecture: `aarch64`.
- Gitleaks: `8.30.1` (official Linux ARM64 release; archive SHA-256 was verified before installation).
- Repository working directory: `~/AI-TEAM-VALIDATION/ai-team` in Termux, mounted into Debian.
- Default branch: `main`.
- Recorded local HEAD at the time of validation: `d26dc0bb1291773f2de5a3c51cd649e0c773d460`.
- Working tree: clean (`git status --short` produced no entries).
- Local Git repository was not shallow.
- Locally available refs: 60.
- Commits reachable from those local refs: 552.

These ref/commit counts describe the local clone at scan time. They do not prove that every remote branch or server-side ref had been fetched. The history result must therefore be read as covering refs available locally to the scan, not as a guarantee about every ref that may exist on GitHub.

## Results

### 1. Working-tree scan

Command used (report output was redacted):

```sh
gitleaks dir --redact=100 .
```

Result: **11 findings**, all `generic-api-key`, all in test files.

| File | Findings |
|---|---:|
| `tests/test_openrouter_gemini_reliability.py` | 1 |
| `tests/test_secret_patterns_unified.py` | 1 |
| `tests/test_router_patch.py` | 1 |
| `tests/test_acceptance.py` | 2 |
| `tests/test_task_store.py` | 1 |
| `tests/test_project_memory.py` | 1 |
| `tests/test_ai_team_orchestrator.py` | 3 |
| `tests/test_release_security_regressions.py` | 1 |
| **Total** | **11** |

### 2. Git-history scan

Command used (all output was redacted):

```sh
gitleaks git --log-opts="--all" --redact=100 .
```

Gitleaks returned exit code **1** because findings were detected; this is not evidence of a scanner crash.

Result: **17 findings** across **11 commits**, all `generic-api-key`, all in test files.

| File | Findings |
|---|---:|
| `tests/test_openrouter_gemini_reliability.py` | 2 |
| `tests/test_telegram_autonomy_panel_regressions.py` | 1 |
| `tests/test_secret_patterns_unified.py` | 1 |
| `tests/test_acceptance.py` | 2 |
| `tests/test_release_security_regressions.py` | 1 |
| `tests/test_project_memory.py` | 1 |
| `tests/test_task_store.py` | 2 |
| `tests/test_original_audit_p2.py` | 2 |
| `tests/test_original_audit_p1.py` | 1 |
| `tests/test_router_patch.py` | 1 |
| `tests/test_ai_team_orchestrator.py` | 3 |
| **Total** | **17** |

Commits containing findings (abbreviated to 12 characters):

```text
926f5ab5a119
e0cc482edb0a
1b669a7d3d78
447d7d787ce9
c0f27c1d3a3e
c840348bcb8b
c0a06c31bf04
1eec8dd9c023
b9e93ccb8064
9f1843928d50
aabc8abcecb3
```

## Classification and confidence

A safe contextual review showed that the matches occur in test code and include test markers, redaction-related examples, and calls that appear to exercise secret detection or application behavior. This is suggestive of test fixtures, but context alone is not enough to certify them as harmless.

An attempt to classify the findings from the redacted JSON report could not reliably recover the needed per-finding metadata. It returned **17 items requiring manual verification**. This is a limitation of that classification attempt, not a determination that all 17 are genuine secrets.

| Question | Current conclusion |
|---|---|
| Confirmed real credential exposed? | Not confirmed |
| Confirmed all findings are false positives? | No |
| Findings isolated to test paths? | Yes, in the scanned scopes |
| Secret values disclosed in this report? | No |
| Security clearance granted? | **No** |

## Recommended next actions

1. Review each finding in its original test context without copying secret-like values into issues, chat, logs, or public reports.
2. Determine whether each match is a deliberately synthetic fixture, a placeholder, or a real credential.
3. If a real credential is identified, revoke/rotate it at its provider first, then assess exposure and clean the affected history using an approved repository-maintenance plan.
4. If a match is conclusively a synthetic fixture, use a narrowly scoped Gitleaks allowlist or revise the fixture to avoid realistic credential patterns. Document the reason; do not broadly suppress `generic-api-key`.
5. If broader remote-ref coverage is required, obtain an up-to-date complete clone/ref inventory in a controlled environment and repeat the history review there. Do not interpret the local `--all` scan as proof that unfetched server refs were covered.
6. After classification/remediation, run the project’s normal test and CI checks separately. This security scan did not run or certify the test suite.

## Safety and handling

- No real token, password, API key, or raw Gitleaks report is included here.
- Do not publish raw, unredacted scanner output.
- Do not make the main repository public based on this report.
- Do not rewrite Git history or rotate credentials solely on the basis of an unclassified pattern match.
- Keep the original audit artifacts access-controlled; share only redacted summaries.

## Повторная проверка 2026-12-23

- Исходные 11 working-tree и 17 history-находок перепроверены по путям из отчёта:
  все находятся под `tests/`.
- Значения находок не читались/не публиковались; повторный redacted отчёт даёт те же
  классы `generic-api-key`.
- Это **не** классификация: подтвердить, что все — синтетические фикстуры, по отдельности
  не удалось; широкий allowlist не добавлялся.
- Статус остаётся **NOT CLEARED**; security clearance не выдаётся.

## Final status

**GITLEAKS SCAN: FINDINGS DETECTED**  
**MANUAL CLASSIFICATION: PENDING**  
**SECURITY CLEARANCE: NOT GRANTED**  
**PUBLIC RELEASE RECOMMENDATION: HOLD pending classification and remediation**
