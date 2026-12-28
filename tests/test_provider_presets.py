import importlib.util
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
import llm_router as router
from ai_team.provider_platform import ProviderRegistry
from ai_team.router_policy import load_policy
from ai_team.router_cooldowns import route_retry_at

spec = importlib.util.spec_from_file_location("preset_orch", Path(__file__).parents[1] / ".codex/tools/ai_team_orchestrator.py")
team = importlib.util.module_from_spec(spec)
spec.loader.exec_module(team)


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    monkeypatch.setenv("OPENCODE_API_KEY", "test-key")
    monkeypatch.delenv("AI_TEAM_ANALYSIS_GATEWAY_FALLBACK", raising=False)


def setup(provider, model, *args):
    with patch.object(sys, "argv", ["router", "setup-provider", provider, "--model", model, *args]):
        assert router.main() == 0


def test_profiles_and_policy():
    account = "a" * 32
    for _ in range(2):
        setup("cloudflare", "@cf/meta/llama-3.1-8b-instruct", "--account-id", account,
              "--confirm-free", "--role", "planner")
    assert len(load_policy()["router_free_routes"]["planner"]) == 1
    assert ProviderRegistry().provider("cloudflare")["base_url"].endswith(account+"/ai/v1")
    with pytest.raises(ValueError):
        setup("cloudflare", "model", "--account-id", "../", "--confirm-free")
    with pytest.raises(ValueError):
        setup("opencode", "paid", "--confirm-free")
    with pytest.raises(ValueError):
        setup("tookenclub", "paid", "--confirm-free")
    setup("tookenclub", "paid", "--allow-paid")
    assert ProviderRegistry().provider("tookenclub")["billing_type"] == "paid"
    assert not router.confirmed_free_route("tookenclub", "paid")


def configure():
    setup("opencode", "flint-v1.1-free", "--confirm-free", "--role", "planner")
    setup("mistral", "small", "--confirm-free", "--role", "planner", "--tools")


@pytest.mark.parametrize("status", [401, 402, 403, 429])
def test_denied_to_text(tmp_path, status):
    configure()
    error = router.ProviderError("mistral", "private", status=status, transient=status == 429)
    with patch.object(router.ModelRouter, "_call", side_effect=[error, ("ok", 1, 1, 2, ())]) as call:
        _, meta = team.router_plan(tmp_path, {"request": "test"})
    assert meta["status"] == "text_fallback"
    assert [c.args[0] for c in call.call_args_list] == ["mistral", "opencode"]
    assert call.call_args.kwargs["tools"] is None
    assert route_retry_at("mistral", "small")
    with pytest.raises(team.ToolsDenied):
        team.router_plan(tmp_path, {"request": "test"}, research="tools")


@pytest.mark.parametrize("opt,analysis,success", [(False,True,False),(True,False,False),(True,True,True)])
def test_gateway_opt_in(tmp_path, monkeypatch, opt, analysis, success):
    configure()
    if opt:
        monkeypatch.setenv("AI_TEAM_ANALYSIS_GATEWAY_FALLBACK", "1")
    error = router.ProviderError("mistral", "private", status=502, uncertain_result=True)
    item = {"request":"test", "analysis_only":analysis}
    with patch.object(router.ModelRouter, "_call", side_effect=[error, ("ok", 1, 1, 2, ())]) as call:
        if success:
            team.router_plan(tmp_path, item, research="off")
        else:
            with pytest.raises(team.RouterPausedError, match="uncertain_result"):
                team.router_plan(tmp_path, item, research="off")
        assert call.call_count == (2 if success else 1)


def test_telegram_mode_for_one_message(tmp_path):
    from ai_team.telegram_controller import Controller
    from unittest.mock import Mock
    bot = Controller(tmp_path, Mock(), owner_id=12345)
    with patch.object(bot, "_enqueue_job") as enqueue:
        for mode in ("text", "tools", "analysis", "auto"):
            bot.handle_message({"text": "/new " + mode}, 12345)
            bot.handle_message({"text": "Check"}, 12345)
            assert enqueue.call_args.args[-1].get("mode", "auto") == mode
        bot.handle_message({"text": "/new"}, 12345)
        bot.handle_message({"text": "Check"}, 12345)
        assert enqueue.call_args.args[-1] == {"request": "Check"}

@pytest.mark.parametrize("status", [401, 402, 403, 429])
def test_free_http_chain(status, monkeypatch):
    configure()
    setup("tookenclub", "paid", "--allow-paid")
    monkeypatch.setenv("TOOKENCLUB_API_KEY", "test-key")
    config = router.load_config()
    config["roles"]["planner"].insert(1, {"provider": "tookenclub", "model": "paid"})
    error = router.ProviderError("mistral", "private", status=status, transient=status == 429)
    with patch.object(router.ModelRouter, "_call", side_effect=[error, ("ok", 1, 1, 2, ())]) as call:
        router.ModelRouter(config=config).generate("planner", "test")
    assert [c.args[0] for c in call.call_args_list] == ["mistral", "opencode"]


def test_free_probe_excludes_bad_and_paid(monkeypatch):
    configure()
    setup("tookenclub", "paid", "--allow-paid")
    monkeypatch.setenv("TOOKENCLUB_API_KEY", "test-key")
    cfg = router.load_config()
    cfg["roles"]["planner"].insert(0, {"provider": "tookenclub", "model": "paid"})
    failure = router.ProviderError("mistral", "private", status=402)
    with patch.object(router, "load_config", return_value=cfg), patch.object(
            router.ModelRouter, "_call", side_effect=[failure, ("OK", 1, 1, 2, ()), ("OK", 1, 1, 2, ())]) as call:
        assert router.probe_free("planner") == 1
        assert route_retry_at("mistral", "small")
        assert router.probe_free("planner") == 1
    assert [c.args[0] for c in call.call_args_list] == ["mistral", "opencode", "opencode"]
