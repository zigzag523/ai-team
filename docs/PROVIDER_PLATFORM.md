# Universal Provider Platform

This document describes the provider SDK and the existing \`llm_router.py\` CLI. The feature is additive: Gemini and OpenRouter continue to use their legacy Router adapters, while additional providers are registered in a separate catalogue and invoked through the same \`ModelRouter\` interface.

## Design

- \`ProviderAdapter\` is the protocol boundary. Planner, Reviewer, Tester, Coder and the orchestrator do not contain provider-specific HTTP logic.
- \`ProviderRegistry\` stores provider/model metadata and resolves a registered adapter by protocol.
- \`OpenAICompatibleAdapter\` implements the common \`/models\` and \`/chat/completions\` protocol.
- Additional protocols are loaded from the \`ai_team.providers\` Python entry-point group or registered directly by an embedding application.
- API keys are never saved in \`providers.json\`. The catalogue contains only the name of the environment variable or SecretStore reference.
- The existing \`ModelRouter\` remains the only routing engine. It retains Gemini/OpenRouter compatibility and adds capability, billing and provider-catalogue checks for extension providers.

Provider configuration is kept under:

    $XDG_CONFIG_HOME/ai-team/providers.json

On systems without \`XDG_CONFIG_HOME\`, the default is \`~/.config/ai-team/providers.json\`. The file is created with mode \`0600\` inside a \`0700\` directory and updated using an OS lock and atomic replacement. Corrupt or unsupported catalogues fail closed; they are not silently rewritten.

## Built-in setup: OpenAI-compatible endpoint

Set the secret in the process environment first. Do not put its value in a CLI argument or provider JSON.
The sanctioned interactive store is the local `.env` loader: `configure-provider --provider <id> --api-key-env NAME --set-api-key`
prompts with hidden input (`getpass`), writes `${XDG_CONFIG_HOME:-~/.config}/ai-team/.env` atomically with mode `0600`,
never prints the value, and never overwrites an existing entry. All components (CLI, Supervisor, Dispatcher, Telegram)
pick the key up through `ai_team.config_health.load_local_env()`.

    export ACME_API_KEY='...'

Register the endpoint:

    python llm_router.py add-provider \
      --id acme --label "Acme AI" \
      --protocol openai-compatible \
      --base-url https://api.acme.example/v1 \
      --api-key-env ACME_API_KEY \
      --billing-type free

Add only characteristics that have been checked in provider documentation or an owner-maintained source:

    python llm_router.py add-model \
      --provider acme --model acme-chat-latest \
      --name "Acme Chat" \
      --capabilities chat,reasoning,structured_output \
      --context-window 32000 --max-output-tokens 4096 \
      --requests-per-minute 60 --tokens-per-minute 100000

If the provider exposes a model catalogue, discover IDs without automatically inventing model characteristics:

    python llm_router.py discover-provider --provider acme

Discovery returns IDs only. It does not assign context windows, capabilities or prices.

Check the actual API connection:

    python llm_router.py check-provider --provider acme

Assign routes to roles. The first route is primary; later routes are fallbacks:

    python llm_router.py set-route --role planner --provider acme --model acme-chat-latest
    python llm_router.py set-route --role reviewer --provider acme --model acme-chat-latest
    python llm_router.py show-routes
    python llm_router.py diagnose

The same \`set-route\`, \`set-primary\`, \`move-route\` and \`remove-route\` commands continue to work for the legacy Gemini/OpenRouter routes.

## Paid APIs and spending controls

Billing classes are \`free\`, \`paid\` and \`unknown\`. Unknown billing is never eligible for automatic routing.

For a paid provider, two separate owner choices are required:

1. Provider-level approval:

       python llm_router.py add-provider \
         --id paid-acme --label "Paid Acme" \
         --protocol openai-compatible \
         --base-url https://api.acme.example/v1 \
         --api-key-env PAID_ACME_API_KEY \
         --billing-type paid --allow-paid

2. Role-level approval, only for the roles that may spend:

       python llm_router.py set-route --role reviewer --provider paid-acme --model acme-review
       python llm_router.py set-paid-role --role reviewer --allow

Revoke role-level approval with \`set-paid-role --role reviewer --revoke\`. A one-off CLI request can instead use \`ask --allow-paid\`, but the provider must still have provider-level paid approval.

A positive daily budget requires verified input and output rates for a paid model. Prices are supplied in USD per million tokens and must include a non-secret \`--pricing-source\` reference:

    python llm_router.py add-model \
      --provider paid-acme --model acme-review \
      --capabilities chat,reasoning \
      --input-price-per-million 0.80 \
      --output-price-per-million 3.20 \
      --pricing-source https://api.acme.example/pricing

    python llm_router.py set-budget --usd 2.50

No price is inferred from a model name or fetched from an unverified source. When token usage is not returned, the Router does not claim an actual cost. A reservation may remain held if the remote outcome or usage is unknown; this is intentionally fail-closed.

Per-model RPM/TPM values are optional. When present, the shared usage ledger enforces them across Router instances and skips a rate-limited route in favour of another eligible fallback.

Dispatch-time enforcement: \`ProviderRegistry.complete(provider_id, request, *, allow_paid=False, authorize_paid=None)\` re-reads the provider after secret resolution (an approval revoked mid-flight fails closed), requires a live \`authorize_paid\` callback for every paid dispatch, and hands paid-capable adapters a \`dispatch_guard\` that must be re-run immediately before the connection is opened. Paid requests are attempted exactly once: an uncertain timeout or 5xx outcome stops retries and fallback instead of risking a second charge.

## Provider and model management

Useful commands:

    python llm_router.py providers
    python llm_router.py models
    python llm_router.py models --provider acme
    python llm_router.py configure-provider --provider acme --base-url https://api.acme.example/v1
    python llm_router.py configure-model --provider acme --model acme-chat-latest --max-output-tokens 4096
    python llm_router.py enable-provider --provider acme
    python llm_router.py disable-provider --provider acme
    python llm_router.py enable-model --provider acme --model acme-chat-latest
    python llm_router.py disable-model --provider acme --model acme-chat-latest
    python llm_router.py usage
    python llm_router.py errors

The catalogue stores display name, protocol, capabilities, context window, maximum output, RPM/TPM, availability and optional verified prices. Missing characteristics remain unknown; no synthetic values are generated.

## Adding a provider with a new protocol

Create a small Python package that implements \`ProviderAdapter\`:

    from ai_team.provider_platform import (
        AdapterError, ProviderAdapter, ProviderRequest, ProviderResponse,
    )

    class AcmeNativeAdapter(ProviderAdapter):
        protocol = "acme-native"
        supported_request_capabilities = frozenset({"chat", "reasoning"})

        def list_models(self, provider, api_key, opener, timeout):
            # Call the provider's native model-list endpoint.
            # Do not log the api_key or response headers.
            ...

        def complete(self, provider, api_key, request, opener, model, *, dispatch_guard=None):
            # Translate ProviderRequest to the native request protocol.
            # Normalize status/timeout errors as AdapterError.
            # For paid dispatches the registry passes dispatch_guard: call it
            # right before opening the connection and refuse the request if it
            # returns False or raises (approval may have been revoked).
            ...
            return ProviderResponse(
                text=response_text,
                input_tokens=input_count,
                output_tokens=output_count,
                total_tokens=total_count,
                request_id=remote_request_id,
            )

        def health_check(self, provider, api_key, opener, timeout):
            self.list_models(provider, api_key, opener, timeout)
            return True

        def cancel(self, provider, request_id):
            # Return True only if the provider confirmed cancellation.
            return False

Package the adapter and register an entry point:

    [project.entry-points."ai_team.providers"]
    acme-native = "acme_ai_team.adapter:AcmeNativeAdapter"

Install the package in the same Python environment that runs AI Team. The registry loads entry points at runtime. Then use the same \`add-provider\`, \`add-model\`, \`check-provider\` and \`set-route\` commands. The orchestrator and \`llm_router.py\` do not need provider-specific changes.

An embedding host can also register an adapter directly:

    registry = ProviderRegistry()
    registry.register_adapter("acme-native", AcmeNativeAdapter())

The adapter must define accurate \`supported_request_capabilities\`. A model is not routed for a capability unless both the model catalogue and the adapter protocol declare it.

## SecretStore integration

\`ProviderRegistry\` accepts a \`SecretResolver\`. The default CLI resolver reads only the environment variable named by \`api_key_env\`. For an application that already has a SecretStore, wrap its read-only lookup instead of creating another credential store:

    from ai_team.provider_platform import CallableSecretResolver, ProviderRegistry

    resolver = CallableSecretResolver(secret_store.get_secret)
    registry = ProviderRegistry(secret_resolver=resolver)

The callback must return a secret string or \`None\`. It must never log values. The base PR #19 runtime has environment-based secret resolution but no shared SecretStore API; this callback is the integration seam for a host-provided store. Do not store credentials in \`providers.json\`, \`router.json\`, source code or task records.

## Error and fallback semantics

- 401: authentication failure; no retry with the same provider credential.
- 403: permission failure, unless provider response classifies it as billing/quota.
- 402 or explicit quota/billing response: billing failure; no implicit paid switch.
- 429: rate limit; route cooldown and a permitted fallback may be used.
- Temporary 408/409/425/5xx and network failures may be retried within configured limits.
- A paid POST timeout after request transmission has an uncertain outcome. The Router stops retries and fallback to avoid charging twice.
- A fallback is considered only if the provider is enabled, the model exists, billing permission is satisfied, the model and adapter support required capabilities, and local rate/budget limits allow it.

Provider errors are normalized. Raw response bodies, API keys, prompts and authorization headers are not written to usage logs. Usage can be viewed by provider/model, role, project and task:

    python llm_router.py usage
    python llm_router.py errors

## Tool calling (requesting only)

`ProviderRequest` carries an optional unified `messages` tuple
(system/developer/user/assistant/tool) and `tools` JSON-Schema definitions;
when `messages` is empty the legacy prompt/system text mode is used unchanged.
`ProviderResponse.tool_calls` returns one normalized shape
(`id`, `name`, `arguments` dict, `raw_arguments`) and `raw` preserves the
original provider message fragment. The OpenAI-compatible adapter declares the
`tools` request capability, forwards `tools`/`messages`, and accepts empty
content only when tool calls are present.

`ModelRouter.generate(..., messages=..., tools=...)` requires the `tools`
capability on every candidate route; routes without verified support are
rejected with explicit reasons — there is no silent text-model fallback.
Capabilities come only from provider documentation, compatible-API checks or
owner configuration, never from model names. Execution of requested calls
happens in the Agent Tool Runtime (`ai_team/tool_runtime.py`), not in the
Router — see docs/AGENT_TOOLS.md.

## Vision (image input)

Multimodal content uses the same unified `messages` contract: a message
`content` may be a list of parts `{"type": "text", "text": ...}` and
`{"type": "image_url", "image_url": {"url": ...}}` where the URL is an
`https://` link or a base64 `data:image/(jpeg|png|webp/gif)` URI (bounded
size). `ModelRouter.generate(messages=...)` detects image parts and adds the
`vision` required capability; routes without a verified vision-capable model
are rejected before any HTTP request with explicit reasons — there is no
silent fallback to a text-only or paid model.

Vision is gated at BOTH levels, and capability flags are never inferred from
model names: the adapter must declare `vision` in
`supported_request_capabilities` (the built-in `openai-compatible` adapter
does), the concrete model must carry `vision` in its catalogue
`ModelSpec.capabilities` (owner/provider configuration), and the request
must require it. The adapter re-checks image messages defensively
(`incompatible_model` / `invalid_request` categories) before dispatch.
Text, tool calling and images can coexist in one request; legacy Gemini and
OpenRouter paths never receive image content — an image request against them
is refused with "capabilities are not verified in the legacy catalogue".

## Current scope

The OpenAI-compatible adapter currently implements non-streaming chat completion and model discovery. Provider-specific protocols may implement their own capabilities and cancellation. \`ModelRouter.generate()\` is a completion API (text messages, optionally tools). Streaming is declared only when both the model and adapter support it; the built-in OpenAI-compatible completion path does not claim streaming support.

The legacy Gemini and OpenRouter request implementations remain intact (text-only; they never receive tools or image content). Existing policies and configured free routes continue to work. The platform adds no third-party runtime dependency and does not make paid API calls during tests. A real free vision model must be configured by the owner (catalogue capabilities + key); the repository ships no pre-approved vision route and never enables one automatically.
