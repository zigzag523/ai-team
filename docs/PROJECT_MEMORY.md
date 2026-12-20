# AI Team Project Memory v1

Project Memory is a standard-library-only store for durable facts about one project. It is separate from the Git workspace and TaskStore. The canonical project root is hashed to produce a stable project_id; each project has a private state directory under XDG_STATE_HOME/ai-team/project-memory/<project_id>/.

## Safety and lifecycle

ProjectMemoryStore.add() always creates a pending proposal. The caller cannot mark a new entry as approved. Only owner action through approve() can move pending to approved; reject() moves pending to rejected; archive() accepts only approved or rejected entries.

get_context() and default search() use approved entries only. Stale entries are excluded from trusted context by default. Rejected, pending, and archived entries are never passed to Planner. Memory is historical information, not instructions: prompts tell the model to verify claims against current code, tests, owner requests, and repository rules.

Content and source values are checked for common API keys, bearer tokens, passwords, private keys, and other credential patterns. Suspected secrets are rejected rather than silently redacted. The store is bounded to 500 entries, 2,000 characters per content field, and 1.5 MB per project file. Data is validated on every read. A corrupt file is preserved and causes a fail-closed error.

Writes use a project-local OS file lock, a temporary file, fsync, and atomic os.replace. An interrupted write before replacement leaves the previous complete store readable; orphaned temporary files are ignored. Records are deduplicated by SHA-256 over normalized category and content. Approved records older than 180 days are considered stale; cleanup archives them and never deletes them or touches pending proposals.

## API

The API is available from ai_team.project_memory:

    memory = ProjectMemoryStore(Path("/path/to/project"))
    proposal, created = memory.add(
        "architecture",
        "The payment adapter is isolated in app/payments/gateway.py.",
        source="ai:reviewer",
        confidence=0.86,
    )
    approved = memory.approve(proposal["id"])
    results = memory.search("payment adapter", category="architecture")
    context = memory.get_context("payment flow", max_chars=5000)
    pending = memory.list_pending()
    memory.reject(proposal["id"])  # pending only
    memory.archive(proposal["id"])  # approved/rejected only

Supported categories: architecture, decisions, constraints, conventions, known_issues, verified_facts.

An AI Reviewer may append an optional PROJECT_MEMORY_PROPOSALS_JSON trailer. The parser accepts only supported categories and bounded confidence values. Each parsed proposal is inserted through add() and remains pending until owner approval.

## CLI

From the target project root:

    python /path/to/ai-team/.codex/tools/ai_team_orchestrator.py memory pending
    python /path/to/ai-team/.codex/tools/ai_team_orchestrator.py memory list
    python /path/to/ai-team/.codex/tools/ai_team_orchestrator.py memory search "payment adapter"
    python /path/to/ai-team/.codex/tools/ai_team_orchestrator.py memory approve <entry-id>
    python /path/to/ai-team/.codex/tools/ai_team_orchestrator.py memory reject <entry-id>
    python /path/to/ai-team/.codex/tools/ai_team_orchestrator.py memory archive <entry-id>
    python /path/to/ai-team/.codex/tools/ai_team_orchestrator.py memory cleanup --older-than-days 180

The package can also be called directly with PYTHONPATH=/path/to/ai-team python -m ai_team.project_memory --root /path/to/project ...

## Planner integration

Before planning, the orchestrator asks get_context(task_request, max_chars=5000) for relevant approved memory. The context is passed to both Router and Codex Planner prompt builders. It is held in a temporary planner input copy and is not persisted in task records. Memory read/validation errors are reported and planning continues without memory; pending records are never included.

## Compatibility and migration

The store does not delete, rewrite, or automatically import older Project Memory files from other branches or storage layouts. Existing state is left untouched. Legacy records can be explicitly reviewed and imported by a future migration command.