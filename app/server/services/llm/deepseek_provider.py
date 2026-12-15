from __future__ import annotations

from server.common.typing import is_json_array, is_json_object, json_array

import asyncio
import json
import time
from collections.abc import Sequence
from dataclasses import replace
from typing import Any

import httpx
from openai import AsyncOpenAI

from server.services.llm.base import (
    LLMProvider,
    normalize_native_tool_name,
    parse_native_tool_arguments,
)
from server.services.llm.context_budget import (
    apply_reported_usage,
    compute_context_usage,
    prepare_request,
)
from server.services.llm.multimodal import normalize_image_content_for_openai_chat
from server.services.llm.errors import (
    LLMProviderRequestError,
    LLMStructuredOutputError,
)
from server.services.llm.response_serialization import dump_response_payload
from server.services.llm.request_deadline import remaining_request_seconds
from server.services.llm.transport import (
    LLMTransportPolicy,
)
from server.domain.llm.types import (
    LLMRequest,
    LLMResult,
    LLMToolCall,
    LLMToolDefinition,
    ModelDescriptor,
)

DEFAULT_DEEPSEEK_BASE_URL = "https://api.deepseek.com"
RETIRED_DEEPSEEK_MODELS = frozenset({"deepseek-chat", "deepseek-reasoner"})


