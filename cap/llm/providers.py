from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import quote, urlsplit

import httpx


class LlmError(RuntimeError):
    pass


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass(frozen=True)
class ToolResult:
    tool_call_id: str
    name: str
    result: dict[str, Any]


@dataclass(frozen=True)
class LlmRunResult:
    text: str
    tool_results: list[ToolResult]
    raw_steps: list[dict[str, Any]]
    usage: dict[str, Any]


def validate_base_url(kind: str, value: str) -> str:
    parsed = urlsplit(value.rstrip("/"))
    host = (parsed.hostname or "").lower()
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise LlmError("LLM base URL must not contain credentials, query parameters, or fragments")
    try:
        port = parsed.port
    except ValueError as exc:
        raise LlmError("LLM base URL contains an invalid port") from exc
    if kind == "openai" and (parsed.scheme != "https" or host != "api.openai.com" or port not in {None, 443}):
        raise LlmError("OpenAI provider must use https://api.openai.com/v1")
    if kind == "anthropic" and (parsed.scheme != "https" or host != "api.anthropic.com" or port not in {None, 443}):
        raise LlmError("Anthropic provider must use https://api.anthropic.com")
    if kind == "azure_openai" and (parsed.scheme != "https" or not host.endswith(".openai.azure.com") or port not in {None, 443}):
        raise LlmError("Azure OpenAI provider must use an *.openai.azure.com HTTPS endpoint")
    if kind in {"openai_compatible", "ollama"}:
        if parsed.scheme == "https":
            pass
        elif parsed.scheme == "http" and host in {"localhost", "127.0.0.1", "::1"}:
            pass
        else:
            raise LlmError("OpenAI-compatible HTTP endpoints are allowed only on loopback; remote endpoints require HTTPS")
    if parsed.scheme not in {"http", "https"} or not host:
        raise LlmError("invalid LLM base URL")
    return value.rstrip("/")


def _tool_arguments(value: Any, *, provider: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise LlmError(f"{provider} returned tool arguments that were not a JSON object")
    return value


def _json(response: httpx.Response) -> dict[str, Any]:
    try:
        body = response.json()
    except Exception as exc:
        raise LlmError(f"LLM provider returned non-JSON data ({response.status_code})") from exc
    if response.status_code >= 400:
        raise LlmError(f"LLM provider failed ({response.status_code}): {json.dumps(body)[:1000]}")
    return body


class OpenAIResponsesAdapter:
    def __init__(self, *, model: str, base_url: str, api_key: str, config: dict[str, Any], transport: httpx.BaseTransport | None = None):
        self.model = model
        self.base_url = validate_base_url("openai", base_url)
        self.api_key = api_key
        self.config = config
        self.transport = transport

    def run(self, *, system: str, prompt: str, history: list[dict[str, str]], tools: list[dict[str, Any]], execute: Callable[[ToolCall], dict[str, Any]], max_steps: int) -> LlmRunResult:
        input_items: list[dict[str, Any]] = [{"role": x["role"], "content": x["content"]} for x in history[-12:]]
        input_items.append({"role": "user", "content": prompt})
        tool_results: list[ToolResult] = []
        raw_steps: list[dict[str, Any]] = []
        usage: dict[str, Any] = {}
        for _ in range(max_steps):
            body = {
                "model": self.model,
                "instructions": system,
                "input": input_items,
                "store": False,
                "max_output_tokens": int(self.config.get("max_output_tokens", 1200)),
            }
            if tools:
                body["tools"] = tools
            with httpx.Client(timeout=float(self.config.get("timeout_seconds", 60)), transport=self.transport) as client:
                response = client.post(f"{self.base_url}/responses", headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}, json=body)
            data = _json(response)
            raw_steps.append(data)
            usage = data.get("usage") or usage
            output = list(data.get("output") or [])
            input_items.extend(output)
            calls: list[ToolCall] = []
            for item in output:
                if item.get("type") == "function_call":
                    try:
                        args = json.loads(item.get("arguments") or "{}")
                    except json.JSONDecodeError as exc:
                        raise LlmError("OpenAI returned invalid tool arguments") from exc
                    calls.append(ToolCall(str(item.get("call_id") or item.get("id")), str(item.get("name")), _tool_arguments(args, provider="OpenAI")))
            if not calls:
                text = str(data.get("output_text") or "")
                if not text:
                    pieces = []
                    for item in output:
                        if item.get("type") == "message":
                            for part in item.get("content") or []:
                                if part.get("type") in {"output_text", "text"}: pieces.append(str(part.get("text") or ""))
                    text = "\n".join(x for x in pieces if x)
                return LlmRunResult(text, tool_results, raw_steps, usage)
            for call in calls:
                result = execute(call)
                tool_results.append(ToolResult(call.id, call.name, result))
                input_items.append({"type": "function_call_output", "call_id": call.id, "output": json.dumps(result, sort_keys=True, default=str)})
        raise LlmError("LLM exceeded the configured tool-call step limit")


