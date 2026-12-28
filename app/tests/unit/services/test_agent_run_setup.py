from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, cast

import pytest

from server.services.geospatial.providers.base import ProviderAuthError
from tests.conftest import run_async_in_thread
from server.domain.agent.decision import ResolvedLocation
from server.contracts.runs import AgentRunSnapshot, AgentRunState
from server.contracts.chat import (
    ChatOperationResult,
    ChatTurnResponse,
    ContextUsageResponse,
)
from server.contracts.geospatial import (
    MapSession,
    OverlayCollectionState,
    ViewportPolicy,
)
from server.contracts.events import RunEventType
from server.domain.agent.trace import AgentTraceEvent
from server.repositories.agent_runs import AgentRunControl
from server.services.agent_runs.orchestrator import AgentRunOrchestrator
from server.domain.agent.presentation_contract import (
    FINE_PLACE_FRAME_DEGREES,
    MAX_FINE_VIEW_SPAN_DEGREES,
    ContractTarget,
    PresentationContract,
)
from server.services.geospatial.map_session_builder import (
    _geojson_render_data,
    _viewport_for_location,
)

# --- test_agent_run_orchestrator.py ---


###############################################################################
class _FakeAgentOrchestrator:
    # -------------------------------------------------------------------------
    def __init__(self, response: ChatTurnResponse) -> None:
        self.response = response

    # -------------------------------------------------------------------------
    async def run_turn(self, payload, progress_callback=None, **_kwargs):  # noqa: ANN001
        _ = payload
        if progress_callback is not None and self.response.context_usage is not None:
            progress_callback(
                "context_usage",
                {
                    "request_id": self.response.request_id,
                    "conversation_id": self.response.conversation_id,
                    "phase": "native_loop",
                    "context_usage": self.response.context_usage.model_dump(
                        mode="json"
                    ),
                },
            )
        return self.response


###############################################################################
class _FakeRunRepository:
    # -------------------------------------------------------------------------
    def __init__(self, snapshot: AgentRunSnapshot) -> None:
        self.snapshot = snapshot
        self.completed = False
        self.failed: tuple[str, str] | None = None
        self.prepared: dict[str, object] | None = None

    # -------------------------------------------------------------------------
    def _lost(self, expected_run_version: int) -> bool:
        """Mirror the repository's compare-and-swap on version and cancellation."""

        return (
            expected_run_version != self.snapshot.active_run_version
            or self.snapshot.cancel_requested_at is not None
        )

    # -------------------------------------------------------------------------
    def change(self, **update: object) -> None:
        self.snapshot = self.snapshot.model_copy(update=update)

    # -------------------------------------------------------------------------
    def get_run(self, run_id: str) -> AgentRunSnapshot | None:
        return self.snapshot if run_id == self.snapshot.run_id else None

    # -------------------------------------------------------------------------
    def get_run_control(self, run_id: str) -> AgentRunControl | None:
        if run_id != self.snapshot.run_id:
            return None
        return AgentRunControl(
            run_id=run_id,
            active_run_version=self.snapshot.active_run_version,
            state=self.snapshot.state,
            cancel_requested_at=self.snapshot.cancel_requested_at,
        )

    # -------------------------------------------------------------------------
    def mark_started_if_current(
        self, run_id: str, expected_run_version: int
    ) -> tuple[AgentRunSnapshot, bool]:
        assert expected_run_version == self.snapshot.active_run_version
        assert run_id == self.snapshot.run_id
        self.snapshot = self.snapshot.model_copy(
            update={"state": AgentRunState.RUNNING}
        )
        return self.snapshot, True

    # -------------------------------------------------------------------------
    def mark_completed_if_current(
        self, run_id: str, expected_run_version: int, **_kwargs
    ) -> tuple[AgentRunSnapshot, bool]:
        assert run_id == self.snapshot.run_id
        if self._lost(expected_run_version):
            return self.snapshot, False
        self.completed = True
        self.snapshot = self.snapshot.model_copy(
            update={"state": AgentRunState.COMPLETED}
        )
        return self.snapshot, True

    # -------------------------------------------------------------------------
    def prepare_render(
        self,
        run_id: str,
        expected_run_version: int,
        presentation: dict[str, object],
    ) -> tuple[AgentRunSnapshot, bool]:
        assert run_id == self.snapshot.run_id
        if self._lost(expected_run_version):
            return self.snapshot, False
        self.prepared = presentation
        self.snapshot = self.snapshot.model_copy(
            update={
                "state": AgentRunState.AWAITING_RENDER,
                "presentation_status": "pending",
                "presentation": presentation,
            }
        )
        return self.snapshot, True

    # -------------------------------------------------------------------------
    def mark_failed_if_current(
        self,
        run_id: str,
        expected_run_version: int,
        code: str,
        message: str,
        **_kwargs,
    ) -> tuple[AgentRunSnapshot, bool]:
        assert run_id == self.snapshot.run_id
        if self._lost(expected_run_version):
            return self.snapshot, False
        self.failed = (code, message)
        self.snapshot = self.snapshot.model_copy(
            update={
                "state": AgentRunState.FAILED,
                "error_code": code,
                "error_message": message,
            }
        )
        return self.snapshot, True

    # -------------------------------------------------------------------------
    def request_cancel_once(self, run_id: str) -> tuple[AgentRunSnapshot, bool]:
        assert run_id == self.snapshot.run_id
        self.snapshot = self.snapshot.model_copy(
            update={"state": AgentRunState.CANCELLED}
        )
        return self.snapshot, True