###############################################################################
class DeepSeekProvider(LLMProvider):
    provider_name = "deepseek"

    # -------------------------------------------------------------------------
    def __init__(
        self,
        *,
        api_key: str,
        base_url: str | None = None,
        transport_policy: LLMTransportPolicy | None = None,
    ) -> None:
        self.api_key = api_key
        self.base_url = (base_url or DEFAULT_DEEPSEEK_BASE_URL).rstrip("/")
        self.transport_policy = transport_policy or LLMTransportPolicy()
        self._declared_tool_support: dict[str, bool] = {}

    # -------------------------------------------------------------------------
    def _request_headers(self, request: LLMRequest | None = None) -> dict[str, str]:
        _ = request
        return {}

    # -------------------------------------------------------------------------
    def _async_client(
        self,
        request: LLMRequest | None = None,
        *,
        stage: str = "chat",
    ) -> Any:
        kwargs: dict[str, Any] = {
            "api_key": self.api_key,
            "base_url": self.base_url,
            "timeout": self.transport_policy.timeout_for(stage),
            "max_retries": 0,
            "http_client": httpx.AsyncClient(
                **self.transport_policy.httpx_options(stage)
            ),
        }
        headers = self._request_headers(request)
        if headers:
            kwargs["default_headers"] = headers
        return AsyncOpenAI(**kwargs)

    # -------------------------------------------------------------------------
    @staticmethod
    def _request_max_tokens(request: LLMRequest) -> int | None:
        def positive_int(value: object) -> int | None:
            if isinstance(value, bool):
                return None
            try:
                parsed = int(value)  # type: ignore[arg-type]
            except TypeError, ValueError:
                return None
            return parsed if parsed > 0 else None

        metadata = request.metadata
        configured = positive_int(
            metadata.get("max_tokens")
            or metadata.get("max_output_tokens")
            or metadata.get("max_completion_tokens")
        )
        maximum = positive_int(metadata.get("maximum_output_tokens"))
        if configured is None:
            return None
        return min(configured, maximum) if maximum is not None else configured

    # -------------------------------------------------------------------------
    @staticmethod
    def _request_thinking_options(request: LLMRequest) -> dict[str, Any]:
        mode = str(request.metadata.get("thinking_mode") or "").strip().lower()
        if mode not in {"enabled", "disabled"}:
            return {}
        return {"extra_body": {"thinking": {"type": mode}}}

    # -------------------------------------------------------------------------
    def _validate_model_selection(self, request: LLMRequest) -> None:
        if request.model.strip().lower() in RETIRED_DEEPSEEK_MODELS:
            raise LLMProviderRequestError(
                provider=self.provider_name,
                model=request.model,
                stage="request_validation",
                code="provider_model_retired",
                retryable=False,
            )

    # -------------------------------------------------------------------------
    def list_models(self) -> list[ModelDescriptor]:
        started = time.perf_counter()
        try:
            response = httpx.get(
                f"{self.base_url}/models",
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Accept": "application/json",
                },
                **self.transport_policy.httpx_options("catalog"),
            )
            response.raise_for_status()
            payload = response.json()
            if not is_json_object(payload) or not is_json_array(payload.get("data")):
                raise ValueError("DeepSeek models response has no data array")
        except LLMProviderRequestError:
            raise
        except Exception as exc:
            raise LLMProviderRequestError.from_exception(
                exc,
                provider=self.provider_name,
                model="*",
                stage="catalog",
                elapsed_ms=max(0, int((time.perf_counter() - started) * 1000)),
            ) from exc
        entries = json_array(payload.get("data"))
        models = [
            self._model_descriptor(item)
            for item in entries
            if is_json_object(item) and str(item.get("id") or "").strip()
        ]
        for model in models:
            supports_tools = model.metadata.get("supports_tools")
            if isinstance(supports_tools, bool):
                self._declared_tool_support[model.name.lower()] = supports_tools
        return models

    # -------------------------------------------------------------------------
    def supports_tools(self, model: str) -> bool | None:
        if model.strip().lower() in RETIRED_DEEPSEEK_MODELS:
            return False
        declared = self._declared_tool_support.get(model.strip().lower())
        if declared is not None:
            return declared
        return True if model.strip().lower().startswith("deepseek-") else None

    # -------------------------------------------------------------------------
    def supports_vision(self, model: str) -> bool | None:
        # The DeepSeek chat-completions lane is text-only; vision entrypoints
        # are served through the OpenCode adapter (``*vision*`` models).
        _ = model
        return False

    # -------------------------------------------------------------------------
    def _capabilities_for_model(self, model: str) -> set[str]:
        normalized = model.strip().lower()
        if normalized in RETIRED_DEEPSEEK_MODELS:
            return {"chat", "stream"}
        if normalized.startswith("deepseek-"):
            return {"chat", "stream", "structured", "structured_output", "tools"}
        return {"chat", "stream"}

    # -------------------------------------------------------------------------
    @staticmethod
    def tool_to_openai_schema(tool: LLMToolDefinition) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": tool.name,
                "description": tool.description,
                "parameters": tool.parameters_json_schema,
            },
        }

    # -------------------------------------------------------------------------
    async def achat(
        self,
        request: LLMRequest,
        *,
        tools: Sequence[LLMToolDefinition] | None = None,
        tool_choice: str | None = "auto",
    ) -> LLMResult:
        self._validate_model_selection(request)
        native_tools = list(tools or request.tools or [])
        effective_request = prepare_request(
            replace(request, tools=native_tools or None), provider=self.provider_name
        )
        usage = compute_context_usage(effective_request, provider=self.provider_name)
        try:
            self._validate_request_capabilities(effective_request)
        except LLMStructuredOutputError as exc:
            exc.context_usage = usage.to_dict()
            raise
        kwargs: dict[str, Any] = {}
        max_tokens = self._request_max_tokens(effective_request)
        if max_tokens is not None:
            kwargs["max_tokens"] = max_tokens
        kwargs.update(self._request_thinking_options(effective_request))
        if native_tools:
            kwargs["tools"] = [
                self.tool_to_openai_schema(tool) for tool in native_tools
            ]
            effective_choice = self._effective_tool_choice(
                tool_choice or request.tool_choice or "auto", native_tools
            )
            if effective_choice is not None:
                kwargs["tool_choice"] = effective_choice
        client: Any | None = None
        started = time.perf_counter()
        try:
            client = self._async_client(effective_request, stage="chat")
            request_client: Any = client
            remaining = remaining_request_seconds(effective_request)
            if remaining is not None:
                if remaining <= 0:
                    raise TimeoutError("The bounded LLM request deadline has expired.")
                with_options = getattr(client, "with_options", None)
                if callable(with_options):
                    request_client = with_options(timeout=remaining)
            kwargs.update(
                model=effective_request.model,
                messages=self.normalize_tool_messages(effective_request.messages),
                temperature=effective_request.temperature,
                stream=False,
            )
            response = await request_client.chat.completions.create(**kwargs)
            if _is_reasoning_only(response):
                response = await request_client.chat.completions.create(**kwargs)
        except asyncio.CancelledError:
            raise
        except LLMProviderRequestError:
            raise
        except Exception as exc:
            raise LLMProviderRequestError.from_exception(
                exc,
                provider=self.provider_name,
                model=request.model,
                stage="chat",
                context_usage=usage.to_dict(),
                elapsed_ms=max(0, int((time.perf_counter() - started) * 1000)),
            ) from exc
        finally:
            if client is not None:
                try:
                    await client.close()
                except Exception:
                    pass
        raw = dump_response_payload(response)
        usage = apply_reported_usage(usage, raw)
        content, tool_calls = self._parse_choice(response)
        return LLMResult(
            content=content,
            raw=raw,
            tool_calls=tool_calls,
            finish_reason=self._finish_reason(response),
            context_usage=usage.to_dict(),
        )

    # -------------------------------------------------------------------------
    def _effective_tool_choice(
        self, tool_choice: str, native_tools: Sequence[LLMToolDefinition]
    ) -> str | None:
        """Drop a forced choice that a lone tool already implies on OpenCode.

        An explicit ``required`` choice combined with disabled thinking is
        rejected (HTTP 400, "not yet supported") by some OpenCode upstream
        backends, and which backend serves a conversation is fixed by its
        session id. With exactly one tool the provider has no alternative to
        select, so omitting the choice keeps the contract on every backend.
        """

        if (
            tool_choice == "required"
            and len(native_tools) == 1
            and self.provider_name in {"opencode", "opencode-go"}
        ):
            return None
        return tool_choice

    # -------------------------------------------------------------------------
    @staticmethod
    def normalize_tool_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        normalized: list[dict[str, Any]] = []
        for message in messages:
            role = str(message.get("role") or "")
            if role == "assistant" and is_json_array(message.get("tool_calls")):
                normalized.append(
                    {
                        "role": "assistant",
                        "content": message.get("content"),
                        "tool_calls": [
                            {
                                "id": call.get("id"),
                                "type": "function",
                                "function": {
                                    "name": call.get("name"),
                                    "arguments": json.dumps(
                                        call.get("arguments") or {}
                                    ),
                                },
                            }
                            for call in message["tool_calls"]
                            if is_json_object(call)
                        ],
                    }
                )
                continue
            if role == "tool":
                normalized.append(
                    {
                        "role": "tool",
                        "tool_call_id": message.get("tool_call_id"),
                        "content": str(message.get("content") or ""),
                    }
                )
                continue
            content = message.get("content")
            if isinstance(content, list):
                chat_parts = normalize_image_content_for_openai_chat(content)
                if chat_parts is not None:
                    normalized.append(
                        {
                            "role": role,
                            "content": chat_parts,
                        }
                    )
                    continue
            normalized.append(message)
        return normalized

    # -------------------------------------------------------------------------
    def _model_descriptor(self, item: dict[str, Any]) -> ModelDescriptor:
        model_id = str(item.get("id") or "").strip()
        metadata: dict[str, Any] = {
            "family": model_id.split("-")[0] if "-" in model_id else model_id,
            "owned_by": str(item.get("owned_by") or "deepseek"),
            "tool_support_source": "provider",
        }
        if model_id.lower() in RETIRED_DEEPSEEK_MODELS:
            metadata["supports_tools"] = False
            metadata["supports_structured_output"] = False
            metadata["agent_selection_disabled_reason"] = (
                "DeepSeek retired this model. Select a model from the live catalog."
            )
        for key in (
            "context_window_tokens",
            "context_length",
            "context_window",
            "max_context_tokens",
            "maximum_output_tokens",
            "max_output_tokens",
            "max_completion_tokens",
        ):
            if item.get(key) is not None:
                metadata[key] = item[key]
        if any(
            key in metadata
            for key in (
                "context_window_tokens",
                "context_length",
                "context_window",
                "max_context_tokens",
                "maximum_output_tokens",
                "max_output_tokens",
                "max_completion_tokens",
            )
        ):
            metadata["context_profile_source"] = "provider_models_api"
            metadata["context_metadata_authority"] = "provider"
        raw_capabilities = item.get("capabilities")
        if is_json_array(raw_capabilities):
            normalized = {
                str(value).strip().lower()
                for value in raw_capabilities
                if str(value).strip()
            }
            metadata["supports_tools"] = "tools" in normalized
            metadata["supports_structured_output"] = bool(
                {"structured", "structured_output"} & normalized
            )
            capabilities = sorted(normalized)
        else:
            capabilities = sorted(self._capabilities_for_model(model_id))
        return ModelDescriptor(
            name=model_id,
            description=self._description_for_model(model_id),
            provider="deepseek",
            capabilities=capabilities,
            metadata=metadata,
        )

    # -------------------------------------------------------------------------
    @staticmethod
    def _description_for_model(model_id: str) -> str:
        normalized = model_id.lower()
        if "pro" in normalized:
            return "DeepSeek reasoning model for complex planning, coding, and tool-driven workflows."
        if "flash" in normalized:
            return (
                "Fast DeepSeek model for responsive chat, extraction, and agent tasks."
            )
        if "reasoner" in normalized:
            return "DeepSeek reasoning model compatible with structured outputs and native tool use."
        if "chat" in normalized:
            return "General-purpose DeepSeek chat model."
        return "DeepSeek model discovered from the configured provider account."

    # -------------------------------------------------------------------------
    def _parse_choice(self, response: Any) -> tuple[str, list[LLMToolCall]]:
        choices: list[Any] = list(getattr(response, "choices", None) or [])
        if not choices:
            return "", []
        message = getattr(choices[0], "message", None)
        if message is None:
            return "", []
        content = getattr(message, "content", None)
        text = content if isinstance(content, str) else ""
        raw_tool_calls: list[Any] = list(getattr(message, "tool_calls", None) or [])
        tool_calls: list[LLMToolCall] = []
        for call in raw_tool_calls:
            function = getattr(call, "function", None)
            arguments = getattr(function, "arguments", None)
            parsed_arguments, parse_error = parse_native_tool_arguments(arguments)
            name, parse_error = normalize_native_tool_name(
                getattr(function, "name", None), parse_error
            )
            tool_calls.append(
                LLMToolCall(
                    id=getattr(call, "id", None),
                    name=name,
                    arguments=parsed_arguments,
                    parse_error=parse_error,
                )
            )
        return text, tool_calls

    # -------------------------------------------------------------------------
    @staticmethod
    def _finish_reason(response: Any) -> str | None:
        choices: list[Any] = list(getattr(response, "choices", None) or [])
        if not choices:
            return None
        finish_reason = getattr(choices[0], "finish_reason", None)
        return str(finish_reason) if finish_reason else None


###############################################################################
def _is_reasoning_only(response: Any) -> bool:
    """Return whether a reasoning model stopped after thinking, with no answer or tool call."""

    choices: list[Any] = list(getattr(response, "choices", None) or [])
    message = getattr(choices[0], "message", None) if choices else None
    if message is None or getattr(message, "tool_calls", None):
        return False
    content = getattr(message, "content", None)
    return not (isinstance(content, str) and content.strip()) and bool(
        getattr(message, "reasoning_content", None)
    )