class OpenAICompatibleAdapter:
    def __init__(self, *, kind: str, model: str, base_url: str, api_key: str | None, config: dict[str, Any], transport: httpx.BaseTransport | None = None):
        self.kind = kind
        self.model = model
        self.base_url = validate_base_url(kind, base_url)
        self.api_key = api_key
        self.config = config
        self.transport = transport

    def _endpoint_headers(self) -> tuple[str, dict[str, str]]:
        if self.kind == "azure_openai":
            api_version = str(self.config.get("api_version", "2024-10-21"))
            deployment = quote(self.model, safe="")
            return f"{self.base_url}/openai/deployments/{deployment}/chat/completions?api-version={api_version}", {"api-key": str(self.api_key or "")}
        return f"{self.base_url}/chat/completions", ({"Authorization": f"Bearer {self.api_key}"} if self.api_key else {})

    def run(self, *, system: str, prompt: str, history: list[dict[str, str]], tools: list[dict[str, Any]], execute: Callable[[ToolCall], dict[str, Any]], max_steps: int) -> LlmRunResult:
        messages: list[dict[str, Any]] = [{"role": "system", "content": system}]
        messages.extend({"role": x["role"], "content": x["content"]} for x in history[-12:])
        messages.append({"role": "user", "content": prompt})
        chat_tools = [{"type": "function", "function": {"name": t["name"], "description": t.get("description", ""), "parameters": t["parameters"]}} for t in tools]
        tool_results: list[ToolResult] = []
        raw_steps: list[dict[str, Any]] = []
        usage: dict[str, Any] = {}
        endpoint, provider_headers = self._endpoint_headers()
        for _ in range(max_steps):
            body = {"model": self.model, "messages": messages, "temperature": float(self.config.get("temperature", 0)), "max_tokens": int(self.config.get("max_output_tokens", 1200))}
            if chat_tools:
                body["tools"] = chat_tools
                body["tool_choice"] = "auto"
            headers = {"Content-Type": "application/json", **provider_headers}
            with httpx.Client(timeout=float(self.config.get("timeout_seconds", 60)), transport=self.transport) as client:
                response = client.post(endpoint, headers=headers, json=body)
            data = _json(response); raw_steps.append(data); usage = data.get("usage") or usage
            choice = (data.get("choices") or [{}])[0]
            message = dict(choice.get("message") or {})
            calls = []
            for item in message.get("tool_calls") or []:
                function = item.get("function") or {}
                try: args = json.loads(function.get("arguments") or "{}")
                except json.JSONDecodeError as exc: raise LlmError("provider returned invalid tool arguments") from exc
                calls.append(ToolCall(str(item.get("id")), str(function.get("name")), _tool_arguments(args, provider="OpenAI-compatible provider")))
            messages.append({"role": "assistant", "content": message.get("content"), "tool_calls": message.get("tool_calls") or []})
            if not calls:
                return LlmRunResult(str(message.get("content") or ""), tool_results, raw_steps, usage)
            for call in calls:
                result = execute(call); tool_results.append(ToolResult(call.id, call.name, result))
                messages.append({"role": "tool", "tool_call_id": call.id, "content": json.dumps(result, sort_keys=True, default=str)})
        raise LlmError("LLM exceeded the configured tool-call step limit")


class AnthropicAdapter:
    def __init__(self, *, model: str, base_url: str, api_key: str, config: dict[str, Any], transport: httpx.BaseTransport | None = None):
        self.model = model
        self.base_url = validate_base_url("anthropic", base_url)
        self.api_key = api_key
        self.config = config
        self.transport = transport

    def run(self, *, system: str, prompt: str, history: list[dict[str, str]], tools: list[dict[str, Any]], execute: Callable[[ToolCall], dict[str, Any]], max_steps: int) -> LlmRunResult:
        messages: list[dict[str, Any]] = [{"role": x["role"], "content": x["content"]} for x in history[-12:] if x["role"] in {"user", "assistant"}]
        messages.append({"role": "user", "content": prompt})
        anthropic_tools = [{"name": t["name"], "description": t.get("description", ""), "input_schema": t["parameters"]} for t in tools]
        tool_results: list[ToolResult] = []
        raw_steps: list[dict[str, Any]] = []
        usage: dict[str, Any] = {}
        for _ in range(max_steps):
            body = {"model": self.model, "system": system, "messages": messages, "max_tokens": int(self.config.get("max_output_tokens", 1200)), "temperature": float(self.config.get("temperature", 0))}
            if anthropic_tools:
                body["tools"] = anthropic_tools
                body["tool_choice"] = {"type": "auto", "disable_parallel_tool_use": True}
            with httpx.Client(timeout=float(self.config.get("timeout_seconds", 60)), transport=self.transport) as client:
                response = client.post(f"{self.base_url}/v1/messages", headers={"x-api-key": self.api_key, "anthropic-version": str(self.config.get("anthropic_version", "2023-06-01")), "Content-Type": "application/json"}, json=body)
            data = _json(response); raw_steps.append(data); usage = data.get("usage") or usage
            content = list(data.get("content") or [])
            messages.append({"role": "assistant", "content": content})
            calls = [ToolCall(str(x.get("id")), str(x.get("name")), _tool_arguments(x.get("input") or {}, provider="Anthropic")) for x in content if x.get("type") == "tool_use"]
            if not calls:
                return LlmRunResult("\n".join(str(x.get("text") or "") for x in content if x.get("type") == "text"), tool_results, raw_steps, usage)
            blocks = []
            for call in calls:
                result = execute(call); tool_results.append(ToolResult(call.id, call.name, result))
                blocks.append({"type": "tool_result", "tool_use_id": call.id, "content": json.dumps(result, sort_keys=True, default=str)})
            messages.append({"role": "user", "content": blocks})
        raise LlmError("LLM exceeded the configured tool-call step limit")
