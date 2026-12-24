---
id: security-review
name: Security review
description: Review a scoped diff for secrets, authorization/IDOR, injection, unsafe deserialization, crypto, dependency, and destructive-operation risks. Report verified findings with file/line evidence and clearly label questions.
version: 1.0.0
roles: ["reviewer", "planner"]
triggers: ["security", "secrets", "auth", "authorization", "injection", "xss", "idor", "crypto", "dependency"]
metadata:
  eval: true
---

# Security review

1. Establish the exact scope: diff, untrusted input, trust boundaries, data touched, and deployment context.
2. Check in order: secrets/credentials, authentication/authorization/IDOR, input injection (SQL/HTML/shell/template), unsafe deserialization, crypto/randomness, dependency advisories, and destructive or irreversible operations.
3. For each finding give: severity, file:line, untrusted input/path, impact, evidence, and a minimal verification step. Separate confirmed defects from questions.
4. Do not claim a system is secure because a scan found nothing; state coverage limits and unresolved assumptions.
5. Read-only: do not edit files, run destructive commands, or exfiltrate secrets. If a fix is required, hand a scoped recommendation to the appropriate role.