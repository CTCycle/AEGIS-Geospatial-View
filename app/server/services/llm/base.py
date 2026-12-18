from __future__ import annotations

import json

from abc import ABC, abstractmethod
from collections.abc import Sequence
from typing import Any

from server.common.typing import is_json_array, is_json_object
from server.domain.llm.types import (
    LLMRequest,
    LLMResult,
    LLMToolDefinition,
    ModelDescriptor,
)
from server.services.llm.errors import LLMRequestSchemaError, LLMStructuredOutputError


###############################################################################
def parse_native_tool_arguments(
    value: object,
) -> tuple[dict[str, Any] | None, str | None]:
    """Parse one provider tool-argument frame without losing protocol errors.

    An empty object is valid only when the provider actually supplied an empty
    object.  Missing, malformed, scalar, and array values stay distinguishable
    so the agent loop can return a recoverable malformed-call result.
    """

    if value is None:
        return None, "arguments_missing"
    if is_json_object(value):
        return dict(value), None
    if isinstance(value, str):
        try:
            loaded = json.loads(value)
        except json.JSONDecodeError:
            return None, "invalid_json"
        if is_json_object(loaded):
            return dict(loaded), None
        return None, "arguments_not_object"
    return None, "arguments_not_object"


###############################################################################
def normalize_native_tool_name(
    value: object,
    parse_error: str | None,
) -> tuple[str, str | None]:
    """Normalize a function name and preserve missing-name diagnostics."""

    name = str(value or "").strip()
    return name, parse_error or ("missing_name" if not name else None)


###############################################################################
def function_tool_schema(tool: LLMToolDefinition) -> dict[str, Any]:
    """The function-tool shape shared by the OpenAI-compatible APIs and Ollama."""

    return {
        "type": "function",
        "function": {
            "name": tool.name,
            "description": tool.description,
            "parameters": tool.parameters_json_schema,
        },
    }


###############################################################################
def _positive_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        parsed = int(value)  # type: ignore[arg-type]
    except TypeError, ValueError:
        return None
    return parsed if parsed > 0 else None


###############################################################################
def capped_output_tokens(configured: object, maximum: object) -> int | None:
    """The configured output limit, held to the maximum the model accepts."""

    requested = _positive_int(configured)
    ceiling = _positive_int(maximum)
    if requested is None or ceiling is None:
        return requested
    return min(requested, ceiling)


###############################################################################
class LLMProvider(ABC):
    provider_name: str
    chat_protocol: str = "unknown"

    # -------------------------------------------------------------------------
    def protocol_for_model(self, model: str) -> str:
        """Name the wire protocol used for ``model`` in traces and diagnostics."""
        _ = model
        return self.chat_protocol

    # -------------------------------------------------------------------------
    @abstractmethod
    def list_models(self) -> list[ModelDescriptor]: ...

    # -------------------------------------------------------------------------
    @abstractmethod
    async def achat(
        self,
        request: LLMRequest,
        *,
        tools: Sequence[LLMToolDefinition] | None = None,
        tool_choice: str | None = "auto",
    ) -> LLMResult:
        """Execute the provider's canonical asynchronous chat protocol."""
        raise NotImplementedError

    # -------------------------------------------------------------------------
    def supports_tools(self, model: str) -> bool | None:
        _ = model
        return None

    # -------------------------------------------------------------------------
    def supports_vision(self, model: str) -> bool | None:
        """Report whether ``model`` can accept image content parts.

        ``True``/``False`` are explicit; ``None`` means unknown.  Vision
        attachment is gated on this predicate so images are never sent to a
        model that cannot consume them.
        """
        _ = model
        return None

    # -------------------------------------------------------------------------
    def _validate_request_capabilities(self, request: LLMRequest) -> None:
        for tool in request.tools or []:
            if not tool.name.strip() or not self._is_json_schema(
                tool.parameters_json_schema
            ):
                raise LLMRequestSchemaError(
                    provider=self.provider_name,
                    model=request.model,
                    stage="tool_definition",
                    detail="A native tool definition has an invalid name or parameters schema.",
                )
        request_tool_state = request.metadata.get("supports_tools")
        supports_tools = (
            request_tool_state
            if isinstance(request_tool_state, bool)
            else self.supports_tools(request.model)
        )
        if request.tools and supports_tools is False:
            raise LLMStructuredOutputError(
                category="model_capability",
                provider=self.provider_name,
                model=request.model,
                stage="tool_calling",
                code="model_tools_unsupported",
                detail=(
                    f"Model '{request.model}' for provider '{self.provider_name}' "
                    "does not support native tools."
                ),
            )
        if request.metadata.get("requires_vision") is True:
            supports_vision = self.supports_vision(request.model)
            if supports_vision is not True:
                raise LLMStructuredOutputError(
                    category="model_capability",
                    provider=self.provider_name,
                    model=request.model,
                    stage="vision_content",
                    code="model_vision_unsupported",
                    detail=(
                        f"Model '{request.model}' for provider '{self.provider_name}' "
                        "does not support vision content."
                    ),
                )

    # -------------------------------------------------------------------------
    @staticmethod
    def _is_json_schema(value: object) -> bool:
        if not is_json_object(value):
            return False
        schema_type = value.get("type")
        if schema_type is not None and schema_type not in {
            "array",
            "boolean",
            "integer",
            "null",
            "number",
            "object",
            "string",
        }:
            return False
        properties = value.get("properties")
        if properties is not None and not is_json_object(properties):
            return False
        required = value.get("required")
        if required is not None and (
            not is_json_array(required)
            or not all(isinstance(item, str) and item.strip() for item in required)
        ):
            return False
        items = value.get("items")
        if items is not None and not is_json_object(items):
            return False
        return True
