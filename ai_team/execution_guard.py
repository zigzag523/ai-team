"""Stage snapshots, stale-change detection and strictly bound review verdicts.

Public contract (S1 of #125 / PR #102):
    parse_bound_verdict(report, *, task_id, snapshot_digest) -> str | None

A report is accepted only if it contains exactly one ``VERDICT:`` binding line
for the given task_id and snapshot_digest, and the bound digest matches in full
(64 hex characters, case-insensitive). Zero, multiple/contradictory, duplicate,
wrong-task, wrong-snapshot, prefix-bound or prose-only inputs return ``None``
(fail closed). The public signature and the ``verdict_binding_line`` format are
unchanged; only the acceptance rule is tightened.

Intentionally unwired on main: this module has no importer here and S1 adds
none (the live orchestrator uses its own strict ``parse_review_verdict``).
Wiring and the S3 disposition belong to Quality Gate (#115) and later slices;
the module stays a public, independently testable contract so its behavior can
be characterized before any caller is introduced.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any

VERDICT_PATTERN = re.compile(
    r"^\s*VERDICT:\s*(APPROVE|CHANGES_REQUIRED|INCOMPLETE)\s+"
    r"task=([a-f0-9]{10})\s+snapshot=([a-f0-9]{8,64})\s*$",
    flags=re.IGNORECASE | re.MULTILINE,
)

_FULL_SNAPSHOT_RE = re.compile(r"^[0-9a-f]{64}$", re.IGNORECASE)


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def make_snapshot(paths: list[str], hashes: dict[str, str], *, extra: Any = None) -> dict[str, Any]:
    """Build an immutable-by-convention snapshot of the local task state."""
    clean_paths = sorted(set(paths))
    clean_hashes = {key: hashes.get(key, "missing") for key in clean_paths}
    payload = {"paths": clean_paths, "hashes": clean_hashes, "extra": extra or {}}
    digest = hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()
    return {
        "paths": clean_paths,
        "hashes": clean_hashes,
        "digest": digest,
        "id": digest[:16],
    }


def verify_snapshot(
    snapshot: dict[str, Any] | None,
    current_paths: list[str],
    current_hashes: dict[str, str],
    *,
    label: str,
) -> None:
    """Fail if the current Git-visible state differs from the saved snapshot."""
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("digest"), str):
        raise RuntimeError(f"Нет сохранённого snapshot для {label}; автоматическое продолжение запрещено.")
    expected_paths = snapshot.get("paths")
    expected_hashes = snapshot.get("hashes")
    if not isinstance(expected_paths, list) or not isinstance(expected_hashes, dict):
        raise RuntimeError(f"Snapshot для {label} повреждён; продолжение запрещено.")
    if sorted(current_paths) != sorted(expected_paths):
        raise RuntimeError(f"Git status изменился после {label}; автоматическое продолжение остановлено.")
    for path, digest in expected_hashes.items():
        if current_hashes.get(path) != digest:
            raise RuntimeError(f"Файл {path} изменился после {label}; автоматическое продолжение остановлено.")


def plan_fingerprint(plan: str) -> str:
    return hashlib.sha256(str(plan or "").encode("utf-8")).hexdigest()


def verdict_binding_line(task_id: str, snapshot_digest: str) -> str:
    return f"VERDICT: <APPROVE|CHANGES_REQUIRED|INCOMPLETE> task={task_id} snapshot={snapshot_digest}"


def parse_bound_verdict(
    report: str,
    *,
    task_id: str,
    snapshot_digest: str,
) -> str | None:
    """Accept only a final verdict explicitly bound to this task and snapshot."""
    if not isinstance(report, str) or not isinstance(snapshot_digest, str):
        return None
    if _FULL_SNAPSHOT_RE.fullmatch(snapshot_digest) is None:
        # The contract binds a full 64-hex snapshot; short ids are not full
        # digests, so they must fail closed too.
        return None
    matches = list(VERDICT_PATTERN.finditer(report))
    if len(matches) != 1:
        # Ambiguous or contradictory reports are not reviews; fail closed.
        # The old "last match wins" logic accepted an APPROVE that followed a
        # CHANGES_REQUIRED line, and any short snapshot prefix was treated as
        # the full digest.
        return None
    match = matches[0]
    if match.group(2) != task_id:
        return None
    bound = match.group(3).lower()
    expected = snapshot_digest.lower()
    if bound != expected:
        return None
    return match.group(1).upper()