###############################################################################
class _FakeEventRepository:
    # -------------------------------------------------------------------------
    @staticmethod
    def get_latest_checkpoint_state(
        _run_id: str, *, run_version: int
    ) -> dict[str, object] | None:
        return None


###############################################################################
class _FakeEventPublisher:
    # -------------------------------------------------------------------------
    def __init__(self) -> None:
        self.events: list[dict[str, object]] = []
        self.event_repository = _FakeEventRepository()

    # -------------------------------------------------------------------------
    async def publish(self, **kwargs):  # noqa: ANN003
        self.events.append(kwargs)


###############################################################################
class _FakeRenderCompletionService:
    # -------------------------------------------------------------------------
    def __init__(self, run_repository: _FakeRunRepository) -> None:
        self.run_repository = run_repository

    # -------------------------------------------------------------------------
    @staticmethod
    def has_blocking_data_failure(_map_session: MapSession) -> bool:
        return False

    # -------------------------------------------------------------------------
    @staticmethod
    def requires_browser_ack(_map_session: MapSession) -> bool:
        return True

    # -------------------------------------------------------------------------
    @staticmethod
    def schedule_render_deadline(**_kwargs: object) -> None:
        return None

    # -------------------------------------------------------------------------
    def prepare(
        self,
        *,
        run_id: str,
        run_version: int,
        response_payload: dict[str, object],
    ) -> tuple[dict[str, object], bool]:
        map_session = response_payload["map_session"]
        assert isinstance(map_session, dict)
        presentation = {
            "status": "pending",
            "render_ack_timeout_seconds": 90.0,
            "map_session_id": map_session["session_id"],
            "collection_revision": map_session["overlay_collection"]["revision"],
            "run_id": run_id,
            "run_version": run_version,
        }
        _snapshot, transitioned = self.run_repository.prepare_render(
            run_id,
            run_version,
            presentation,
        )
        return presentation, transitioned


###############################################################################
def _snapshot() -> AgentRunSnapshot:
    return AgentRunSnapshot(
        conversation_id="conv_1",
        run_id="run_1",
        original_request="Map Rome",
        aggregated_request="Map Rome",
        active_run_version=1,
        state=AgentRunState.PENDING,
        created_at=datetime.now(UTC),
    )


