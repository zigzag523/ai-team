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
