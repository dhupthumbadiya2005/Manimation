"""The models a project can run on, and whether each one is usable right now.

Two models, one per provider:
- ``claude``: Claude on Anthropic, with the agent mix of ``MANIMATION_PROFILE``
  (economy = Sonnet for every agent, quality = Opus plans and repairs).
- ``gpt-5.4``: GPT-5.4 deployed on Azure AI Foundry (OpenAI-compatible v1 API).
"""

from __future__ import annotations

import os
from dataclasses import asdict, dataclass

ANTHROPIC = "anthropic"
AZURE = "azure"


@dataclass(frozen=True)
class ModelOption:
    id: str                 # value stored on the project
    label: str
    provider: str
    note: str
    input_usd: float        # per million tokens
    output_usd: float
    cached_usd: float


CLAUDE = "claude"
GPT = "gpt-5.4"

MODELS: list[ModelOption] = [
    ModelOption(CLAUDE, "Claude Sonnet 5.5", ANTHROPIC,
                "Sonnet for every agent; MANIMATION_PROFILE=quality adds Opus for planning and repairs (~2x price).",
                2.00, 10.00, 0.20),
    ModelOption(GPT, "GPT-5.4", AZURE,
                "GPT-5.4 deployed on Azure AI Foundry.", 2.50, 15.00, 0.25),
]
BY_ID = {m.id: m for m in MODELS}

# Ids stored by projects made before the model list was cut to two.
LEGACY = {"claude-economy": CLAUDE, "claude-quality": CLAUDE}


def resolve(model_id: str | None) -> str | None:
    return LEGACY.get(model_id, model_id) if model_id else model_id


def azure_endpoint() -> str | None:
    """The OpenAI v1 base URL of the Azure resource, e.g. https://x.openai.azure.com/openai/v1.

    ``AZURE_OPENAI_ENDPOINT`` may be the bare resource URL (``https://x.openai.azure.com``
    or ``https://x.services.ai.azure.com``); ``/openai/v1`` is added when missing.
    """
    url = os.environ.get("AZURE_OPENAI_ENDPOINT", "").strip().rstrip("/")
    if not url:
        return None
    if not url.endswith("/openai/v1"):
        url = url.removesuffix("/openai") + "/openai/v1"
    return url


def azure_key() -> str | None:
    return os.environ.get("AZURE_OPENAI_API_KEY") or None


def azure_deployment() -> str:
    """The deployment name in Foundry (sent as ``model``); defaults to the model name."""
    return os.environ.get("AZURE_OPENAI_DEPLOYMENT") or GPT


def unavailable_reason(option: ModelOption) -> str | None:
    """Why this model cannot be used now, or None if it can."""
    if option.provider == ANTHROPIC:
        return None if os.environ.get("ANTHROPIC_API_KEY") else "ANTHROPIC_API_KEY is not set in .env"
    missing = [name for name, value in (("AZURE_OPENAI_ENDPOINT", azure_endpoint()),
                                        ("AZURE_OPENAI_API_KEY", azure_key())) if not value]
    return f"{' and '.join(missing)} not set in .env" if missing else None


def default_model() -> str:
    """``MANIMATION_MODEL`` if set, else Claude if configured, else GPT-5.4 if configured, else Claude."""
    configured = resolve(os.environ.get("MANIMATION_MODEL"))
    if configured in BY_ID:
        return configured
    for option in MODELS:
        if unavailable_reason(option) is None:
            return option.id
    return CLAUDE


def catalog() -> list[dict]:
    default = default_model()
    return [{**asdict(m), "available": unavailable_reason(m) is None,
             "unavailable_reason": unavailable_reason(m), "default": m.id == default}
            for m in MODELS]
