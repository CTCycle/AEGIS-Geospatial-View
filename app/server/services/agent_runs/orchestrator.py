from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from contextlib import suppress
from functools import partial
from typing import Any, cast

from server.common.blocking import run_blocking
from server.common.logging_handlers import log_unexpected_failure
from server.common.typing import is_json_object
from server.contracts.geospatial import MapSession
from server.contracts.runs import AgentRunSnapshot
from server.domain.agent.trace import AgentCheckpoint, AgentTraceEvent, TraceKind
from server.domain.agent.capability_route import AgentRunState as NativeRunState
from server.contracts.chat import ChatTurnRequest, ChatTurnResponse
from server.contracts.events import (
    RUN_PROGRESS_LABELS,
    RunEventType,
    RunProgressStage,
    RunEventVisibility,
)
from server.repositories.agent_runs import AgentRunRepository
from server.repositories.agent_steering import AgentSteeringRepository
from server.repositories.conversations import ConversationRepository
from server.services.agent.native_orchestrator import NativeAgentOrchestrator
from server.services.agent_runs.events import RunEventPublisher
from server.services.agent_runs.render_completion import (
    RenderAcknowledgementError,
    RenderCompletionService,
)
from server.services.geospatial.providers.base import ProviderAuthError, ProviderError
from server.services.llm.errors import LLMConfigurationError

LOGGER = logging.getLogger(__name__)

ContextEvent = tuple[RunEventType, dict[str, Any], RunEventVisibility]


