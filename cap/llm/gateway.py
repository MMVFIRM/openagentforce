from __future__ import annotations

import json
from typing import Any, Callable

import httpx
from sqlalchemy.orm import Session

from ..crypto import get_secret
from ..db import LlmProvider
from .providers import AnthropicAdapter, LlmError, LlmRunResult, OpenAICompatibleAdapter, OpenAIResponsesAdapter, ToolCall, ToolResult


class LlmGateway:
    def __init__(self, *, transport: httpx.BaseTransport | None = None):
        self.transport = transport

    def adapter(self, db: Session, provider: LlmProvider):
        config = json.loads(provider.config_json or "{}")
        api_key = get_secret(db, provider.tenant_id, provider.environment_id, provider.api_key_secret) if provider.api_key_secret else None
        kind = provider.kind
        if kind == "openai":
            if not api_key: raise LlmError("OpenAI provider requires an API key")
            return OpenAIResponsesAdapter(model=provider.model, base_url=provider.base_url, api_key=api_key, config=config, transport=self.transport)
        if kind == "anthropic":
            if not api_key: raise LlmError("Anthropic provider requires an API key")
            return AnthropicAdapter(model=provider.model, base_url=provider.base_url, api_key=api_key, config=config, transport=self.transport)
        if kind in {"openai_compatible", "ollama", "azure_openai"}:
            if kind == "azure_openai" and not api_key: raise LlmError("Azure OpenAI provider requires an API key")
            return OpenAICompatibleAdapter(kind=kind, model=provider.model, base_url=provider.base_url, api_key=api_key, config=config, transport=self.transport)
        raise LlmError(f"unsupported LLM provider kind: {kind}")

    def run(self, db: Session, provider: LlmProvider, *, system: str, prompt: str, history: list[dict[str, str]], tools: list[dict[str, Any]], execute: Callable[[ToolCall], dict[str, Any]], max_steps: int = 6) -> LlmRunResult:
        if not provider.enabled: raise LlmError("LLM provider is disabled")
        return self.adapter(db, provider).run(system=system, prompt=prompt, history=history, tools=tools, execute=execute, max_steps=max_steps)


__all__ = ["LlmGateway", "LlmError", "ToolCall", "ToolResult"]
