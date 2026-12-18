"""Model calls of a run: retries, token accounting and attached images."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import urlparse

from server.common.logging_handlers import log_unexpected_failure
from server.domain.agent.capability_route import (
    AgentRunState,
)
from server.domain.agent.trace import TraceKind
from server.domain.llm.types import (
    LLMRequest,
    LLMResult,
    LLMToolDefinition,
)
from server.prompts.agent import NATIVE_CONTEXT_PREFIX
from server.services.agent.model_messages import (
    model_context_messages,
    working_state_message,
)
from server.services.agent.run_context import (
    AgentLoopRequest,
    AgentRunControlSignal,
    emit_trace,
    ensure_run_control,
)
from server.services.agent.vision_policy import (
    ITERATION_CALL_KIND,
    TERMINAL_CALL_KIND,
    VisionPolicyEngine,
)
from server.services.llm.context_budget import (
    compute_context_usage,
    estimate_input_sections,
    merge_provider_context_usage,
)
from server.services.llm.errors import (
    LLMProviderRequestError,
    LLMStructuredOutputError,
)
from server.services.llm.multimodal import attach_image, messages_contain_image
from server.services.llm.request_deadline import REQUEST_DEADLINE_METADATA_KEY
from server.services.llm.transport import LLMTransportPolicy

LOGGER = logging.getLogger(__name__)

USER_IMAGE_CAPTION = (
    "Image attached by the user to this request. Use its visual clues as evidence "
    "about the place or subject; a location inferred from it is a hypothesis."
)

USER_IMAGE_UNSUPPORTED_NOTE = (
    "The user attached an image, but the selected model cannot view images. Say so "
    "and do not describe or guess its content."
)


###############################################################################
class AgentProvider(Protocol):
    # -------------------------------------------------------------------------
    async def achat(
        self,
        request: LLMRequest,
        *,
        tools: Sequence[LLMToolDefinition] | None = None,
        tool_choice: str | None = "auto",
    ) -> LLMResult: ...

    # -------------------------------------------------------------------------
    def supports_vision(self, model: str) -> bool | None: ...


###############################################################################
class AgentProviderFactory(Protocol):
    # -------------------------------------------------------------------------
    def get_provider(self, provider: str) -> AgentProvider: ...


###############################################################################
def hit_output_limit(result: LLMResult) -> bool:
    reason = (result.finish_reason or "").strip().lower()
    return reason in {"length", "max_tokens", "max_output_tokens"}


###############################################################################
def _is_capture_identity(value: str) -> bool:
    return value.count(":") == 1


###############################################################################
def _split_capture_identity(value: str) -> tuple[str, int]:
    map_session_id, _, revision = value.partition(":")
    return map_session_id, int(revision)


###############################################################################
def _vision_caption(state: AgentRunState, capture_ref: str) -> str:
    """Concise caption telling the model what the image represents."""

    # The candidate is cleared at acknowledgement, so the capture shows the
    # session that was just committed.
    session = state.prepared_map_session or state.active_map_session
    basemap_id = ""
    overlay_count = 0
    if session is not None:
        basemap_id = str(session.basemap_id or "")
        overlay_count = len(session.overlay_collection.instances)
    return (
        "This is a capture of the map rendered by the agent for this request "
        f"(render {capture_ref}). "
        f"Basemap: {basemap_id or 'default'}; overlay count: {overlay_count}. "
        "Inspect the rendered map directly for anything the structured "
        "state does not capture."
    )


###############################################################################
async def _emit_vision_trace(
    request: AgentLoopRequest,
    kind: TraceKind,
    capture_ref: str | None,
    extra: dict[str, Any] | None = None,
) -> None:
    state = request.state
    payload: dict[str, Any] = {"capture_ref": capture_ref}
    if extra:
        payload.update(extra)
    await emit_trace(
        request,
        kind,
        payload,
        iteration=state.current_iteration if state.current_iteration > 0 else None,
    )


###############################################################################
def _model_call_error(
    request: AgentLoopRequest, exc: Exception, *, attempts: int, timeout: float
) -> LLMProviderRequestError:
    """Normalize any failed model call into one structured provider error."""

    if isinstance(exc, LLMProviderRequestError):
        return exc
    if isinstance(exc, TimeoutError):
        return LLMProviderRequestError(
            provider=request.provider,
            model=request.model,
            stage="model_call",
            code="model_call_timeout",
            retryable=False,
            category="provider_api",
            # The call did not complete within this run's per-call
            # limit; a slow generation is the usual cause.
            timeout_origin="model_call_deadline",
            diagnostics={
                "exception_type": type(exc).__name__,
                "timeout_seconds": round(timeout, 1),
            },
        )
    # Raw exceptions here are adapter or transport faults that the
    # normalized provider error would otherwise hide.
    log_unexpected_failure(
        LOGGER,
        exc,
        stage="model_call",
        level=logging.WARNING,
        run_id=request.state.run_id or request.state.request_id,
        provider=request.provider,
        model=request.model,
        attempt=attempts,
    )
    return LLMProviderRequestError.from_exception(
        exc, provider=request.provider, model=request.model, stage="model_call"
    )


###############################################################################
def _context_usage_for_request(
    llm_request: LLMRequest,
    provider_usage: dict[str, Any] | None = None,
) -> dict[str, Any]:
    base_usage = compute_context_usage(
        llm_request, provider=llm_request.provider or "unknown"
    )
    return {
        **merge_provider_context_usage(base_usage, provider_usage).to_dict(),
        "input_sections": estimate_input_sections(
            llm_request.messages, working_state_prefix=NATIVE_CONTEXT_PREFIX
        ),
    }


###############################################################################
def _record_context_usage(
    request: AgentLoopRequest,
    usage: dict[str, Any] | None,
    attempt: int,
    call_phase: str,
) -> None:
    if not isinstance(usage, dict):
        return
    usage = {**usage, "call_phase": call_phase}
    trace_usage = {
        "phase": "native_loop",
        "model": request.model,
        "attempt": attempt,
        "model_call": request.state.model_calls,
        **usage,
    }
    request.budget.record_context_allocation(trace_usage)
    request.state.context_usage_trace.append(dict(trace_usage))
    request.state.model_trace.append(
        {
            "attempt": attempt,
            "model_call": request.state.model_calls,
            "status": "observed",
            "estimated_input_tokens": trace_usage.get("estimated_input_tokens"),
            "reported_input_tokens": trace_usage.get("reported_input_tokens"),
            "reported_output_tokens": trace_usage.get("reported_output_tokens"),
            "usage_source": trace_usage.get("usage_source"),
        }
    )
    callback = request.context_usage_callback
    if callback is None:
        return
    try:
        callback(dict(usage))
    except Exception:
        # Telemetry must not change the model/tool execution semantics.
        return


###############################################################################
def _provider_protocol(provider: AgentProvider, model: str) -> str:
    protocol_for_model = getattr(provider, "protocol_for_model", None)
    if not callable(protocol_for_model):
        return "unknown"
    return str(protocol_for_model(model))


###############################################################################
def _provider_endpoint_host(provider: AgentProvider) -> str | None:
    base_url = getattr(provider, "base_url", None)
    if not isinstance(base_url, str) or not base_url:
        return None
    hostname = urlparse(base_url).hostname
    return hostname if hostname else None


###############################################################################
def _record_provider_failure(
    request: AgentLoopRequest,
    exc: LLMProviderRequestError,
    *,
    attempts: int,
    protocol: str,
    endpoint_host: str | None,
) -> None:
    diagnostics = dict(exc.diagnostics)
    request.state.model_trace.append(
        {
            "attempt": attempts,
            "model_call": request.state.model_calls,
            "status": "failed",
            "provider": request.provider,
            "model": request.model,
            "protocol": protocol,
            "endpoint_host": endpoint_host,
            "error_code": exc.code,
            "exception_class": diagnostics.get("exception_type", type(exc).__name__),
            "win32_error": diagnostics.get("winerror"),
            "http_status": exc.http_status,
            "timeout_origin": exc.timeout_origin or "unknown",
            "retryable": exc.retryable,
            "diagnostics": diagnostics,
        }
    )


###############################################################################
@dataclass(frozen=True)
class ModelClient:
    """Call the selected model under one run's budget and transport policy."""

    transport_policy: LLMTransportPolicy
    capture_store: Any | None

    # -------------------------------------------------------------------------
    async def step(
        self,
        request: AgentLoopRequest,
        provider: AgentProvider,
        messages: list[dict[str, Any]],
        tools: list[LLMToolDefinition],
        *,
        call_kind: str = ITERATION_CALL_KIND,
        turn_instructions: list[dict[str, Any]] | None = None,
    ) -> LLMResult:
        working = working_state_message(request.state, request.max_tool_result_chars)
        model_messages = [
            *model_context_messages(request, messages),
            {"role": "system", "content": working},
            *(turn_instructions or []),
        ]
        model_messages = await self._attach_vision_capture(
            request,
            provider,
            model_messages,
            call_kind=call_kind,
        )
        return await self.call(
            request,
            provider,
            model_messages,
            tools,
            tool_choice="auto" if tools else "none",
            terminal=call_kind == TERMINAL_CALL_KIND,
        )

    # -------------------------------------------------------------------------
    async def _attach_vision_capture(
        self,
        request: AgentLoopRequest,
        provider: AgentProvider,
        model_messages: list[dict[str, Any]],
        *,
        call_kind: str,
    ) -> list[dict[str, Any]]:
        """Attach a captured map image when the vision policy allows it.

        Vision degrades cleanly: a missing/unsupported capability, a missing
        capture, or an exhausted vision budget simply leaves the messages
        unchanged and records a trace event.  This never alters retry counts
        or budgets.
        """

        state = request.state
        capture_store = self.capture_store
        if capture_store is None:
            return model_messages
        supports_vision = (
            provider.supports_vision(request.model)
            if hasattr(provider, "supports_vision")
            else None
        )
        engine = VisionPolicyEngine(
            policy=request.vision_policy,
            vision_supported=supports_vision,
            max_vision_calls=request.vision_max_calls,
        )
        capture_ref = engine.current_capture_ref(state)
        capture = None
        if capture_ref and _is_capture_identity(capture_ref):
            map_session_id, collection_revision = _split_capture_identity(capture_ref)
            capture = capture_store.get(
                request.state.run_id or request.state.request_id,
                map_session_id,
                collection_revision,
            )
        # Judge the policy as if the capture existed, so ``capture_missing``
        # is recorded only when an image was wanted but never arrived.
        if capture_ref is None or not engine.should_attach(
            state,
            capture_ref=capture_ref,
            capture_present=True,
            call_kind=call_kind,
        ):
            return model_messages
        if capture is None:
            if call_kind == TERMINAL_CALL_KIND:
                await _emit_vision_trace(request, "capture_missing", capture_ref)
            return model_messages
        caption = _vision_caption(state, capture_ref)
        model_messages = attach_image(
            model_messages,
            data=capture.image_base64,
            mime_type=capture.mime_type,
            caption=caption,
        )
        engine.mark_attached(state, capture_ref=capture_ref)
        await _emit_vision_trace(
            request,
            "vision_attached",
            capture_ref,
            {
                "mime_type": capture.mime_type,
                "width": capture.width,
                "height": capture.height,
                "call_kind": call_kind,
                "vision_calls": (
                    state.vision_state.vision_calls if state.vision_state else 0
                ),
            },
        )
        return model_messages

    # -------------------------------------------------------------------------
    async def _attach_user_image(
        self,
        request: AgentLoopRequest,
        provider: AgentProvider,
        messages: list[dict[str, Any]],
        *,
        first_call: bool,
    ) -> list[dict[str, Any]]:
        """Give every model call of the run the image the user attached.

        Independent of the map-capture vision policy: the image is part of the
        request itself. A model without vision gets a note instead, so it can
        tell the user rather than guess.
        """

        capture_store = self.capture_store
        if capture_store is None:
            return messages
        attachment = capture_store.attachment_for_run(
            request.state.run_id or request.state.request_id
        )
        if attachment is None:
            return messages
        supported = (
            provider.supports_vision(request.model)
            if hasattr(provider, "supports_vision")
            else None
        )
        if supported is not True:
            if first_call:
                await _emit_vision_trace(request, "user_image_unsupported", None)
            return [
                *messages,
                {"role": "system", "content": USER_IMAGE_UNSUPPORTED_NOTE},
            ]
        if first_call:
            await _emit_vision_trace(
                request,
                "user_image_attached",
                None,
                {
                    "mime_type": attachment.mime_type,
                    "width": attachment.width,
                    "height": attachment.height,
                },
            )
        return attach_image(
            messages,
            data=attachment.image_base64,
            mime_type=attachment.mime_type,
            caption=USER_IMAGE_CAPTION,
        )

    # -------------------------------------------------------------------------
    async def call(
        self,
        request: AgentLoopRequest,
        provider: AgentProvider,
        messages: list[dict[str, Any]],
        tools: list[LLMToolDefinition],
        *,
        tool_choice: str,
        budget_stage: str = "model_step",
        terminal: bool = False,
    ) -> LLMResult:
        ensure_run_control(request)
        request.budget.ensure_available(budget_stage)
        messages = await self._attach_user_image(
            request, provider, messages, first_call=budget_stage == "route_request"
        )
        metadata: dict[str, Any] = {
            "supports_tools": True,
            REQUEST_DEADLINE_METADATA_KEY: request.budget.deadline_monotonic,
        }
        if messages_contain_image(messages):
            # Fail closed at the provider boundary if a non-vision model is
            # ever handed image content.
            metadata["requires_vision"] = True
        protocol = _provider_protocol(provider, request.model)
        endpoint_host = _provider_endpoint_host(provider)
        metadata["protocol"] = protocol
        if endpoint_host is not None:
            metadata["endpoint_host"] = endpoint_host
        profile_metadata = dict(request.context_profile_metadata)
        if (
            profile_metadata.get("context_profile_provider") == request.provider
            and profile_metadata.get("context_profile_model") == request.model
        ):
            metadata.update(profile_metadata)
        # The user's global cap applies to every model; providers still clamp
        # it to the model's published ``maximum_output_tokens``.
        metadata["max_tokens"] = request.max_output_tokens
        llm_request = LLMRequest(
            model=request.model,
            provider=request.provider,
            provider_session_id=request.state.conversation_id,
            messages=messages,
            temperature=request.temperature,
            tools=tools or None,
            tool_choice=tool_choice,
            metadata=metadata,
        )
        # Which loop phase spends the tokens: the route call, tool-loop
        # decisions, or the tools-disabled answer synthesis.
        call_phase = (
            "routing"
            if budget_stage == "route_request"
            else "finalization"
            if terminal
            else "execution"
        )
        attempts = 0
        while True:
            attempts += 1
            ensure_run_control(request)
            request.budget.ensure_available(budget_stage)
            timeout = request.budget.operation_timeout(
                budget_stage,
                requested_seconds=request.max_model_call_seconds,
            )
            request.budget.record_model_call(terminal=terminal)
            request.state.model_calls += 1
            stage_metadata: dict[str, Any] = {
                "provider": request.provider,
                "model": request.model,
                "attempt": attempts,
            }
            try:
                with request.budget.observe(budget_stage, metadata=stage_metadata):
                    result = await asyncio.wait_for(
                        provider.achat(
                            llm_request,
                            tools=tools or None,
                            tool_choice=tool_choice,
                        ),
                        timeout=timeout,
                    )
                    stage_metadata.update(result.provider_timings)
                ensure_run_control(request)
                _record_context_usage(
                    request,
                    _context_usage_for_request(llm_request, result.context_usage),
                    attempts,
                    call_phase,
                )
                return result
            except AgentRunControlSignal, LLMStructuredOutputError:
                raise
            except Exception as exc:
                error = _model_call_error(
                    request, exc, attempts=attempts, timeout=timeout
                )
                _record_context_usage(
                    request,
                    _context_usage_for_request(llm_request, error.context_usage),
                    attempts,
                    call_phase,
                )
                _record_provider_failure(
                    request,
                    error,
                    attempts=attempts,
                    protocol=protocol,
                    endpoint_host=endpoint_host,
                )
                if (
                    error.timeout_origin == "model_call_deadline"
                    and request.budget.remaining_seconds() <= 0.001
                ):
                    raise TimeoutError(
                        "The native agent run deadline expired during a model call."
                    ) from exc
                delay = (
                    self._retry_delay(request, attempts, error)
                    if error.retryable and attempts < self._attempt_limit(error)
                    else None
                )
                if delay is None:
                    if error is exc:
                        raise
                    raise error from exc
            request.budget.record_retry()
            request.budget.ensure_available("model_retry")
            await asyncio.sleep(delay)

    # -------------------------------------------------------------------------
    def _attempt_limit(self, error: LLMProviderRequestError) -> int:
        return self.transport_policy.attempts_for(
            rate_limited=error.code == "provider_rate_limited"
        )

    # -------------------------------------------------------------------------
    def _retry_delay(
        self,
        request: AgentLoopRequest,
        attempts: int,
        error: LLMProviderRequestError,
    ) -> float | None:
        """Return the pre-retry wait, or None when a provider-mandated wait exceeds the run budget."""

        delay = self.transport_policy.retry_delay(
            attempts,
            error.retry_after_seconds,
            rate_limited=error.code == "provider_rate_limited",
        )
        remaining = request.budget.remaining_seconds()
        if error.retry_after_seconds is None:
            return min(delay, remaining)
        return delay if delay <= remaining else None