###############################################################################
def _failed_response() -> ChatTurnResponse:
    return ChatTurnResponse(
        request_id="run_1",
        conversation_id="conv_1",
        assistant_message="The configured agent provider is unavailable.",
        operation=ChatOperationResult(
            kind="error",
            status="failed",
            message="Configured native agent model is unavailable.",
        ),
        context_usage=ContextUsageResponse(
            estimated_input_tokens=321,
            selected_context_window=None,
            model_context_limit=None,
            usage_percent=None,
            provider="opencode-go",
            model="deepseek-v4-flash",
        ),
    )


###############################################################################
def _pending_map_response() -> ChatTurnResponse:
    map_session = MapSession(
        session_id="map_1",
        resolved_location=ResolvedLocation(
            label="Rome",
            latitude=41.9028,
            longitude=12.4964,
        ),
        basemap_id="osm_default",
        viewport=ViewportPolicy(
            center_latitude=41.9028,
            center_longitude=12.4964,
        ),
        center={"latitude": 41.9028, "longitude": 12.4964},
        overlay_collection=OverlayCollectionState(revision=0),
    )
    return ChatTurnResponse(
        request_id="run_1",
        conversation_id="conv_1",
        assistant_message="The map candidate is awaiting render acknowledgment.",
        operation=ChatOperationResult(
            kind="map_session",
            status="pending",
            message="The map candidate is awaiting render acknowledgment.",
        ),
        map_session=map_session,
        presentation_status="prepared",
    )


###############################################################################
def test_execute_run_marks_failed_operation_as_failed_run() -> None:
    repository = _FakeRunRepository(_snapshot())
    publisher = _FakeEventPublisher()
    orchestrator = AgentRunOrchestrator(
        agent_orchestrator=_FakeAgentOrchestrator(_failed_response()),  # type: ignore[arg-type]
        run_repository=repository,  # type: ignore[arg-type]
        event_publisher=publisher,  # type: ignore[arg-type]
        conversation_repository=object(),  # type: ignore[arg-type]
    )

    run_async_in_thread(orchestrator.execute_run("run_1"))

    assert repository.completed is False
    assert repository.failed == (
        "agent_operation_failed",
        "Configured native agent model is unavailable.",
    )
    event_types = [event["type"] for event in publisher.events]
    assert RunEventType.ERROR in event_types
    assert RunEventType.COMPLETED not in event_types
    error_event = next(
        event for event in publisher.events if event["type"] == RunEventType.ERROR
    )
    assert error_event["payload"]["context_usage"]["estimated_input_tokens"] == 321
    assert "route" not in error_event["payload"]
    assert error_event["payload"]["presentation_status"] == "not_requested"
    assert error_event["payload"]["tool_results"] == []
    context_event = next(
        event
        for event in publisher.events
        if event["type"] == RunEventType.CONTEXT_USAGE
    )
    assert context_event["payload"]["phase"] == "native_loop"


###############################################################################
def test_execute_run_defers_pending_native_map_until_render_ack() -> None:
    repository = _FakeRunRepository(_snapshot())
    publisher = _FakeEventPublisher()
    orchestrator = AgentRunOrchestrator(
        agent_orchestrator=_FakeAgentOrchestrator(_pending_map_response()),  # type: ignore[arg-type]
        run_repository=repository,  # type: ignore[arg-type]
        event_publisher=publisher,  # type: ignore[arg-type]
        conversation_repository=object(),  # type: ignore[arg-type]
        render_completion_service=_FakeRenderCompletionService(repository),  # type: ignore[arg-type]
        defer_map_completion=True,
    )

    run_async_in_thread(orchestrator.execute_run("run_1"))

    assert repository.completed is False
    assert repository.failed is None
    assert repository.snapshot.state is AgentRunState.AWAITING_RENDER
    assert repository.snapshot.presentation_status == "pending"
    assert repository.prepared is not None
    map_prepared = next(
        event
        for event in publisher.events
        if event["type"] == RunEventType.MAP_PREPARED
    )
    assert map_prepared["payload"]["presentation"]["map_session_id"] == "map_1"
    assert not any(
        event["type"] == RunEventType.COMPLETED for event in publisher.events
    )


