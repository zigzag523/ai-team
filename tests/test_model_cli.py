from __future__ import annotations

import json
from pathlib import Path

from ai_team.model_catalog import ModelCatalog
from ai_team.model_cli import main


class Source:
    def discover_models(self, provider_id: str, timeout: int = 15) -> list[str]:
        return ["m1", "m2"]


def test_cli_exports_json_and_summary(tmp_path: Path, capsys) -> None:
    state = tmp_path / "state"
    catalog = ModelCatalog(state_home=state, source=Source())
    catalog.upsert_provider(
        "p", billing_type="free", api_key_env="K",
        protocol="openai-compatible", base_url="https://p.invalid/v1",
        enabled=True,
        quotas=[{"period": "day", "unit": "token", "limit": 1000,
                 "remaining": 1000, "source": "test"}],
    )
    catalog.discover_provider("p")
    catalog.close()

    export = tmp_path / "catalog.json"
    code = main(["--state-home", str(state), "--json", str(export)])
    assert code == 0
    out = capsys.readouterr().out
    assert "Модели: 2" in out
    assert export.exists()
    data = json.loads(export.read_text(encoding="utf-8"))
    assert data["summary"]["models_discovered"] == 2


def test_cli_diagnostics(tmp_path: Path, capsys) -> None:
    state = tmp_path / "state"
    catalog = ModelCatalog(state_home=state, source=Source())
    catalog.upsert_provider(
        "p", billing_type="free", api_key_env="K",
        protocol="openai-compatible", base_url="https://p.invalid/v1",
        enabled=True,
    )
    catalog.discover_provider("p")
    catalog.close()
    code = main(["--state-home", str(state), "--diagnostics"])
    assert code == 0
    out = capsys.readouterr().out
    assert "Providers: 1" in out
    assert "m1" in out and "m2" in out


def test_cli_reports_corrupt_state_without_traceback(tmp_path: Path, capsys) -> None:
    state = tmp_path / "state"
    db_dir = state / "ai-team" / "model-catalog"
    db_dir.mkdir(parents=True, exist_ok=True)
    (db_dir / "catalog.sqlite3").write_bytes(b"corrupt sqlite bytes")
    code = main(["--state-home", str(state)])
    assert code == 2
    err = capsys.readouterr().err
    assert "CatalogError" in err
    assert "Traceback" not in err
