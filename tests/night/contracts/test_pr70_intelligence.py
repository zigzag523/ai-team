"""Contract and gap tests for PR #70 (14f8391a47).

Focus: Project Intelligence v2 deterministic ranking, the critical warning
budget, stale/invalid warnings, path safety in extra_paths, and the analyzer's
truncation/symlink/oversize behaviour.
"""

from __future__ import annotations

import math
import os
from pathlib import Path

import pytest

from ai_team.project_intelligence import (
    analyze_project,
    build_project_context,
    format_profile_v2,
    rank_critical_warnings,
    rank_project_files,
    rank_warnings,
    relevant_python_symbols,
)


def symbols(*names: str) -> tuple[str, ...]:
    return tuple(names)


def _file(path: str, symbols: tuple[str, ...] = (), *, test: bool = False,
          entrypoint: bool = False, large: bool = False, mtime: int = 0) -> dict:
    return {
        "path": path,
        "size": 128,
        "suffix": Path(path).suffix,
        "language": "Python" if path.endswith(".py") else "",
        "is_test": test,
        "is_entrypoint": entrypoint,
        "is_manifest": False,
        "is_large": large,
        "package": path.split("/", 1)[0] if "/" in path else "",
        "mtime": mtime,
        "symbols": list(symbols),
    }


def _warning(
    title: str,
    *,
    critical: bool = True,
    priority: float = 0,
    stale: bool = False,
    updated_at: str = "2026-06-01T00:00:00+00:00",
    kind: str = "security_constraint",
    path: str | None = "app/service.py",
) -> dict:
    return {
        "id": "w_" + title.lower()[:24],
        "kind": kind,
        "severity": "critical" if critical else "info",
        "priority": priority,
        "critical": critical,
        "title": title,
        "detail": f"detail for {title}",
        "path": path,
        "paths": [path] if path else [],
        "line": 1,
        "source": "test",
        "status": "approved",
        "confidence": 0.95,
        "updated_at": updated_at,
        "reliability": "high",
        "reasons": ["test"],
        "stale": stale,
    }


def _profile(files: list[dict], warnings: list[dict] | None = None, *, root: str = "/tmp/project-v2") -> dict:
    return {
        "schema_version": 1,
        "context_version": 2,
        "generated_at": "2026-06-01T00:00:00+00:00",
        "root": root,
        "inventory": {"files": len(files), "directories": 1, "total_bytes": 0, "truncated": False},
        "files": files,
        "python": {
            "edges": [],
            "symbols": {item["path"]: item["symbols"] for item in files if item["symbols"]},
        },
        "warnings": list(warnings or []),
        "recommendations": [],
    }


# ---------------------------------------------------------------------------
# Ranking determinism and hostile values
# ---------------------------------------------------------------------------


def test_ranking_is_deterministic_with_ties():
    files = [_file(f"pkg/module_{i:02d}.py", symbols=(f"handler_{i}",)) for i in range(30)]
    warnings = [
        _warning(f"Same priority warning {i:02d}", priority=5, path=f"pkg/module_{i:02d}.py")
        for i in range(20)
    ]
    profile = _profile(files, warnings)
    first = rank_warnings(profile, "handler", limit=50)
    second = rank_warnings(_profile(files, warnings), "handler", limit=50)
    assert [w["id"] for w in first] == [w["id"] for w in second]
    # Ties must not produce a random or memory-address-dependent order.
    assert len({w["id"] for w in first}) == len(first)


def test_nan_priority_crashes_ranking_repro_qa70_01():
    """REPRO: a NaN priority crashes ranking with ValueError instead of ranking last.

    See docs/NIGHT_QA_MATRIX.md (defect QA-70-01) and the handoff to the PR #70
    owner.  Kept failing on purpose: the harness must surface it, not hide it.
    """
    files = [_file("app/service.py", symbols ("handler",)), _file("app/other.py", symbols ("handler",))]
    warnings = [
        _warning("finite", priority=3),
        _warning("nan priority", priority=float("nan")),
        _warning("inf priority", priority=float("inf")),
        _warning("minus inf priority", priority=float("-inf")),
        _warning("none priority", priority=None),  # type: ignore[arg-type]
    ]
    profile = _profile(files, warnings)
    try:
        ranked = rank_critical_warnings(profile, "handler", limit=10)
    except Exception as exc:  # noqa: BLE001
        pytest.fail(f"rank_critical_warnings crashed on non-finite priorities: {exc!r}")
    titles = [w["title"] for w in ranked]
    assert "finite" in titles
    # Non-finite values must not sort above the finite value.
    if "nan priority" in titles and "finite" in titles:
        assert titles.index("finite") < titles.index("nan priority")


def test_zero_and_negative_limits_return_empty():
    profile = _profile([_file("app/service.py", symbols ("handler",))],
                      [_warning("critical one")])
    assert rank_critical_warnings(profile, "handler", limit=0) == []
    assert rank_critical_warnings(profile, "handler", limit=-3) == []