###############################################################################
def test_execute_run_includes_context_usage_in_clarification_event() -> None:
    response = _failed_response().model_copy(
        update={
            "assistant_message": "Which location should I use?",
            "operation": ChatOperationResult(
                kind="clarification",
                status="partial",
                message="Which location should I use?",
            ),
        }
    )
    repository = _FakeRunRepository(_snapshot())
    publisher = _FakeEventPublisher()
    orchestrator = AgentRunOrchestrator(
        agent_orchestrator=_FakeAgentOrchestrator(response),  # type: ignore[arg-type]
        run_repository=repository,  # type: ignore[arg-type]
        event_publisher=publisher,  # type: ignore[arg-type]
        conversation_repository=object(),  # type: ignore[arg-type]
    )

    run_async_in_thread(orchestrator.execute_run("run_1"))

    clarification_event = next(
        event
        for event in publisher.events
        if event["type"] == RunEventType.CLARIFICATION_NEEDED
    )
    assert (
        clarification_event["payload"]["context_usage"]["estimated_input_tokens"] == 321
    )


###############################################################################
def test_execute_run_publishes_context_samples_before_terminal_event() -> None:
    response = _failed_response().model_copy(
        update={
            "operation": ChatOperationResult(
                kind="direct_answer",
                status="success",
                message="Completed",
            )
        }
    )
    repository = _FakeRunRepository(_snapshot())
    publisher = _FakeEventPublisher()
    orchestrator = AgentRunOrchestrator(
        agent_orchestrator=_FakeAgentOrchestrator(response),  # type: ignore[arg-type]
        run_repository=repository,  # type: ignore[arg-type]
        event_publisher=publisher,  # type: ignore[arg-type]
        conversation_repository=object(),  # type: ignore[arg-type]
    )

    run_async_in_thread(orchestrator.execute_run("run_1"))

    context_index = next(
        index
        for index, event in enumerate(publisher.events)
        if event["type"] == RunEventType.CONTEXT_USAGE
    )
    terminal_index = next(
        index
        for index, event in enumerate(publisher.events)
        if event["type"] == RunEventType.COMPLETED
    )
    assert context_index < terminal_index


###############################################################################
class _ScriptedAgentOrchestrator:
    """Run one step per turn; a step may steer, cancel, trace, raise or answer."""

    # -------------------------------------------------------------------------
    def __init__(self, *steps: Callable[..., ChatTurnResponse]) -> None:
        self.steps = list(steps)
        self.versions: list[int] = []

    # -------------------------------------------------------------------------
    async def run_turn(self, _payload, **kwargs):  # noqa: ANN001, ANN003
        self.versions.append(kwargs["agent_run_version"])
        await kwargs["trace_callback"](
            AgentTraceEvent(
                kind="tool_selected",
                run_id="run_1",
                run_version=kwargs["agent_run_version"],
                sequence=1,
                payload={"tool_name": "inspect_evidence"},
            )
        )
        return self.steps.pop(0)()


###############################################################################
def _answer() -> ChatTurnResponse:
    return _failed_response().model_copy(
        update={
            "operation": ChatOperationResult(
                kind="direct_answer", status="success", message="Completed"
            )
        }
    )


###############################################################################
def _event_stream(publisher: _FakeEventPublisher) -> list[str]:
    """Name every published event in order, versioned, without its payload."""

    stream = []
    for event in publisher.events:
        payload = cast("dict[str, Any]", event["payload"])
        kind = cast(RunEventType, event["type"]).value
        detail = {
            "progress": payload.get("stage"),
            "trace": payload.get("kind"),
            "error": payload.get("code"),
        }.get(kind)
        stream.append(
            f"v{event['run_version']} {kind}" + (f":{detail}" if detail else "")
        )
    return stream