###############################################################################
class AgentRunOrchestrator:
    # -------------------------------------------------------------------------
    def __init__(
        self,
        *,
        agent_orchestrator: NativeAgentOrchestrator,
        run_repository: AgentRunRepository,
        event_publisher: RunEventPublisher,
        conversation_repository: ConversationRepository,
        steering_repository: AgentSteeringRepository | None = None,
        render_completion_service: RenderCompletionService | None = None,
        defer_map_completion: bool = False,
    ) -> None:
        self.agent_orchestrator = agent_orchestrator
        self.run_repository = run_repository
        self.event_publisher = event_publisher
        self.conversation_repository = conversation_repository
        self.steering_repository = steering_repository
        self.render_completion_service = render_completion_service
        self.defer_map_completion = defer_map_completion

    # -------------------------------------------------------------------------
    async def execute_run(self, run_id: str) -> None:
        """Run the current version of a run until it ends, waits or is replaced."""

        snapshot = await run_blocking(self.run_repository.get_run, run_id)
        if snapshot is None:
            return
        if snapshot.cancel_requested_at is not None:
            await self._publish_cancelled(snapshot)
            return
        version = snapshot.active_run_version
        checkpoint = await run_blocking(self._latest_checkpoint, run_id, version)
        snapshot, transitioned = await run_blocking(
            self.run_repository.mark_started_if_current, run_id, version
        )
        if not transitioned:
            await self._follow_winning_change(snapshot, version)
            return
        await self._publish_started(snapshot)
        response = await self._run_agent(snapshot, checkpoint)
        if response is None:
            return

        latest = await run_blocking(self.run_repository.get_run, run_id) or snapshot
        if latest.cancel_requested_at is not None:
            await self._publish_cancelled(latest)
            return
        if latest.active_run_version != version:
            await self._publish(
                latest,
                RunEventType.ERROR,
                {
                    "code": "stale_result_discarded",
                    "message": "Discarded stale agent result after steering update.",
                    "observed_version": version,
                    "current_version": latest.active_run_version,
                },
                visibility=RunEventVisibility.INTERNAL,
            )
            await self.execute_run(run_id)
            return

        map_session = self._map_candidate(response)
        if map_session is not None and self.render_completion_service is not None:
            unrenderable = self._unrenderable_map_response(
                self.render_completion_service, response, map_session
            )
            if unrenderable is None:
                await self._suspend_for_render(
                    self.render_completion_service, latest, response, map_session
                )
                return
            response = unrenderable
        await self._finish_run(latest, response)

    # -------------------------------------------------------------------------
    async def _follow_winning_change(
        self, current: AgentRunSnapshot, version: int
    ) -> None:
        """Honour the cancellation or steering that won over this run version."""

        if current.cancel_requested_at is not None:
            await self._publish_cancelled(current)
        elif current.active_run_version != version:
            await self.execute_run(current.run_id)

    # -------------------------------------------------------------------------
    async def _publish_started(self, snapshot: AgentRunSnapshot) -> None:
        LOGGER.info(
            "agent_run event=started run_id=%s version=%s",
            snapshot.run_id,
            snapshot.active_run_version,
        )
        await self._publish_progress(snapshot, RunProgressStage.UNDERSTANDING_REQUEST)
        await self._publish_trace(
            snapshot,
            "run_started",
            0,
            {
                "objective": snapshot.original_request,
                "request_length": len(snapshot.aggregated_request),
            },
        )

    # -------------------------------------------------------------------------
    async def _run_agent(
        self, snapshot: AgentRunSnapshot, checkpoint: dict[str, Any] | None
    ) -> ChatTurnResponse | None:
        """Execute the agent turn; a failure is recorded and answered with None."""

        # The agent reports progress synchronously; the queue lets an async
        # publisher persist those events in order.
        context_events: asyncio.Queue[ContextEvent] = asyncio.Queue()
        context_event_task = asyncio.create_task(
            self._publish_context_events(snapshot, context_events)
        )
        try:
            return await self.agent_orchestrator.run_turn(
                ChatTurnRequest(
                    message=self._request_message(snapshot),
                    datetime=snapshot.created_at.isoformat(),
                    timezone=snapshot.request_timezone,
                    request_id=snapshot.run_id,
                    title=snapshot.original_request[:120],
                    conversation_id=snapshot.conversation_id,
                ),
                progress_callback=partial(_queue_progress, context_events),
                trace_callback=partial(self._forward_agent_trace, snapshot),
                defer_map_commit=True,
                agent_run_id=snapshot.run_id,
                agent_run_version=snapshot.active_run_version,
                checkpoint=checkpoint,
                checkpoint_callback=partial(self._persist_checkpoint, snapshot),
                run_state_check=partial(self._control_status, snapshot),
            )
        except Exception as exc:
            await self._fail_agent_execution(snapshot, exc)
            return None
        finally:
            await context_events.join()
            context_event_task.cancel()
            with suppress(asyncio.CancelledError):
                await context_event_task

    # -------------------------------------------------------------------------
    async def _publish_context_events(
        self, snapshot: AgentRunSnapshot, context_events: asyncio.Queue[ContextEvent]
    ) -> None:
        while True:
            event_type, payload, visibility = await context_events.get()
            try:
                await self._publish(
                    snapshot, event_type, payload, visibility=visibility
                )
            except Exception as exc:
                # Context telemetry must not turn a valid agent result into
                # a failed run when the event sink is unavailable.
                log_unexpected_failure(
                    LOGGER,
                    exc,
                    stage="context_event_persistence",
                    level=logging.WARNING,
                    run_id=snapshot.run_id,
                    event_type=event_type.value,
                )
            finally:
                context_events.task_done()

    # -------------------------------------------------------------------------
    async def _forward_agent_trace(
        self, snapshot: AgentRunSnapshot, trace: AgentTraceEvent
    ) -> None:
        """Persist the redacted trace and publish concise tool progress."""

        if self._control_status(snapshot) is not None:
            return
        await self._publish_trace_event(snapshot, trace)
        if trace.kind not in {"tool_selected", "tool_result"}:
            return
        completed = trace.kind == "tool_result"
        await self._publish(
            snapshot,
            RunEventType.TOOL_COMPLETED if completed else RunEventType.TOOL_STARTED,
            self._tool_progress_payload(trace, completed=completed),
        )

    # -------------------------------------------------------------------------
    async def _persist_checkpoint(
        self, snapshot: AgentRunSnapshot, state: NativeRunState
    ) -> None:
        """Persist each safe native boundary in the internal run log."""

        if self._control_status(snapshot) is not None:
            return
        run_state = state.checkpoint()
        await self._publish_trace(
            snapshot,
            "checkpoint",
            max(1, state.transitions),
            AgentCheckpoint(
                run_id=snapshot.run_id,
                conversation_id=snapshot.conversation_id,
                run_version=snapshot.active_run_version,
                conversation_state={},
                run_state=run_state,
                state_hash=await run_blocking(_hash_json, run_state),
                completed_call_fingerprints=list(state.successful_fingerprints)[-32:],
                completion_reason=state.termination_reason,
            ).model_dump(mode="json"),
        )

    # -------------------------------------------------------------------------
    async def _fail_agent_execution(
        self, snapshot: AgentRunSnapshot, exc: Exception
    ) -> None:
        latest = self.run_repository.get_run(snapshot.run_id) or snapshot
        if latest.cancel_requested_at is not None:
            await self._publish_cancelled(latest)
            return
        log_unexpected_failure(
            LOGGER,
            exc,
            stage="agent_execution",
            run_id=snapshot.run_id,
            run_version=snapshot.active_run_version,
        )
        safe_message = self._safe_failure_message(exc)
        failure_code = (
            "agent_configuration_failed"
            if isinstance(exc, LLMConfigurationError)
            else "agent_execution_failed"
        )
        failed, transitioned = self.run_repository.mark_failed_if_current(
            snapshot.run_id, snapshot.active_run_version, failure_code, safe_message
        )
        if not transitioned:
            await self._follow_winning_change(failed, snapshot.active_run_version)
            return
        await self._publish(
            failed,
            RunEventType.ERROR,
            {"code": failure_code, "message": safe_message},
        )
        await self._publish_trace(
            failed,
            "completion",
            1,
            {
                "completion_reason": "required_task_failed",
                "error_type": type(exc).__name__,
            },
        )

    # -------------------------------------------------------------------------
    def _map_candidate(self, response: ChatTurnResponse) -> MapSession | None:
        """Return the map a browser must confirm before the run can complete."""

        if (
            self.defer_map_completion
            and response.operation.kind == "map_session"
            and response.operation.status in {"success", "partial", "pending"}
        ):
            return response.map_session
        return None

    # -------------------------------------------------------------------------
    @staticmethod
    def _unrenderable_map_response(
        render_service: RenderCompletionService,
        response: ChatTurnResponse,
        map_session: MapSession,
    ) -> ChatTurnResponse | None:
        """Return the mapless answer when no browser can confirm this map."""

        if render_service.has_blocking_data_failure(map_session):
            return response.model_copy(
                update={
                    "map_session": None,
                    "operation": response.operation.model_copy(
                        update={
                            "status": "failed",
                            "message": (
                                "The requested map data was unavailable; the previous "
                                "map remains available."
                            ),
                        }
                    ),
                }
            )
        if render_service.requires_browser_ack(map_session):
            return None
        # Metadata-only products (for example point-sampled weather) are valid
        # data responses but have no browser-visible layer to acknowledge. Keep
        # their explanatory response and finalize it through the ordinary path
        # instead of leaving the run pending forever with an impossible render
        # requirement.
        return response.model_copy(
            update={
                "map_session": None,
                "operation": response.operation.model_copy(
                    update={
                        "status": "partial",
                        "message": (
                            response.operation.message
                            + " The requested product is metadata-only, so no area overlay was created."
                        ),
                    }
                ),
                "conversation_state": (
                    response.conversation_state.model_copy(
                        update={"committed_map_session": None}
                    )
                    if response.conversation_state is not None
                    else None
                ),
            }
        )

    # -------------------------------------------------------------------------
    async def _suspend_for_render(
        self,
        render_service: RenderCompletionService,
        snapshot: AgentRunSnapshot,
        response: ChatTurnResponse,
        map_session: MapSession,
    ) -> None:
        """Store the map candidate and wait for the browser to confirm it."""

        try:
            presentation, prepared = await run_blocking(
                render_service.prepare,
                run_id=snapshot.run_id,
                run_version=snapshot.active_run_version,
                response_payload=response.model_dump(mode="json"),
            )
        except (RenderAcknowledgementError, ValueError) as exc:
            failed, transitioned = self.run_repository.mark_failed_if_current(
                snapshot.run_id,
                snapshot.active_run_version,
                "map_preparation_failed",
                str(exc),
                presentation_status="failed",
            )
            if transitioned:
                await self._publish_progress(failed, RunProgressStage.FAILED)
                await self._publish(
                    failed,
                    RunEventType.ERROR,
                    {
                        "code": "map_preparation_failed",
                        "message": "The requested map could not be prepared for rendering.",
                    },
                )
            return
        if not prepared:
            # A cancellation or version change won the compare-and-swap; never
            # let the normal completion path promote this stale candidate.
            return
        render_service.schedule_render_deadline(
            conversation_id=snapshot.conversation_id,
            run_id=snapshot.run_id,
            run_version=snapshot.active_run_version,
            timeout_seconds=float(presentation["render_ack_timeout_seconds"]),
        )
        message = "Data prepared; the map is loading."
        operation = response.operation.model_copy(
            update={"status": "pending", "message": message}
        )
        await self._publish_response(
            snapshot,
            response.model_copy(
                update={"assistant_message": message, "operation": operation}
            ),
        )
        awaiting = (
            await run_blocking(self.run_repository.get_run, snapshot.run_id) or snapshot
        )
        await self._publish_progress(awaiting, RunProgressStage.AWAITING_RENDER)
        await self._publish(
            awaiting,
            RunEventType.MAP_PREPARED,
            {
                "presentation": presentation,
                "map_session": map_session.model_dump(mode="json"),
                "operation": operation.model_dump(mode="json"),
            },
        )
        await self._publish_trace(
            awaiting,
            "run_suspended",
            3,
            {
                "reason": "awaiting_render",
                "map_session_id": map_session.session_id,
                "collection_revision": map_session.overlay_collection.revision,
                "render_attempts": int(presentation.get("render_attempts") or 0),
            },
        )

    # -------------------------------------------------------------------------
    async def _finish_run(
        self, snapshot: AgentRunSnapshot, response: ChatTurnResponse
    ) -> None:
        """Publish the answer, then record the run as clarified, failed or complete."""

        run_id, version = snapshot.run_id, snapshot.active_run_version
        await self._publish_answer_checkpoint(snapshot, response)
        await self._publish_response(snapshot, response)
        operation = response.operation
        clarification = operation.kind == "clarification"
        failed = not clarification and self._response_failed(response)
        if failed:
            current, transitioned = self.run_repository.mark_failed_if_current(
                run_id,
                version,
                "agent_operation_failed",
                operation.message,
                presentation_status=(
                    response.presentation_status
                    if response.presentation_status in {"failed", "render_timeout"}
                    else None
                ),
            )
        else:
            current, transitioned = await run_blocking(
                self.run_repository.mark_completed_if_current,
                run_id,
                version,
                presentation_status=(
                    response.presentation_status
                    if not clarification
                    and response.presentation_status
                    in {"ready", "failed", "render_timeout"}
                    else None
                ),
            )
        if not transitioned:
            await self._follow_winning_change(current, version)
            return
        answer = self._response_payload(response)
        if clarification:
            await self._publish_progress(
                current, RunProgressStage.WAITING_FOR_CLARIFICATION
            )
            await self._publish(current, RunEventType.CLARIFICATION_NEEDED, answer)
            return
        if failed:
            await self._publish_progress(current, RunProgressStage.FAILED)
            await self._publish(
                current,
                RunEventType.ERROR,
                {
                    "code": "agent_operation_failed",
                    "message": operation.message,
                    **answer,
                },
            )
            return
        await self._publish_progress(current, RunProgressStage.COMPLETED)
        await self._publish(
            current, RunEventType.COMPLETED, {"state": current.state.value, **answer}
        )
        await self._publish_trace(
            current,
            "completion",
            2,
            {
                "completion_reason": "completed",
                "operation_status": operation.status,
                "model_calls": self._model_call_count(response),
                "tool_calls": len((response.tool_payload or {}).get("tool_calls", [])),
            },
        )

    # -------------------------------------------------------------------------
    async def _publish_answer_checkpoint(
        self, snapshot: AgentRunSnapshot, response: ChatTurnResponse
    ) -> None:
        conversation_state = (
            response.conversation_state.model_dump(mode="json")
            if response.conversation_state is not None
            else {}
        )
        run_state = (
            response.execution_trace.get("checkpoint")
            if isinstance(response.execution_trace, dict)
            else None
        )
        await self._publish_trace(
            snapshot,
            "checkpoint",
            1,
            AgentCheckpoint(
                run_id=snapshot.run_id,
                conversation_id=snapshot.conversation_id,
                run_version=snapshot.active_run_version,
                conversation_state=conversation_state,
                run_state=run_state if is_json_object(run_state) else None,
                state_hash=_hash_json(conversation_state),
                completion_reason=(
                    "clarification_required"
                    if response.operation.kind == "clarification"
                    else None
                ),
            ).model_dump(mode="json"),
        )

    # -------------------------------------------------------------------------
    async def _publish_response(
        self, snapshot: AgentRunSnapshot, response: ChatTurnResponse
    ) -> None:
        await self._publish_progress(snapshot, RunProgressStage.DRAFTING_ANSWER)
        await self._publish(
            snapshot,
            RunEventType.ASSISTANT_TEXT_COMPLETED,
            {
                "content": response.assistant_message,
                "operation": response.operation.model_dump(mode="json"),
            },
        )
        await self._publish_trace(
            snapshot,
            "stage",
            3,
            {
                "stage": "frontend_delivery",
                "status": "completed",
                "request_id": response.request_id,
            },
        )

    # -------------------------------------------------------------------------
    @staticmethod
    def _response_payload(response: ChatTurnResponse) -> dict[str, Any]:
        """Return the canonical native response shape for run events."""

        payload = response.model_dump(mode="json", exclude_none=True)
        payload["content"] = response.assistant_message
        return payload

    # -------------------------------------------------------------------------
    @staticmethod
    def _tool_progress_payload(
        trace: AgentTraceEvent,
        *,
        completed: bool,
    ) -> dict[str, Any]:
        """Build the user-visible, non-sensitive projection of a tool trace."""

        raw = trace.payload
        evidence_refs = raw.get("evidence_refs")
        safe_refs = (
            [str(item) for item in cast(list[Any], evidence_refs) if str(item).strip()][
                :16
            ]
            if isinstance(evidence_refs, list)
            else []
        )
        status = str(raw.get("status") or ("success" if completed else "running"))
        payload: dict[str, Any] = {
            "call_id": trace.call_id or "",
            "tool_name": trace.tool_name or "",
            "task_id": trace.task_id,
            "iteration": trace.iteration,
            "label": _tool_label(trace.tool_name),
            "status": status if completed else "running",
            "started_at": trace.timestamp.isoformat(),
        }
        if completed:
            payload.update(
                {
                    "summary": str(raw.get("summary") or "")[:1_000],
                    "duration_ms": raw.get("duration_ms"),
                    "evidence_refs": safe_refs,
                    "error": raw.get("error"),
                    "recovery": raw.get("recovery"),
                    "completed_at": trace.timestamp.isoformat(),
                }
            )
        return payload

    # -------------------------------------------------------------------------
    async def _publish(
        self,
        snapshot: AgentRunSnapshot,
        event_type: RunEventType,
        payload: dict[str, Any],
        *,
        visibility: RunEventVisibility = RunEventVisibility.USER,
    ) -> None:
        await self.event_publisher.publish(
            conversation_id=snapshot.conversation_id,
            run_id=snapshot.run_id,
            run_version=snapshot.active_run_version,
            type=event_type,
            visibility=visibility,
            payload=payload,
        )

    # -------------------------------------------------------------------------
    async def _publish_progress(
        self, snapshot: AgentRunSnapshot, stage: RunProgressStage
    ) -> None:
        await self._publish(
            snapshot,
            RunEventType.PROGRESS,
            {"stage": stage.value, "label": RUN_PROGRESS_LABELS[stage]},
        )

    # -------------------------------------------------------------------------
    async def _publish_cancelled(self, snapshot: AgentRunSnapshot) -> None:
        cancelled, transitioned = self.run_repository.request_cancel_once(
            snapshot.run_id
        )
        if not transitioned:
            return
        await self._publish_progress(cancelled, RunProgressStage.CANCELLED)
        await self._publish(
            cancelled, RunEventType.CANCELLED, {"state": cancelled.state.value}
        )

    # -------------------------------------------------------------------------
    async def _publish_trace(
        self,
        snapshot: AgentRunSnapshot,
        kind: TraceKind,
        sequence: int,
        payload: dict[str, Any],
    ) -> None:
        await self._publish_trace_event(
            snapshot,
            AgentTraceEvent(
                kind=kind,
                run_id=snapshot.run_id,
                run_version=snapshot.active_run_version,
                sequence=sequence,
                payload=payload,
            ),
        )

    # -------------------------------------------------------------------------
    async def _publish_trace_event(
        self, snapshot: AgentRunSnapshot, trace: AgentTraceEvent
    ) -> None:
        """Persist one operational event in the canonical run event log."""

        await self._publish(
            snapshot,
            (
                RunEventType.CHECKPOINT
                if trace.kind == "checkpoint"
                else RunEventType.TRACE
            ),
            trace.model_dump(mode="json"),
            visibility=RunEventVisibility.INTERNAL,
        )

    # -------------------------------------------------------------------------
    def _control_status(self, snapshot: AgentRunSnapshot) -> str | None:
        """Return why this run version may no longer execute, or ``None``."""

        control = self.run_repository.get_run_control(snapshot.run_id)
        if control is None or control.cancel_requested_at is not None:
            return "cancelled"
        if control.active_run_version != snapshot.active_run_version:
            return "superseded"
        return None

    # -------------------------------------------------------------------------
    def _latest_checkpoint(
        self, run_id: str, run_version: int
    ) -> dict[str, Any] | None:
        value = self.event_publisher.event_repository.get_latest_checkpoint_state(
            run_id, run_version=run_version
        )
        return value if is_json_object(value) else None

    # -------------------------------------------------------------------------
    @staticmethod
    def _model_call_count(response: ChatTurnResponse) -> int:
        payload = response.tool_payload or {}
        iterations = payload.get("iterations")
        return int(iterations) if isinstance(iterations, int) else 1

    # -------------------------------------------------------------------------
    @staticmethod
    def _safe_failure_message(exc: Exception) -> str:
        if isinstance(exc, ProviderAuthError):
            return "The map data provider requires valid credentials. Configure them in Settings under Geospatial Access."
        if isinstance(exc, ProviderError):
            return "The map data provider could not complete this request. Try again later."
        text = str(exc).strip().lower()
        if isinstance(exc, LLMConfigurationError) and text.startswith(
            "no agent model is selected."
        ):
            return "Select an agent model in Settings before sending a message."
        if "credential" in text or "api key" in text or "authentication" in text:
            return "The configured agent provider is not ready. Open Settings and configure its credential."
        if isinstance(exc, LLMConfigurationError):
            return "Review the selected agent model and provider in Settings."
        if "timeout" in text:
            return "The configured agent provider timed out before the request could be completed."
        return "The agent could not complete this request."

    # -------------------------------------------------------------------------
    @staticmethod
    def _response_failed(response: ChatTurnResponse) -> bool:
        return (
            response.operation.status == "failed" or response.operation.kind == "error"
        )

    # -------------------------------------------------------------------------
    def _request_message(self, snapshot: AgentRunSnapshot) -> str:
        """Use a structured delta on rerun only after it was durably applied."""

        if self.steering_repository is None:
            return snapshot.aggregated_request
        messages = self.steering_repository.list_steering_messages(snapshot.run_id)
        latest = messages[-1] if messages else None
        if latest is not None and latest.state_delta_applied:
            return latest.content
        return snapshot.aggregated_request


###############################################################################
def _queue_progress(
    context_events: asyncio.Queue[ContextEvent], event: str, payload: dict[str, Any]
) -> None:
    if event == "context_usage":
        context_events.put_nowait(
            (RunEventType.CONTEXT_USAGE, dict(payload), RunEventVisibility.USER)
        )
    elif event == "stage":
        context_events.put_nowait(
            (
                RunEventType.TRACE,
                {"kind": "stage", **payload},
                RunEventVisibility.INTERNAL,
            )
        )


###############################################################################
def _hash_json(value: dict[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode(
            "utf-8"
        )
    ).hexdigest()


###############################################################################
def _tool_label(tool_name: str | None) -> str:
    normalized = " ".join(str(tool_name or "tool").replace("_", " ").split())
    return normalized[:1].upper() + normalized[1:]
