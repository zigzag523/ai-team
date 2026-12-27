"""Regression: `check-provider` must return 1 (not 0) when the probe fails.

The subcommand previously discarded the bool from ``health_check`` and always
printed success with exit 0. A provider/adapter whose probe returns ``False``
must surface as a non-zero exit and an explicit "недоступно" message.
"""
from __future__ import annotations

import importlib.util
import io
import sys
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("llm_router_check_provider_ut", ROOT / "llm_router.py")
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)


class _FakeRegistry:
    def __init__(self, keys):
        self.probe_result = None

    def health_check(self, provider_id):
        return self.probe_result


def _run_check_provider(probe_result):
    registry = _FakeRegistry(keys={})
    registry.probe_result = probe_result
    buffer = io.StringIO()
    with patch.object(MODULE, "ProviderRegistry", return_value=registry), \
            patch.object(MODULE, "available_keys", return_value={}), \
            patch.object(sys, "argv", ["llm_router.py", "check-provider",
                                       "--provider", "health-provider"]), \
            redirect_stdout(buffer):
        code = MODULE.main()
    return code, buffer.getvalue()


def test_check_provider_failure_is_non_zero_exit():
    code, output = _run_check_provider(False)
    assert code == 1, f"expected exit 1, got {code}"
    assert "недоступно" in output
    assert "успешно" not in output


def test_check_provider_success_is_zero_exit():
    code, output = _run_check_provider(True)
    assert code == 0, f"expected exit 0, got {code}"
    assert "успешно" in output


if __name__ == "__main__":
    import unittest
    unittest.main()