###############################################################################
def _execute(
    repository: _FakeRunRepository,
    agent: _ScriptedAgentOrchestrator,
    render_service: _FakeRenderCompletionService | None = None,
) -> _FakeEventPublisher:
    publisher = _FakeEventPublisher()
    orchestrator = AgentRunOrchestrator(
        agent_orchestrator=agent,  # type: ignore[arg-type]
        run_repository=repository,  # type: ignore[arg-type]
        event_publisher=publisher,  # type: ignore[arg-type]
        conversation_repository=object(),  # type: ignore[arg-type]
        render_completion_service=render_service,  # type: ignore[arg-type]
        defer_map_completion=render_service is not None,
    )
    run_async_in_thread(orchestrator.execute_run("run_1"))
    return publisher


def _started(version: int = 1) -> list[str]:
    return [
        f"v{version} progress:understanding_request",
        f"v{version} trace:run_started",
        f"v{version} trace:tool_selected",
        f"v{version} tool_started",
    ]


###############################################################################
def _completed(version: int = 1) -> list[str]:
    return [
        f"v{version} checkpoint",
        f"v{version} progress:drafting_answer",
        f"v{version} assistant_text_completed",
        f"v{version} trace:stage",
        f"v{version} progress:completed",
        f"v{version} completed",
        f"v{version} trace:completion",
    ]


###############################################################################
def test_execute_run_publishes_the_terminal_events_of_an_answer_in_order() -> None:
    repository = _FakeRunRepository(_snapshot())

    publisher = _execute(repository, _ScriptedAgentOrchestrator(_answer))

    assert repository.snapshot.state is AgentRunState.COMPLETED
    assert _event_stream(publisher) == [*_started(), *_completed()]


###############################################################################
def test_a_run_steered_while_it_executes_reruns_on_the_new_version() -> None:
    repository = _FakeRunRepository(_snapshot())

    def steered() -> ChatTurnResponse:
        repository.change(active_run_version=2)
        return _answer()

    agent = _ScriptedAgentOrchestrator(steered, _answer)
    publisher = _execute(repository, agent)

    assert agent.versions == [1, 2]
    assert repository.snapshot.state is AgentRunState.COMPLETED
    assert _event_stream(publisher) == [
        *_started(),
        "v2 error:stale_result_discarded",
        *_started(2),
        *_completed(2),
    ]


###############################################################################
def test_a_run_steered_before_its_failure_is_recorded_reruns() -> None:
    repository = _FakeRunRepository(_snapshot())

    def steered_then_failed() -> ChatTurnResponse:
        repository.change(active_run_version=2)
        raise RuntimeError("superseded")

    agent = _ScriptedAgentOrchestrator(steered_then_failed, _answer)
    publisher = _execute(repository, agent)

    assert agent.versions == [1, 2]
    assert repository.failed is None
    assert "v1 error:agent_execution_failed" not in _event_stream(publisher)
    assert repository.snapshot.state is AgentRunState.COMPLETED


###############################################################################
@pytest.mark.parametrize("fails", [False, True])
def test_a_run_cancelled_while_it_executes_publishes_only_the_cancellation(
    fails: bool,
) -> None:
    repository = _FakeRunRepository(_snapshot())

    def cancelled() -> ChatTurnResponse:
        repository.change(cancel_requested_at=datetime.now(UTC))
        if fails:
            raise RuntimeError("stopped")
        return _answer()

    publisher = _execute(repository, _ScriptedAgentOrchestrator(cancelled))

    assert repository.snapshot.state is AgentRunState.CANCELLED
    assert _event_stream(publisher) == [
        *_started(),
        "v1 progress:cancelled",
        "v1 cancelled",
    ]


###############################################################################
def test_an_unexpected_agent_failure_hides_its_cause_from_the_user() -> None:
    repository = _FakeRunRepository(_snapshot())

    def failed() -> ChatTurnResponse:
        raise RuntimeError("secret internals")

    publisher = _execute(repository, _ScriptedAgentOrchestrator(failed))

    assert repository.failed is not None
    assert repository.failed[0] == "agent_execution_failed"
    assert "secret internals" not in repr(publisher.events)
    assert _event_stream(publisher) == [
        *_started(),
        "v1 error:agent_execution_failed",
        "v1 trace:completion",
    ]


