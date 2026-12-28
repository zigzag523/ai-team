"""Bounded read-only evidence for Planner, including chat-only routes."""
import ast
from pathlib import Path
import re
import subprocess

from ai_team.secret_scan import contains_secret_like_text


def analysis_request(text: str) -> bool:
    text = " ".join(text.casefold().split())
    if re.search(r"не (?:изменяй|меняй|трогай) файлы|файлы не (?:изменяй|меняй|трогай)|без (?:изменений|изменения файлов|правок)|read.only|do not (?:edit|modify|change)", text):
        return True
    if re.search(r"\b(?:исправ|добав|реализ|измени|созда|удал|внедр|обнов|напиши|перепиш|замени|сделай|настрой|внеси|fix|add|implement|change|update|create|remove|write|edit)", text):
        return False
    return bool(re.match(r"(?:пожалуйста[, ]+)?(?:исследуй|изучи|проанализируй|объясни|опиши|составь (?:краткий )?отч[её]т|analyze|explain|describe)\b", text))


def source_evidence(root: Path, query: str, protected) -> str:
    """Extract static call sites, never literals, comments or file bodies."""
    root = root.resolve()
    try:
        paths = subprocess.check_output(
            ["git", "ls-files", "-z", "--", "*.py"], cwd=root,
            stderr=subprocess.DEVNULL, timeout=5).decode("utf8").split("\0")
    except (OSError, UnicodeError, subprocess.SubprocessError):
        return ""
    def priority(path):
        return (Path(path).name not in query,
                Path(path).stem not in {"main", "app", "ai_team_orchestrator", "telegram_controller", "dispatcher"},
                path.startswith("tests/"), path)

    results = []
    for path in sorted(filter(None, paths), key=priority)[:24]:
        file = root / path
        if protected(path) or not re.fullmatch(r"[\w./-]+", path):
            continue
        try:
            if file.resolve() != file or not file.is_file() or file.stat().st_size > 512000:
                continue
            tree = ast.parse(file.read_text(encoding="utf8"))
        except (OSError, SyntaxError, UnicodeError, ValueError, RuntimeError):
            continue
        calls = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, (ast.Name, ast.Attribute)):
                name = node.func.id if isinstance(node.func, ast.Name) else node.func.attr
                if name not in {"str", "len", "int", "get", "print", "isinstance", "append"}:
                    calls.append(f"{node.lineno} {name}()")
        if calls:
            line = path + ": " + ", ".join(calls[:8])
            if len(line) <= 350 and not contains_secret_like_text(line):
                results.append(line)
        if len(results) == 6:
            break
    return "\n".join(results)
