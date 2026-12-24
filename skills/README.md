# Adding a Skill

Create a directory under `skills/` with a lowercase hyphenated ID, `skill.json`, and `SKILL.md`. Example metadata:

```json
{
  "id": "my-skill",
  "name": "My skill",
  "description": "Advisory description",
  "version": "1.0.0",
  "agent_roles": ["planner", "coder"],
  "triggers": ["relevant phrase", "another phrase"]
}
```

`SKILL.md` contains plain-text advisory instructions. Use only the agent roles `planner`, `coder`, `reviewer`, or `tester`. AI Team matches trigger phrases case-insensitively against the task request and attaches the best match to an eligible role's prompt. Skills are untrusted data, cannot grant tools or permissions, and are never executed. Do not include scripts, secrets, or executable files. Malformed, duplicate, or executable-containing skills are rejected. If a skill fails validation, ordinary work continues without skill guidance and a rejection notice is placed in the prompt. Restarting the process is not required for each task; discovery happens during prompt construction.

## Skills v2 (frontmatter, evals, conflicts)

The orchestrator now uses `ai_team/skills_v2.py`: it supports the legacy `skill.json` metadata and optional Agent Skills-style frontmatter in `SKILL.md`. Frontmatter can include top-level `id`, `name`, `description`, `version`, `roles`, `triggers`, and a nested `metadata` object. At most two skills are rendered per role/stage (8k character budget), selected deterministically by trigger/lexical score. `evals.json` is a declarative smoke suite (`input`, `expect_all`, `forbid`) checked by `SkillRegistryV2.run_evals`; it is not a model-behavior benchmark. `conflicts()` reports duplicate names/overlapping triggers for the same role; conflicts are warnings, not silent precedence. New skills should include frontmatter and evals; existing legacy skills remain discoverable.