###############################################################################
def test_a_prepared_map_suspends_the_run_with_ordered_events() -> None:
    repository = _FakeRunRepository(_snapshot())

    publisher = _execute(
        repository,
        _ScriptedAgentOrchestrator(_pending_map_response),
        _FakeRenderCompletionService(repository),
    )

    answer = next(
        cast("dict[str, Any]", event["payload"])
        for event in publisher.events
        if event["type"] is RunEventType.ASSISTANT_TEXT_COMPLETED
    )
    assert answer["content"] == "Data prepared; the map is loading."
    assert _event_stream(publisher) == [
        *_started(),
        "v1 progress:drafting_answer",
        "v1 assistant_text_completed",
        "v1 trace:stage",
        "v1 progress:awaiting_render",
        "v1 map_prepared",
        "v1 trace:run_suspended",
    ]


###############################################################################
def test_a_map_whose_data_failed_ends_as_a_failed_run_without_a_candidate() -> None:
    repository = _FakeRunRepository(_snapshot())
    service = _FakeRenderCompletionService(repository)
    service.has_blocking_data_failure = lambda _map: True  # type: ignore[method-assign]

    _execute(repository, _ScriptedAgentOrchestrator(_pending_map_response), service)

    assert repository.prepared is None
    assert repository.failed == (
        "agent_operation_failed",
        "The requested map data was unavailable; the previous map remains available.",
    )


###############################################################################
def test_a_metadata_only_map_completes_without_waiting_for_a_browser() -> None:
    repository = _FakeRunRepository(_snapshot())
    service = _FakeRenderCompletionService(repository)
    service.requires_browser_ack = lambda _map: False  # type: ignore[method-assign]

    publisher = _execute(
        repository, _ScriptedAgentOrchestrator(_pending_map_response), service
    )

    assert repository.prepared is None
    assert repository.snapshot.state is AgentRunState.COMPLETED
    completed = cast("dict[str, Any]", publisher.events[-2]["payload"])
    assert completed["operation"]["status"] == "partial"
    assert "metadata-only" in completed["operation"]["message"]


###############################################################################
def test_a_map_that_cannot_be_prepared_fails_the_run() -> None:
    repository = _FakeRunRepository(_snapshot())
    service = _FakeRenderCompletionService(repository)

    def reject(**_kwargs: object) -> tuple[dict[str, object], bool]:
        raise ValueError("bad candidate")

    service.prepare = reject  # type: ignore[method-assign]
    publisher = _execute(
        repository, _ScriptedAgentOrchestrator(_pending_map_response), service
    )

    assert repository.failed == ("map_preparation_failed", "bad candidate")
    assert _event_stream(publisher)[-2:] == [
        "v1 progress:failed",
        "v1 error:map_preparation_failed",
    ]


###############################################################################
def test_geospatial_auth_failure_points_to_access_without_exposing_provider_text():
    message = AgentRunOrchestrator._safe_failure_message(
        ProviderAuthError("invalid credential secret-token")
    )
    assert "Geospatial Access" in message
    assert "Settings under Geospatial Access" in message
    assert "secret-token" not in message


###############################################################################
def test_native_response_payload_has_no_legacy_projections() -> None:
    payload = AgentRunOrchestrator._response_payload(_pending_map_response())

    assert "task_snapshot" not in payload
    assert "turn_contract" not in payload
    assert "decision" not in payload
    assert payload["operation"]["kind"] == "map_session"


# --- test_map_session_builder.py ---


###############################################################################
def test_city_with_parent_scale_bbox_keeps_point_centered_viewport() -> None:
    location = ResolvedLocation(
        label="Tokyo, Japan",
        latitude=35.6768601,
        longitude=139.7638947,
        location_type="city",
        bbox=[135.8536855, 20.2145811, 154.205541, 35.8984245],
    )

    viewport = _viewport_for_location(location)

    assert viewport.center_latitude == location.latitude
    assert viewport.center_longitude == location.longitude
    assert viewport.bbox is None


