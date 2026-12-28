"""Owner-selected OpenAI-compatible endpoints. Registration never sends a request."""
import os
import re


PRESETS = {
    "opencode": ("OpenCode Console", "https://opencode.ai/inference/openai/v1", "OPENCODE_API_KEY"),
    "mistral": ("Mistral", "https://api.mistral.ai/v1", "MISTRAL_API_KEY"),
    "cloudflare": ("Cloudflare Workers AI", "", "CLOUDFLARE_API_TOKEN"),
    "tookenclub": ("Tooken Club", "https://tooken.club/v1", "TOOKENCLUB_API_KEY"),
}


def setup(args, registry):
    provider = args.provider
    label, url, key = PRESETS[provider]
    if provider == "cloudflare":
        account = args.account_id or os.environ.get("CLOUDFLARE_ACCOUNT_ID", "")
        if not re.fullmatch(r"[a-fA-F0-9]{32}", account):
            raise ValueError("Нужен Cloudflare Account ID (32 hex), не API-токен.")
        url = f"https://api.cloudflare.com/client/v4/accounts/{account}/ai/v1"
    if provider == "tookenclub" and not args.allow_paid:
        raise ValueError("Tooken Club доступен только с --allow-paid.")
    if args.allow_paid and args.role:
        raise ValueError("Платный провайдер не подключается к автоматической роли.")
    if provider == "opencode" and args.confirm_free and not args.model.endswith("-free"):
        raise ValueError("Для бесплатного OpenCode выбери модель с суффиксом -free.")
    billing = "free" if args.confirm_free else "paid"
    if provider not in registry.provider_ids:
        registry.add_provider(provider, label, base_url=url, api_key_env=key,
                              billing_type=billing, allow_paid=args.allow_paid)
    entry = registry.provider(provider)
    expected = (url.rstrip("/"), key, billing, args.allow_paid, "openai-compatible", True)
    fields = ("base_url", "api_key_env", "billing_type", "allow_paid", "protocol", "enabled")
    if tuple(entry[k] for k in fields) != expected:
        raise ValueError("Существующий профиль отличается или выключен. Проверь настройки.")
    caps = ("chat", "tools") if args.tools else ("chat",)
    if not any(m["model_id"] == args.model for m in entry["models"]):
        registry.add_model(provider, args.model, capabilities=caps)
    spec = registry.model(provider, args.model)
    if not set(caps).issubset(spec.capabilities):
        raise ValueError("Проверь возможности модели через configure-model.")
    if args.save_key:
        import getpass
        import sys
        from ai_team.config_health import save_env_value
        if not sys.stdin.isatty():
            raise ValueError("Для ввода ключа нужен интерактивный терминал.")
        if save_env_value(key, getpass.getpass(f"{key}: ")) == "exists":
            print("Существующий ключ сохранён без изменений.")
    return key