def test_critical_budget_never_exceeds_limit_and_keeps_critical_rows():
    warnings = [_warning(f"critical {i:03d}", priority=i) for i in range(80)]
    warnings += [_warning(f"info {i:03d}", critical=False, priority=1000 + i) for i in range(40)]
    profile = _profile([_file("app/service.py", symbols ("handler",))], warnings)
    ranked = rank_critical_warnings(profile, "handler", limit=10)
    assert len(ranked) == 10
    assert all(w["critical"] for w in ranked)


def test_stale_warning_is_flagged():
    profile = _profile(
        [_file("app/service.py", symbols ("handler",))],
        [_warning("fresh critical"), _warning("stale critical", stale=True,
                                                     updated_at="2020-01-01T00:00:00+00:00")],
    )
    ranked = rank_critical_warnings(profile, "handler", limit=10)
    by_title = {w["title"]: w for w in ranked}
    assert by_title["stale critical"]["stale"] is True
    assert by_title["fresh critical"]["stale"] is False


# ---------------------------------------------------------------------------
# File ranking and path safety
# ---------------------------------------------------------------------------


def test_extra_paths_outside_root_are_not_returned():
    profile = _profile(
        [_file("app/service.py", symbols ("handler",)), _file("other/other.py", symbols ("handler",))],
        [],
    )
    ranked = rank_project_files(
        profile, "handler", limit=10,
        extra_paths={"../escape.py", "app/service.py", "/absolute/escape.py"},
    )
    paths = [row.get("path") for row in ranked]
    assert all(not str(p).startswith("../") and not str(p).startswith("/") for p in paths)
    assert "app/service.py" in paths


def test_query_matching_is_case_insensitive():
    profile = _profile([_file("app/RouterService.py", symbols ("RouteHandler",))], [])
    assert "app/RouterService.py" in [r["path"] for r in rank_project_files(profile, "router", limit=10)]


def test_relevant_python_symbols_handles_regex_metacharacters():
    profile = _profile([_file("app/service.py", symbols=("foo_bar", "baz.qux"))], [])
    rows = relevant_python_symbols(profile, "foo_bar", limit=10)
    assert [row["path"] for row in rows] == ["app/service.py"]
    # Invalid regex input must be treated literally, not raise.
    assert relevant_python_symbols(profile, "(", limit=10) == []
    assert relevant_python_symbols(profile, "\\", limit=10) == []


# ---------------------------------------------------------------------------
# Analyzer: determinism, truncation, symlinks, protected/oversized files
# ---------------------------------------------------------------------------


def _tree(root: Path) -> None:
    (root / "app").mkdir(parents=True)
    (root / "app" / "service.py").write_text("def handler():\n    return 1\n", encoding="utf-8")
    (root / "app" / "uv.lock").write_text("lock", encoding="utf-8")
    (root / "big.bin").write_bytes(b"x" * (2 * 1024 * 1024))
    (root / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (root / "link.py").symlink_to(root / "app" / "service.py")


def test_analyze_project_is_deterministic_and_skips_symlinks_protected_and_oversize(tmp_path):
    root = tmp_path / "project"
    _tree(root)
    first = analyze_project(root, include_memory=False)
    second = analyze_project(root, include_memory=False)
    # Timing/cache counters are explicitly not part of the stable profile.
    stable = lambda doc: {  # noqa: E731
        key: value for key, value in doc.items()
        if key not in {"analysis_timing_ms", "analysis_cache"}
    }
    assert stable(first) == stable(second)
    paths = [f["path"] for f in first["files"]]
    assert "app/service.py" in paths
    assert "link.py" not in paths, "symlinked files must not be followed"
    assert ".env" not in paths, "protected files must be skipped"
    assert "big.bin" not in paths, "oversized files must be skipped"
    assert first["inventory"]["truncated"] is False


def test_analyze_project_truncates_at_max_files(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    for index in range(30):
        (root / f"f{index:02d}.py").write_text(f"value = {index}\n", encoding="utf-8")
    profile = analyze_project(root, max_files=5, include_memory=False)
    assert len(profile["files"]) == 5
    assert profile["inventory"]["truncated"] is True


def test_build_project_context_keeps_critical_under_tiny_budget(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    (root / "app.py").write_text("def handler():\n    return 1\n", encoding="utf-8")
    profile = analyze_project(root, include_memory=False)
    profile["warnings"] = [
        _warning("PROTECTED CRITICAL CONSTRAINT", critical=True, priority=100),
        _warning("ordinary info", critical=False, priority=1),
    ]
    text = build_project_context(profile, "handler", max_chars=400)
    assert "PROTECTED CRITICAL CONSTRAINT" in text
    assert len(text) <= 400


def test_format_profile_v2_tiny_budget_is_safe_and_critical_only():
    profile = _profile(
        [_file("app/service.py", symbols ("handler",))],
        [_warning("KEEP ME CRITICAL", priority=100), _warning("drop me", critical=False, priority=0)],
    )
    text = format_profile_v2(profile, max_chars=300, query="handler")
    assert isinstance(text, str)
    assert "KEEP ME CRITICAL" in text
    assert "\ufffd" not in text  # no replacement characters from broken truncation