###############################################################################
def test_country_view_skips_distant_islands_but_keeps_the_data_bbox() -> None:
    # S13: Nominatim's Portugal box reaches the Azores (lon -32.6), which pushed
    # mainland Portugal to the right edge of the view.
    bbox = [-32.6, 29.8, -5.1, 42.2]
    location = ResolvedLocation(
        label="Portugal",
        latitude=39.6,
        longitude=-8.0,
        location_type="country",
        bbox=bbox,
    )

    viewport = _viewport_for_location(location)

    assert viewport.bbox is not None
    assert -10.5 < viewport.bbox[0] and viewport.bbox[2] < -5.1
    assert location.bbox == bbox


###############################################################################
def test_compact_country_keeps_its_geocoder_bbox_as_the_view() -> None:
    bbox = [5.9, 45.8, 10.5, 47.8]
    location = ResolvedLocation(
        label="Switzerland",
        latitude=46.8,
        longitude=8.2,
        location_type="country",
        bbox=bbox,
    )

    assert _viewport_for_location(location).bbox == bbox


###############################################################################
def test_a_landmark_with_a_point_like_bbox_is_framed_at_street_level() -> None:
    # S03: the Brandenburg Gate bbox is smaller than the minimum usable extent,
    # which used to leave the viewport without a box and the map at city scale.
    location = ResolvedLocation(
        label="Brandenburg Gate, Berlin, Germany",
        latitude=52.5162699,
        longitude=13.3777034,
        location_type="gate",
        bbox=[13.3775798, 52.516117, 13.3778251, 52.5164328],
    )

    viewport = _viewport_for_location(location)

    assert viewport.bbox is not None
    span = max(viewport.bbox[2] - viewport.bbox[0], viewport.bbox[3] - viewport.bbox[1])
    assert FINE_PLACE_FRAME_DEGREES <= span <= MAX_FINE_VIEW_SPAN_DEGREES
    assert viewport.bbox[0] < location.longitude < viewport.bbox[2]
    assert viewport.bbox[1] < location.latitude < viewport.bbox[3]
    assert not PresentationContract(
        targets=[
            ContractTarget(
                ref="gate",
                label=location.label,
                latitude=location.latitude,
                longitude=location.longitude,
                location_type=location.location_type,
                bbox=location.bbox,
            )
        ]
    ).violations(viewport.bbox)


###############################################################################
def test_flat_derived_feature_keeps_its_fields_as_properties() -> None:
    # A buffered record is typed "Feature" with a geometry but keeps flat fields.
    square = {"type": "Polygon", "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 0]]]}
    data = _geojson_render_data(
        {
            "features": [
                {
                    "type": "Feature",
                    "geometry": square,
                    "magnitude": 2.4,
                    "latitude": 1.0,
                    "longitude": 2.0,
                },
            ]
        }
    )

    assert data is not None
    assert data["features"][0]["properties"] == {"magnitude": 2.4}


###############################################################################
def test_normalized_polygon_feature_is_converted_to_renderable_geojson() -> None:
    data = _geojson_render_data(
        {
            "features": [
                {
                    "id": "alert-1",
                    "name": "Air Quality Alert",
                    "geometry": {
                        "type": "Polygon",
                        "coordinates": [
                            [
                                [-95.6, 29.5],
                                [-95.3, 29.5],
                                [-95.3, 29.9],
                                [-95.6, 29.9],
                                [-95.6, 29.5],
                            ]
                        ],
                    },
                }
            ]
        }
    )

    assert data == {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "id": "alert-1",
                "geometry": {
                    "type": "Polygon",
                    "coordinates": [
                        [
                            [-95.6, 29.5],
                            [-95.3, 29.5],
                            [-95.3, 29.9],
                            [-95.6, 29.9],
                            [-95.6, 29.5],
                        ]
                    ],
                },
                "properties": {"name": "Air Quality Alert"},
            }
        ],
    }
