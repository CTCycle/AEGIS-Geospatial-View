"""Canonical provider-backed capability execution for native agent tools."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from collections.abc import Sequence
from typing import Any, Literal, Protocol
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from shapely import make_valid
from shapely.geometry import Point, box
from shapely.ops import unary_union
from shapely.errors import GEOSException

from server.services.geospatial.geometry_ops import GEOD, extent_bbox, record_geometry

from server.common.identifiers import normalize_target_key
from server.common.logging_handlers import log_unexpected_failure
from server.common.typing import (
    is_json_array,
    is_json_object,
    json_array,
    json_object,
    with_nested_scalars,
)
from server.domain.agent.capability_route import ConversationTask
from server.domain.agent.evidence import (
    AgentEvidenceSummary,
    EvidenceKind,
    EvidenceStatus,
)
from server.domain.agent.task_ledger import aware_instant, freshness_seconds
from server.domain.agent.decision import ResolvedLocation
from server.domain.agent.tool_result import (
    ToolExecutionError,
    ToolExecutionMetadata,
    ToolResult,
)
from server.domain.agent.presentation_contract import substitution_sentence
from server.domain.geospatial.providers import ProviderRequest, ProviderResponse
from server.repositories.agent_evidence import (
    AgentEvidenceRepository,
    create_evidence_async,
)
from server.services.agent.tool_definitions import ExecuteCapabilityInput
from server.services.geospatial.capability_registry import CapabilityRegistry
from server.services.geospatial.land_mask import country_at
from server.services.geospatial.provider_registry import (
    ProviderNotRegisteredError,
    ProviderRegistry,
)
from server.services.geospatial.providers.base import (
    ProviderAuthError,
    ProviderCircuitOpenError,
    ProviderError,
    ProviderInvalidQueryError,
    ProviderLocationRequiredError,
    ProviderMalformedPayloadError,
    ProviderRateLimitError,
    ProviderTimeoutError,
    ProviderUnavailableError,
    ProviderUnsupportedError,
    classify_provider_error,
)
from server.services.geospatial.raster_sampling import summarize_legend
from server.services.geospatial.runtime_registry import RuntimeRegistry

LOGGER = logging.getLogger(__name__)

# Hourly rows kept in the model-facing summary of a dated window.
WINDOW_HOURS_LIMIT = 72


###############################################################################
class EvidenceStore(Protocol):
    # -------------------------------------------------------------------------
    def create(
        self,
        *,
        conversation_id: str,
        run_id: str | None,
        kind: EvidenceKind,
        media_type: str,
        status: EvidenceStatus,
        payload: Any,
        summary: dict[str, Any],
        provenance: dict[str, Any],
        parent_evidence_ids: list[str] | None = None,
    ) -> Any: ...

    # -------------------------------------------------------------------------
    def get_summary(
        self, evidence_id: str, *, conversation_id: str | None = None
    ) -> AgentEvidenceSummary | None: ...


###############################################################################
@dataclass(frozen=True)
class ToolExecutionContext:
    """Bounded context needed to execute and persist one capability call."""

    conversation_id: str
    run_id: str | None = None
    call_id: str = field(default_factory=lambda: f"call_{uuid4().hex}")


###############################################################################
class CapabilityExecutionService:
    """Execute one manifest capability and normalize it to ``ToolResult``.

    Provider retries, rate limiting, and circuit breaking remain owned by
    ``ProviderRegistry``.  This service performs capability/runtime checks,
    builds the provider-neutral request, serves a transient or capacity
    failure from the capability's declared equivalent (``fallback_ids``),
    persists complete evidence, and returns a bounded model-facing summary
    that names the failure class.
    """

    TOOL_NAME = "execute_geospatial_capability"

    # -------------------------------------------------------------------------
    def __init__(
        self,
        *,
        capability_registry: CapabilityRegistry,
        runtime_registry: RuntimeRegistry,
        provider_registry: ProviderRegistry,
        evidence_repository: EvidenceStore | AgentEvidenceRepository | None = None,
    ) -> None:
        self.capability_registry = capability_registry
        self.runtime_registry = runtime_registry
        self.provider_registry = provider_registry
        self.evidence_repository = evidence_repository

    # -------------------------------------------------------------------------
    async def execute_capability(
        self,
        request: ExecuteCapabilityInput,
        context: ToolExecutionContext,
        *,
        location: ResolvedLocation | None = None,
        date_fallback_text: str | None = None,
    ) -> ToolResult:
        """Run one capability.

        ``date_fallback_text`` is the user's request. When given and the layer
        publishes nothing for the requested date, a declared equivalent that
        does is served instead, unless the request names this layer over it.
        """

        started = time.perf_counter()
        capability_id = request.capability_id

        try:
            manifest = self.capability_registry.get_capability(capability_id)
        except Exception as exc:
            log_unexpected_failure(
                LOGGER,
                exc,
                stage="capability_lookup",
                run_id=context.run_id,
                capability=capability_id,
                call_id=context.call_id,
            )
            return self._failure(
                context=context,
                capability_id=capability_id,
                started=started,
                error_type="internal_error",
                code="capability_lookup_failed",
                message="The capability could not be inspected.",
                recovery="terminal",
            )
        if manifest is None:
            return self._failure(
                context=context,
                capability_id=capability_id,
                started=started,
                error_type="unknown_tool",
                code="unknown_capability",
                message="The requested capability is not in the validated catalog.",
                recovery="choose_alternate_tool",
            )

        try:
            if not self.runtime_registry.is_enabled(capability_id):
                return self._failure(
                    context=context,
                    capability_id=capability_id,
                    started=started,
                    error_type="policy_rejection",
                    code="capability_disabled",
                    message="The requested capability is disabled.",
                    recovery="choose_alternate_tool",
                )
            if not self.runtime_registry.access_available(capability_id):
                return self._failure(
                    context=context,
                    capability_id=capability_id,
                    started=started,
                    error_type="provider_unavailable",
                    code="capability_access_unavailable",
                    message=" ".join(
                        filter(
                            None,
                            [
                                "The requested capability is not currently available.",
                                self.runtime_registry.access_reason(capability_id),
                            ],
                        )
                    ),
                    recovery="choose_alternate_tool",
                )
        except Exception as exc:
            log_unexpected_failure(
                LOGGER,
                exc,
                stage="runtime_eligibility",
                run_id=context.run_id,
                capability=capability_id,
                call_id=context.call_id,
            )
            return self._failure(
                context=context,
                capability_id=capability_id,
                started=started,
                error_type="internal_error",
                code="runtime_eligibility_failed",
                message="Capability availability could not be verified.",
                recovery="terminal",
            )

        provider_id = _provider_id(manifest)
        if not provider_id:
            return self._failure(
                context=context,
                capability_id=capability_id,
                started=started,
                error_type="semantic_validation",
                code="provider_not_declared",
                message="The capability does not declare an executable provider.",
                recovery="choose_alternate_tool",
            )

        request_time, time_error = _parse_request_time(request.start_time_iso)
        if time_error is not None:
            return self._failure(
                context=context,
                capability_id=capability_id,
                provider_id=provider_id,
                started=started,
                error_type="semantic_validation",
                code="invalid_start_time",
                message=time_error,
                recovery="correct_arguments",
                retryable=True,
            )

        provider_params = _provider_params(
            request, location=location, manifest=manifest
        )
        manifest_metadata = manifest.get("metadata")
        if is_json_object(manifest_metadata):
            provider_params.setdefault("metadata", dict(manifest_metadata))
        provider_request = ProviderRequest(
            capability_id=capability_id,
            bbox=_bbox(request.bbox),
            time=request_time,
            params=provider_params,
        )
        fallbacks_tried: list[str] = []
        try:
            response = _require_data(
                await self.provider_registry.fetch(provider_id, provider_request)
            )
        except ProviderLocationRequiredError:
            # Only the user can say which place they mean.
            return self._failure(
                context=context,
                capability_id=capability_id,
                provider_id=provider_id,
                started=started,
                error_type="semantic_validation",
                code="location_required",
                message="Which place should I use? Name a city, an area or coordinates.",
                recovery="request_user_input",
            )
        except Exception as exc:
            fallback = await self._fetch_declared_fallback(
                manifest, provider_id, provider_request, exc, fallbacks_tried
            )
            if fallback is None:
                return self._provider_failure(
                    context=context,
                    capability_id=capability_id,
                    provider_id=provider_id,
                    started=started,
                    error=exc,
                    fallbacks_tried=fallbacks_tried,
                )
            manifest, response = fallback
            capability_id = str(manifest.get("id") or fallbacks_tried[-1])
            provider_id = _provider_id(manifest)
            request = request.model_copy(update={"capability_id": capability_id})

        substitution: dict[str, str] | None = None
        if date_fallback_text is not None:
            covering = await self._fetch_date_equivalent(
                manifest, provider_request, response, date_fallback_text
            )
            if covering is not None:
                manifest, response, substitution = covering
                capability_id = substitution["alternative_id"]
                provider_id = _provider_id(manifest)
                request = request.model_copy(update={"capability_id": capability_id})

        response, spatial_satisfied = await asyncio.to_thread(
            _within_requested_area, response, request, location
        )
        response = _with_honest_partial(response)
        response = _with_unapplied_filters(response, request)
        status = _tool_status(response)
        summary = _response_summary(response, request=request, location=location)
        if unapplied := _unapplied_filters(response, request):
            summary["unapplied_filters"] = unapplied
        if response.result_type == "raster":
            # The map draws the catalog legend; an answer that never saw it
            # tells the user there is none.
            legend = json_object(manifest.get("metadata")).get("legend")
            if (shown := summarize_legend(legend)) is not None:
                summary["map_legend"] = shown
        if substitution is not None:
            summary["substitution"] = substitution
        unmet_attributes = _unmet_requested_attributes(request, response, summary)
        if unmet_attributes:
            # A requested variable the source does not carry is an unmet part
            # of the request, never a silent omission.
            summary["unmet_requested_attributes"] = unmet_attributes
            summary["warnings"] = [
                *summary.get("warnings", []),
                f"This source does not provide the requested {', '.join(unmet_attributes)}.",
            ]
        coverage = dict(response.coverage or {})
        if (
            request.arguments.get("sampling") == "area"
            and "sampling" not in provider_params
        ):
            coverage["area_sampling"] = (
                "bbox_query"
                if request.bbox is not None
                and coverage.get("bbox") == list(request.bbox)
                else "single_point_center"
            )
        if coverage.get("type") == "grid_sample" and request.bbox is not None:
            coverage["spatial_scope_satisfied"] = True
        if str(coverage.get("type") or "").strip().casefold() == "circle":
            # Provider-bounded radius results (Overpass ``around``) declare a
            # circle coverage (center + radius_m). The provider already bounded
            # the feature set to that circle, which is the authoritative scope;
            # the geocoder bbox is too narrow for POI/landmark "around <place>"
            # requests and must not reject the render.
            coverage["spatial_scope_satisfied"] = True
        elif response.result_type == "raster":
            # Raster/descriptor results serve the requested bounds directly
            # instead of returning intersection-checkable geometries. A
            # successful renderable result over a bounded or resolved-location
            # request satisfies the spatial scope contract (mirrors
            # RainViewer's provider coverage declaration).
            coverage["spatial_scope_satisfied"] = (
                request.bbox is not None or request.location_ref is not None
            )
        elif (
            response.result_type == "metadata"
            and location is not None
            and request.location_ref is not None
            and "spatial_scope_satisfied" not in coverage
            and (point := record_geometry(response.payload)) is not None
            and point.geom_type == "Point"
        ):
            # A geocoder supplies bounds even for point lookups. One point
            # verifies the named site, never a radius or area sample.
            coverage["spatial_scope_satisfied"] = (
                request.radius_m is None
                and request.arguments.get("sampling") != "area"
                and point.coords[0] == (location.longitude, location.latitude)
                and (
                    request.bbox is None
                    or (
                        request.bbox[0] <= location.longitude <= request.bbox[2]
                        and request.bbox[1] <= location.latitude <= request.bbox[3]
                    )
                )
            )
        elif request.bbox is not None:
            if spatial_satisfied is not None:
                coverage["spatial_scope_satisfied"] = spatial_satisfied
            elif response.result_status == "valid_empty":
                # A bounded empty result still applied the requested extent.
                coverage["spatial_scope_satisfied"] = True
        elif request.location_ref is not None:
            # A resolved-location (point/radius) vector request: the provider
            # returns features already bounded to the resolved location scope,
            # mirroring the raster spatial-scope contract. Bbox requests take
            # the intersection-check branch above.
            coverage["spatial_scope_satisfied"] = True
        if request.start_time_iso is None and request.end_time_iso is None:
            # Current/recent/none temporal requests without an explicit dated
            # range are satisfied by the provider feed as-is (mirrors
            # RainViewer's provider coverage declaration). Explicit dated
            # ranges are verified by the observation-time boundary in the
            # completion assessment instead.
            # A provider that declared its own window coverage keeps its verdict.
            coverage.setdefault("temporal_scope_satisfied", True)
        elif (
            str(json_object(response.payload).get("timeMode") or "").casefold()
            == "current"
        ):
            # A dated request answered from a live feed covers the feed's
            # window, not the requested one: zero matches there say nothing
            # about the requested period.
            coverage["temporal_scope_satisfied"] = False
        if response.result_type == "raster" and response.result_status != "valid_empty":
            frame_warning = _single_frame_scope_warning(request, coverage)
            if frame_warning:
                # One frame cannot answer a multi-day window or an aggregation;
                # it still renders, with the limitation disclosed.
                summary["warnings"] = [*summary.get("warnings", []), frame_warning]
        if response.result_status == "valid_empty":
            # A completed empty query is a legitimate data outcome; it must not
            # be conflated with a failed/partial fetch. Mark the query as
            # complete so the completion assessment accepts the honest
            # no-results boundary (mirrors the valid-empty evidence contract).
            coverage["query_complete"] = True
        summary["coverage"] = coverage
        summary["value_kind"] = response.payload.get("value_kind") or coverage.get(
            "value_kind"
        )
        try:
            evidence_ref = await self._persist_evidence(
                context=context,
                request=request,
                response=response,
                summary=summary,
            )
        except Exception as exc:
            return self._provider_failure(
                context=context,
                capability_id=capability_id,
                provider_id=provider_id,
                started=started,
                error=exc,
            )
        evidence_refs = [evidence_ref] if evidence_ref else []
        result_size = _json_size(response.payload)
        return ToolResult(
            call_id=context.call_id,
            tool_name=self.TOOL_NAME,
            status=status,
            summary=_summary_text(response, summary),
            data=summary,
            evidence_refs=evidence_refs,
            metadata=ToolExecutionMetadata(
                capability_id=capability_id,
                capability_label=str(manifest.get("name") or "")[:200] or None,
                provider_id=provider_id,
                duration_ms=_duration_ms(started),
                result_size_bytes=result_size,
                evidence_refs=evidence_refs,
                result_type=response.result_type,
                result_status=response.result_status,
                stale=response.stale,
                fetched_at=response.fetched_at.isoformat(),
                observation_time=response.observation_time,
                spatial_resolution=response.spatial_resolution,
                units=dict(response.units),
                coverage=coverage or None,
                warnings=[str(item)[:300] for item in response.warnings[:8]],
                source_url=response.source_url[:500] if response.source_url else None,
            ),
        )

    # -------------------------------------------------------------------------
    async def reuse_evidence(
        self,
        request: ExecuteCapabilityInput,
        context: ToolExecutionContext,
        tasks: Sequence[ConversationTask],
        *,
        now: datetime,
    ) -> ToolResult | None:
        """Answer a bound execute call from an earlier turn's evidence.

        ``tasks`` are the ledger entries the run's goal may reuse.  A stored
        record qualifies only when it was produced by this exact request
        (time bounds may drift within the evidence lifetime) and is still
        fresh; a changed window, filter or place makes a provider call.
        """

        repository = self.evidence_repository
        if repository is None:
            return None
        started = time.perf_counter()
        ttl = freshness_seconds(
            self.capability_registry.get_capability(request.capability_id)
        )
        key = request_key(request)
        for task in reversed(tasks):
            if task.kind != "data" or task.capability_id != request.capability_id:
                continue
            for evidence_ref in reversed(task.evidence_refs):
                record = await asyncio.to_thread(
                    repository.get_summary,
                    evidence_ref,
                    conversation_id=context.conversation_id,
                )
                if record is None or record.status in {"failed", "superseded"}:
                    continue
                fetched_at = record.provenance.get("fetched_at")
                stored = json_object(record.provenance.get("request"))
                if (
                    not isinstance(fetched_at, str)
                    or not stored
                    or not _same_request(stored, key, tolerance_seconds=ttl)
                    or now - aware_instant(fetched_at) > timedelta(seconds=ttl)
                ):
                    continue
                return _reused_result(
                    record,
                    request=request,
                    context=context,
                    started=started,
                    fetched_at=fetched_at,
                )
        return None

    # -------------------------------------------------------------------------
    async def _persist_evidence(
        self,
        *,
        context: ToolExecutionContext,
        request: ExecuteCapabilityInput,
        response: ProviderResponse,
        summary: dict[str, Any],
    ) -> str | None:
        repository = self.evidence_repository
        if repository is None:
            return None
        try:
            # A reference the model invented must not discard fetched data:
            # link only parents this conversation actually holds.
            parents = [
                ref
                for ref in request.evidence_refs
                if await asyncio.to_thread(
                    repository.get_summary,
                    ref,
                    conversation_id=context.conversation_id,
                )
                is not None
            ]
            record = await create_evidence_async(
                repository,
                conversation_id=context.conversation_id,
                run_id=context.run_id,
                kind=_evidence_kind(response.result_type),
                media_type="application/json",
                status=_evidence_status(response),
                payload=response.payload,
                summary=summary,
                provenance={
                    "capability_id": request.capability_id,
                    "provider_id": response.provider_id,
                    "fetched_at": response.fetched_at.isoformat(),
                    "result_type": response.result_type,
                    "observation_time": response.observation_time,
                    "parent_evidence_refs": parents,
                    # The bound request this evidence answers; the reuse gate
                    # matches later calls against it.
                    "request": request_key(request),
                },
                parent_evidence_ids=parents,
            )
            return str(getattr(record, "evidence_id", "")).strip() or None
        except Exception as exc:
            raise ProviderMalformedPayloadError(
                "Normalized provider evidence could not be persisted."
            ) from exc

    # -------------------------------------------------------------------------
    async def _fetch_date_equivalent(
        self,
        manifest: dict[str, Any],
        request: ProviderRequest,
        response: ProviderResponse,
        request_text: str,
    ) -> tuple[dict[str, Any], ProviderResponse, dict[str, str]] | None:
        """Serve a requested date the layer does not publish from a declared
        equivalent that does (``executionContract.fallback_ids``).

        "Recent true color" answered from a layer whose archive stopped weeks
        ago is no answer; another sensor's imagery for that day is. A request
        that names this layer over the equivalent ("VIIRS true color") keeps
        the honest empty result.
        """

        coverage = json_object(response.coverage)
        latest = str(coverage.get("latest_available_date") or "")
        if (
            response.result_status != "valid_empty"
            or coverage.get("temporal_scope_satisfied") is not False
            or not latest
        ):
            return None
        primary_id = str(manifest.get("id") or request.capability_id)
        declared = json_object(manifest.get("executionContract")).get(
            "fallback_ids", []
        )
        for raw_id in declared if is_json_array(declared) else []:
            fallback_id = str(raw_id).strip()
            if self.capability_registry.names_over(
                request_text, primary_id, fallback_id
            ):
                return None
            equivalent = self.capability_registry.get_capability(fallback_id)
            fallback_provider = _provider_id(equivalent) if equivalent else ""
            if (
                equivalent is None
                or not fallback_provider
                or fallback_id == primary_id
                or not self.runtime_registry.is_enabled(fallback_id)
                or not self.runtime_registry.access_available(fallback_id)
            ):
                continue
            params = dict(request.params)
            metadata = equivalent.get("metadata")
            if is_json_object(metadata):
                params["metadata"] = dict(metadata)
            try:
                candidate = await self.provider_registry.fetch(
                    fallback_provider,
                    replace(request, capability_id=fallback_id, params=params),
                )
            except Exception as exc:
                LOGGER.info(
                    "date fallback failed capability=%s fallback=%s error=%s",
                    primary_id,
                    fallback_id,
                    type(exc).__name__,
                )
                continue
            if (
                candidate.result_status == "valid_empty"
                or json_object(candidate.coverage).get("temporal_scope_satisfied")
                is False
            ):
                continue
            requested = str(coverage.get("time") or "")
            covered = (
                f"dates up to {latest}"
                if requested and requested > latest
                else f"no imagery for {requested or 'the requested date'}"
            )
            rejected_name = str(manifest.get("name") or primary_id)
            alternative_name = str(equivalent.get("name") or fallback_id)
            note = substitution_sentence(rejected_name, covered, alternative_name)
            return (
                equivalent,
                replace(candidate, warnings=[*candidate.warnings, note]),
                {
                    "rejected_id": primary_id,
                    "rejected_name": rejected_name,
                    "coverage": covered,
                    "alternative_id": fallback_id,
                    "alternative_name": alternative_name,
                },
            )
        return None

    # -------------------------------------------------------------------------
    async def _fetch_declared_fallback(
        self,
        manifest: dict[str, Any],
        provider_id: str,
        request: ProviderRequest,
        error: Exception,
        tried: list[str],
    ) -> tuple[dict[str, Any], ProviderResponse] | None:
        """Serve a retried-out transient or capacity failure from a capability
        the catalog declares equivalent (``executionContract.fallback_ids``).

        Returns the equivalent's manifest with its response, so the result is
        attributed to the source that actually answered.

        Nothing is inferred: undeclared, disabled, or unavailable equivalents
        are skipped, and an unsupported or credential failure is never
        re-asked elsewhere.
        """

        if classify_provider_error(error) not in {"transient", "capacity"}:
            return None
        declared = json_object(manifest.get("executionContract")).get(
            "fallback_ids", []
        )
        for raw_id in declared if is_json_array(declared) else []:
            fallback_id = str(raw_id).strip()
            try:
                equivalent = self.capability_registry.get_capability(fallback_id)
                fallback_provider = _provider_id(equivalent) if equivalent else ""
                if (
                    equivalent is None
                    or not fallback_provider
                    or (fallback_id, fallback_provider)
                    == (request.capability_id, provider_id)
                    or not self.runtime_registry.is_enabled(fallback_id)
                    or not self.runtime_registry.access_available(fallback_id)
                ):
                    continue
                params = dict(request.params)
                metadata = equivalent.get("metadata")
                if is_json_object(metadata):
                    params["metadata"] = dict(metadata)
                tried.append(fallback_id)
                response = await self.provider_registry.fetch(
                    fallback_provider,
                    replace(request, capability_id=fallback_id, params=params),
                )
            except Exception as exc:
                LOGGER.info(
                    "capability fallback failed capability=%s fallback=%s error=%s",
                    request.capability_id,
                    fallback_id,
                    type(exc).__name__,
                )
                continue
            note = (
                f"Served by declared equivalent '{fallback_id}' after "
                f"'{request.capability_id}' failed ({classify_provider_error(error)})."
            )
            return equivalent, replace(response, warnings=[*response.warnings, note])
        return None

    # -------------------------------------------------------------------------
    def _provider_failure(
        self,
        *,
        context: ToolExecutionContext,
        capability_id: str,
        provider_id: str,
        started: float,
        error: Exception,
        fallbacks_tried: list[str] | None = None,
    ) -> ToolResult:
        error_type, code, message, recovery, retryable, timeout_origin = _failure_shape(
            error
        )
        if error_type == "internal_error":
            # Not a provider failure: keep the cause, which the result hides.
            log_unexpected_failure(
                LOGGER,
                error,
                stage="capability_execution",
                run_id=context.run_id,
                capability=capability_id,
                call_id=context.call_id,
            )
        failure_class = classify_provider_error(error)
        attempts = error.attempts if isinstance(error, ProviderError) else 1
        data: dict[str, Any] | None = None
        if failure_class is not None:
            data = {
                "failure_class": failure_class,
                "attempts": attempts,
                "fallbacks_tried": list(fallbacks_tried or []),
            }
            message = (
                f"{message} (failure class: {failure_class}; {attempts} attempt(s))"
            )
            if (
                isinstance(error, ProviderInvalidQueryError | ProviderUnsupportedError)
                and str(error).strip()
            ):
                # These failures are deterministic and carry their own
                # explanation, which is what the next call must change.
                message = f"{message}: {str(error).strip()[:240]}"
        return self._failure(
            context=context,
            capability_id=capability_id,
            provider_id=provider_id,
            started=started,
            error_type=error_type,
            code=code,
            message=message,
            recovery=recovery,
            retryable=retryable,
            timeout_origin=timeout_origin,
            data=data,
        )

    # -------------------------------------------------------------------------
    def _failure(
        self,
        *,
        context: ToolExecutionContext,
        capability_id: str,
        started: float,
        error_type: Any,
        code: str,
        message: str,
        recovery: Any,
        provider_id: str | None = None,
        retryable: bool = False,
        timeout_origin: str | None = None,
        data: dict[str, Any] | None = None,
    ) -> ToolResult:
        error = ToolExecutionError(
            error_type=error_type,
            code=code,
            message=message,
            retryable=retryable,
            recovery=recovery,
            timeout_origin=timeout_origin,
        )
        return ToolResult(
            call_id=context.call_id,
            tool_name=self.TOOL_NAME,
            status="failed",
            summary=message,
            data=data,
            error=error,
            metadata=ToolExecutionMetadata(
                capability_id=capability_id,
                provider_id=provider_id,
                duration_ms=_duration_ms(started),
            ),
        )


###############################################################################
_REQUEST_TIME_KEYS = ("start_time_iso", "end_time_iso")


###############################################################################
def request_key(request: ExecuteCapabilityInput) -> dict[str, Any]:
    """Canonical identity of a bound execute request (what the provider is asked)."""

    return {
        "capability_id": request.capability_id,
        "operation": request.operation,
        "temporal_mode": request.temporal_mode,
        "location_ref": normalize_target_key(request.location_ref)
        if request.location_ref
        else None,
        "evidence_refs": sorted(request.evidence_refs),
        "radius_m": request.radius_m,
        "bbox": [round(value, 6) for value in request.bbox]
        if request.bbox is not None
        else None,
        "start_time_iso": request.start_time_iso,
        "end_time_iso": request.end_time_iso,
        "filters": json.loads(json.dumps(request.filters, sort_keys=True, default=str)),
        "arguments": json.loads(
            json.dumps(request.arguments, sort_keys=True, default=str)
        ),
    }


###############################################################################
def _same_request(
    stored: dict[str, Any], key: dict[str, Any], *, tolerance_seconds: int
) -> bool:
    """Equal request identity; time bounds may drift within the evidence lifetime."""

    if {
        name: value for name, value in stored.items() if name not in _REQUEST_TIME_KEYS
    } != {name: value for name, value in key.items() if name not in _REQUEST_TIME_KEYS}:
        return False
    for name in _REQUEST_TIME_KEYS:
        left, right = stored.get(name), key.get(name)
        if left is None and right is None:
            continue
        if not isinstance(left, str) or not isinstance(right, str):
            return False
        try:
            drift = abs(aware_instant(left) - aware_instant(right))
        except ValueError:
            return False
        if drift > timedelta(seconds=tolerance_seconds):
            return False
    return True


###############################################################################
def _reused_result(
    record: AgentEvidenceSummary,
    *,
    request: ExecuteCapabilityInput,
    context: ToolExecutionContext,
    started: float,
    fetched_at: str,
) -> ToolResult:
    summary = dict(record.summary)
    evidence_refs = [record.evidence_id]
    units = json_object(summary.get("units"))
    coverage = json_object(summary.get("coverage"))
    status: Literal["success", "valid_empty", "partial"] = (
        "valid_empty"
        if record.status == "valid_empty"
        else "partial"
        if record.status == "partial"
        else "success"
    )
    return ToolResult(
        call_id=context.call_id,
        tool_name=CapabilityExecutionService.TOOL_NAME,
        status=status,
        summary=(
            f"Reused evidence {record.evidence_id} from an earlier turn (fetched {fetched_at}) "
            "for this identical request; no provider request was made."
        ),
        data={**summary, "reused_evidence_ref": record.evidence_id},
        evidence_refs=evidence_refs,
        metadata=ToolExecutionMetadata(
            capability_id=request.capability_id,
            provider_id=str(record.provenance.get("provider_id") or "") or None,
            duration_ms=_duration_ms(started),
            evidence_refs=evidence_refs,
            result_type=str(record.provenance.get("result_type") or "") or None,
            result_status=str(summary.get("result_status") or "") or None,
            stale=bool(summary.get("stale")),
            fetched_at=fetched_at,
            observation_time=str(record.provenance.get("observation_time") or "")
            or None,
            units={str(name): str(value) for name, value in units.items()},
            coverage=coverage or None,
            warnings=[
                str(item)[:300] for item in json_array(summary.get("warnings"))[:8]
            ],
            source_url=str(summary.get("source_url") or "")[:500] or None,
        ),
    )


###############################################################################
def _failure_shape(error: Exception) -> tuple[Any, str, str, Any, bool, str | None]:
    """(error_type, code, message, recovery, retryable, timeout_origin)."""

    if isinstance(error, ProviderInvalidQueryError):
        return (
            "semantic_validation",
            "provider_invalid_query",
            "The provider rejected the validated query.",
            "correct_arguments",
            True,
            None,
        )
    if isinstance(error, ProviderUnsupportedError):
        return (
            "provider_unavailable",
            "provider_unsupported",
            "The provider cannot serve this capability at query time.",
            "choose_alternate_tool",
            False,
            None,
        )
    if isinstance(error, ProviderAuthError):
        return (
            "authentication",
            "provider_authentication",
            "Provider authentication is unavailable.",
            "choose_alternate_tool",
            False,
            None,
        )
    if isinstance(error, ProviderRateLimitError):
        return (
            "rate_limit",
            "provider_rate_limit",
            "The provider rate limit was reached.",
            "retry_transport",
            False,
            None,
        )
    if isinstance(error, ProviderTimeoutError):
        return (
            "timeout",
            "provider_timeout",
            "The provider did not respond within its execution deadline.",
            "replan",
            False,
            "provider_transport",
        )
    if isinstance(error, ProviderMalformedPayloadError):
        return (
            "provider_malformed_response",
            "provider_malformed_response",
            "The provider response could not be normalized or stored.",
            "choose_alternate_tool",
            False,
            None,
        )
    if isinstance(
        error,
        (
            ProviderCircuitOpenError,
            ProviderUnavailableError,
            ProviderNotRegisteredError,
            ProviderError,
        ),
    ):
        return (
            "provider_unavailable",
            "provider_unavailable",
            "The provider is temporarily unavailable.",
            "choose_alternate_tool",
            False,
            None,
        )
    return (
        "internal_error",
        "capability_execution_failed",
        "The capability failed during execution.",
        "terminal",
        False,
        None,
    )


# Payload statuses by which an adapter says it has no data to return: a source
# that must be ingested or configured first is not an answer.
_NO_DATA_STATUSES = frozenset(
    {
        "configuration-needed",
        "dataset-ingestion",
        "location-query-needed",
        "metadata-only",
        "server-side-only",
        "source-ready",
    }
)


###############################################################################
def _require_data(response: ProviderResponse) -> ProviderResponse:
    """Reject a descriptor returned in place of data."""

    if response.payload.get("status") in _NO_DATA_STATUSES:
        raise ProviderUnsupportedError(
            str(response.payload.get("message") or "").strip()
            or "This source returned a description instead of data; it must be "
            "configured or ingested before it can be queried."
        )
    return response


###############################################################################
def _within_requested_area(
    response: ProviderResponse,
    request: ExecuteCapabilityInput,
    location: ResolvedLocation | None,
) -> tuple[ProviderResponse, bool | None]:
    """Drop the features a source returned from outside the requested area.

    Feeds that publish one file for a whole agency or country cannot filter
    themselves. The second value is the spatial verdict, or None when the
    response holds no features to judge.
    """

    features = response.payload.get("features")
    if (
        request.bbox is None
        or not is_json_array(features)
        or not features
        or str((response.coverage or {}).get("type") or "").casefold()
        in {"circle", "grid_sample"}
    ):
        return response, None
    west, south, east, north = request.bbox
    area = (
        box(west, south, east, north)
        if west <= east
        else unary_union([box(west, south, 180, north), box(-180, south, east, north)])
    )
    kept: list[Any] = []
    located = False
    for feature in features:
        geometry = record_geometry(feature)
        if geometry is None:
            # A record without a usable position stays as data.
            kept.append(feature)
            continue
        try:
            # Official boundaries often carry small self-intersections.
            inside = area.intersects(
                geometry if geometry.is_valid else make_valid(geometry)
            )
        except GEOSException:
            kept.append(feature)
            continue
        located = True
        if inside and request.radius_m and location and isinstance(geometry, Point):
            _, _, distance_m = GEOD.inv(
                location.longitude, location.latitude, geometry.x, geometry.y
            )
            inside = distance_m <= request.radius_m
        if inside:
            kept.append(feature)
    removed = len(features) - len(kept)
    if not removed:
        return response, located
    payload = {**response.payload, "features": kept}
    if "totalResults" in payload:
        payload["totalResults"] = len(kept)
    return (
        replace(
            response,
            payload=payload,
            result_status=response.result_status if kept else "valid_empty",
            coverage={
                **(response.coverage or {}),
                "features_outside_area_removed": removed,
            },
        ),
        located,
    )


###############################################################################
def _with_honest_partial(response: ProviderResponse) -> ProviderResponse:
    """A dated request the returned hours do not fully cover is partial.

    Providers declare the window they actually covered next to the requested
    one; a result that misses part of it must never be presented as complete.
    """

    coverage = response.coverage or {}
    if (
        coverage.get("requested_window_utc")
        and coverage.get("temporal_scope_satisfied") is False
        and response.result_status == "ok"
    ):
        return replace(
            response,
            result_status="partial",
            partial=True,
            warnings=[
                *response.warnings,
                "The returned data does not cover the whole requested time window.",
            ],
        )
    return response


###############################################################################
def _unapplied_filters(
    response: ProviderResponse, request: ExecuteCapabilityInput
) -> list[str]:
    if response.result_type != "features":
        return []
    # A search radius bounds the query itself; no source has to name it.
    applied = {*response.applied_filters}
    if request.radius_m is not None:
        applied.update({"radius_m", "radius_km"})
    return [key for key in request.filters if key not in applied][:8]


###############################################################################
def _with_unapplied_filters(
    response: ProviderResponse, request: ExecuteCapabilityInput
) -> ProviderResponse:
    """Name the request filters the source did not apply.

    An unread filter ("max_depth_km") must not read as a constraint the
    returned records satisfy.
    """

    unapplied = _unapplied_filters(response, request)
    if not unapplied:
        return response
    return replace(
        response,
        warnings=[
            *response.warnings,
            f"Not applied by this source: {', '.join(unapplied[:8])}. The records "
            "are not filtered by it; filter them with transform_evidence if they "
            "carry the field, otherwise say it could not be applied.",
        ],
    )


###############################################################################
def _provider_id(manifest: dict[str, Any]) -> str:
    return str(manifest.get("provider") or manifest.get("provider_id") or "").strip()


###############################################################################
def _bbox(value: list[float] | None) -> tuple[float, float, float, float] | None:
    if value is None:
        return None
    return tuple(float(item) for item in value)  # type: ignore[return-value]


###############################################################################
def _provider_params(
    request: ExecuteCapabilityInput,
    *,
    location: ResolvedLocation | None = None,
    manifest: dict[str, Any] | None = None,
) -> dict[str, Any]:
    params = dict(request.arguments)
    scopes = json_object((manifest or {}).get("executionContract")).get(
        "supported_scope_kinds", []
    )
    if "grid_sample" not in scopes:
        params.pop("sampling", None)
    if location is not None:
        # Provider adapters are deliberately location-agnostic at the model
        # boundary.  Inject the server-resolved point after tool validation so
        # a location_ref is useful to every provider without trusting model
        # supplied coordinates.
        params["latitude"] = location.latitude
        params["longitude"] = location.longitude
        if location.wikidata_id:
            params["wikidata_id"] = location.wikidata_id
        if location.source == "aegis_macro_regions":
            params["macro_region"] = location.label
        elif location.location_type == "country":
            # A country-wide grid must not sample neighbouring land inside the
            # country's bounding box.
            country_code = country_at(location.longitude, location.latitude)
            if country_code:
                params["mask_countries"] = [country_code]
    if request.operation is not None:
        params.setdefault("operation", request.operation)
    if request.location_ref is not None:
        params.setdefault("location_ref", request.location_ref)
    if request.evidence_refs:
        params.setdefault("evidence_refs", list(request.evidence_refs))
    if request.radius_m is not None:
        params.setdefault("radius_m", request.radius_m)
    if request.temporal_mode is not None:
        params.setdefault("temporal_mode", request.temporal_mode)
    if request.filters:
        params["filters"] = dict(request.filters)
    if request.end_time_iso is not None:
        params.setdefault("end_time_iso", request.end_time_iso)
    return params


###############################################################################
def _parse_request_time(value: str | None) -> tuple[datetime | None, str | None]:
    if not value:
        return None, None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None, "The start time must be a valid ISO-8601 timestamp."
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed, None


###############################################################################
def _tool_status(response: ProviderResponse) -> Any:
    if response.result_status == "valid_empty":
        return "valid_empty"
    if response.result_status in {"partial", "stale"} or response.partial:
        return "partial"
    return "success"


###############################################################################
def _evidence_status(response: ProviderResponse) -> EvidenceStatus:
    if response.result_status == "valid_empty":
        return "valid_empty"
    if response.result_status in {"partial", "stale"} or response.partial:
        return "partial"
    return "available"


###############################################################################
def _evidence_kind(result_type: str) -> EvidenceKind:
    if result_type == "features":
        return "vector"
    if result_type == "raster":
        return "raster_descriptor"
    return "capability_result"


###############################################################################
def _requested_attributes(request: ExecuteCapabilityInput | None) -> list[str]:
    values = (
        request.arguments.get("requested_attributes") if request is not None else None
    )
    if not is_json_array(values):
        return []
    return list(
        dict.fromkeys(
            name
            for item in values
            if (
                name := re.sub(r"[^a-z0-9]+", "_", str(item).strip().casefold()).strip(
                    "_"
                )
            )
        )
    )


###############################################################################
def _unmet_requested_attributes(
    request: ExecuteCapabilityInput, response: ProviderResponse, summary: dict[str, Any]
) -> list[str]:
    """Requested variables absent from a result whose fields are known.

    Only weather/air-quality series and sampled grids are checked: their
    field set is declared by the provider adapter, so absence is a verdict.
    """

    requested = _requested_attributes(request)
    if not requested:
        return []
    features = response.payload.get("features")
    if str(
        (response.coverage or {}).get("type") or ""
    ) == "grid_sample" and is_json_array(features):
        rows: list[Any] = features[:200]
    elif response.payload.get("kind") in {"weather_forecast", "air_quality_forecast"}:
        rows = json_array(summary.get("hourly_forecast"))
    else:
        return []
    keys = {
        str(key).replace("_", "") for row in rows if is_json_object(row) for key in row
    }
    if not keys:
        return []
    return [
        name
        for name in requested
        if not any(key.startswith(name.replace("_", "")) for key in keys)
    ]


###############################################################################
def _date_or_none(value: object) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


###############################################################################
def _single_frame_scope_warning(
    request: ExecuteCapabilityInput, coverage: dict[str, Any]
) -> str | None:
    """Warn when one raster frame stands in for a window or an aggregation."""

    if coverage.get("period_composite") is True:
        # A product summarising a whole period (1984-2024 water change) is not
        # one frame of a time series: it answers the window it covers.
        return None

    start = _date_or_none(request.start_time_iso)
    end = _date_or_none(request.end_time_iso)
    aggregation = str(request.arguments.get("aggregation") or "").strip()
    multi_day = start is not None and end is not None and end > start
    if not multi_day and not aggregation:
        return None
    frame = _date_or_none(coverage.get("time")) or start
    shown = frame.isoformat() if frame else "a single date"
    return (
        f"Only one frame, dated {shown}, is shown; "
        "no aggregation was applied over the requested period."
    )


###############################################################################
def _response_summary(
    response: ProviderResponse,
    *,
    request: ExecuteCapabilityInput | None = None,
    location: ResolvedLocation | None = None,
) -> dict[str, Any]:
    payload = response.payload
    features = payload.get("features")
    summary: dict[str, Any] = {
        "capability_id": response.capability_id,
        "provider_id": response.provider_id,
        "result_status": response.result_status,
        "result_type": response.result_type,
        "feature_count": len(features) if is_json_array(features) else None,
        "map_eligibility": _map_eligibility(response),
        "stale": response.stale,
        "fetched_at": response.fetched_at.isoformat(),
    }
    feature_bbox = _feature_bbox(features)
    if feature_bbox is not None:
        summary["bbox"] = feature_bbox
    if response.result_type == "features" and is_json_array(features):
        feature_preview = _feature_preview(features)
        if feature_preview:
            summary["feature_preview"] = feature_preview
            summary["feature_preview_limit"] = 10
            summary["feature_preview_truncated"] = len(features) > len(feature_preview)
    feeds = payload.get("feeds")
    if response.result_type == "metadata" and is_json_array(feeds):
        # A regional feed's envelope can span many cities. Prefer exact
        # municipality matches while keeping the full catalog page in evidence.
        if location and location.city:
            city = location.city.casefold()
            feeds = sorted(
                feeds,
                key=lambda feed: (
                    str(json_object(feed).get("municipality")).casefold() != city
                ),
            )
        summary["feed_count"] = len(feeds)
        summary["feature_preview"] = _feature_preview(feeds)
        summary["feature_preview_truncated"] = len(feeds) > len(
            summary["feature_preview"]
        )
    record_fields = _record_fields(features, payload)
    if record_fields:
        summary["record_fields"] = record_fields
    if features is None and response.result_type == "metadata":
        # A single reading is the answer itself, not only a list of its fields.
        values = {
            key: value[:160] if isinstance(value, str) else value
            for key, value in with_nested_scalars(payload).items()
            if isinstance(value, (str, int, float)) and "url" not in key.casefold()
        }
        summary["values"] = dict(list(values.items())[:24])
    if response.attribution:
        summary["attribution"] = [str(item)[:200] for item in response.attribution[:8]]
    if response.warnings:
        summary["warnings"] = [str(item)[:300] for item in response.warnings[:8]]
    if response.observation_time:
        summary["observation_time"] = response.observation_time
    if response.spatial_resolution:
        summary["spatial_resolution"] = response.spatial_resolution
    if response.units:
        summary["units"] = dict(list(response.units.items())[:16])
    if response.coverage:
        summary["coverage"] = dict(list(response.coverage.items())[:16])
    if response.source_url:
        summary["source_url"] = response.source_url[:500]
    if response.partial:
        summary["partial"] = True
    yearly_kwh_per_kwp = payload.get("yearlyKwhPerKwpEstimate")
    if isinstance(yearly_kwh_per_kwp, (int, float)) and not isinstance(
        yearly_kwh_per_kwp, bool
    ):
        solar: dict[str, Any] = {
            "yearly_kwh_per_kwp": float(yearly_kwh_per_kwp),
            "unit": "kWh/kWp/year",
        }
        if assumptions := json_object(payload.get("assumptions")):
            solar["assumptions"] = assumptions
        summary["solar_potential"] = solar
    facts = payload.get("facts")
    if payload.get("kind") == "place_facts" and is_json_object(facts):
        summary["facts"] = dict(list(facts.items())[:16])
    window_summary = payload.get("window_summary")
    if is_json_object(window_summary):
        summary["window_summary"] = window_summary
    if payload.get("kind") in {"weather_forecast", "air_quality_forecast"}:
        kind = str(payload.get("kind"))
        summary["kind"] = kind
        hourly = payload.get("hourlyForecast")
        # A current-conditions request needs only the sampled values. Offering
        # later hours alongside them lets synthesis answer with a future value.
        current_only = (
            request is not None
            and request.temporal_mode == "current"
            and not is_json_object(window_summary)
        )
        variables = (
            (
                "temperature_2m",
                "relative_humidity_2m",
                "precipitation",
                "weather_code",
                "surface_pressure",
                "wind_speed_10m",
                "wind_direction_10m",
                "wind_gusts_10m",
            )
            if kind == "weather_forecast"
            else (
                "pm10",
                "pm2_5",
                "carbon_monoxide",
                "nitrogen_dioxide",
                "ozone",
                "sulphur_dioxide",
            )
        )
        current = payload.get("current")
        if is_json_object(current) and payload.get("current_in_window") is not False:
            observations = {key: current[key] for key in variables if key in current}
            if observations:
                summary["observations"] = observations
        if is_json_array(hourly) and not current_only:
            requested = _requested_attributes(request)
            base_fields = ("time", *variables)
            fields = (
                *base_fields,
                *(name for name in requested if name not in base_fields),
            )
            summary["requested_fields"] = [
                name
                for name in fields[len(base_fields) :]
                if any(is_json_object(row) and name in row for row in hourly)
            ]
            timezone = payload.get("timezone")
            try:
                timezone_info = ZoneInfo(timezone) if isinstance(timezone, str) else UTC
            except ZoneInfoNotFoundError, ValueError:
                timezone_info = None
            selected_rows: list[dict[str, Any]] = []
            windowed = is_json_object(window_summary)
            if windowed:
                # The provider already restricted the hours to the requested
                # window; a rolling window from now would answer another day.
                selected_rows = [row for row in hourly if is_json_object(row)][
                    :WINDOW_HOURS_LIMIT
                ]
            elif timezone_info is not None:
                window_start = response.fetched_at.astimezone(timezone_info)
                window_end = window_start + timedelta(hours=24)
                for raw_row in hourly:
                    if not is_json_object(raw_row) or not raw_row.get("time"):
                        continue
                    try:
                        row_time = datetime.fromisoformat(
                            str(raw_row["time"]).replace("Z", "+00:00")
                        )
                    except ValueError:
                        continue
                    if row_time.tzinfo is None:
                        row_time = row_time.replace(tzinfo=timezone_info)
                    else:
                        row_time = row_time.astimezone(timezone_info)
                    if window_start <= row_time < window_end:
                        selected_rows.append(raw_row)
                    if len(selected_rows) == 24:
                        break
            rows = [
                {key: row[key] for key in fields if key in row} for row in selected_rows
            ]
            window_hours = (
                int(window_summary.get("hours") or 0)
                if is_json_object(window_summary)
                else 24
            )
            summary["forecast_hours_requested"] = window_hours
            summary["forecast_hours"] = len(rows)
            summary["forecast_truncated"] = len(rows) < window_hours
            summary["forecast_window_status"] = (
                "ok"
                if len(rows) == min(window_hours, WINDOW_HOURS_LIMIT)
                else "partial"
            )
            if rows:
                summary["hourly_forecast"] = rows
                summary["forecast_window_start"] = rows[0].get("time")
                summary["forecast_window_end"] = rows[-1].get("time")
        timezone = payload.get("timezone")
        if isinstance(timezone, str) and timezone:
            summary["timezone"] = timezone[:80]
    if request is not None:
        # Keep the semantic query visible to the model without exposing the
        # provider payload or trusting model-owned geometry/time fields.
        summary["query"] = {
            "operation": request.operation,
            "location_ref": request.location_ref,
            "resolved_location": location.label if location is not None else None,
            "bbox": list(request.bbox) if request.bbox is not None else None,
            "radius_m": request.radius_m,
            "start_time_iso": request.start_time_iso,
            "end_time_iso": request.end_time_iso,
            "filter_keys": sorted(str(key) for key in request.filters)[:32],
        }
    return summary


###############################################################################
def _record_fields(features: Any, payload: dict[str, Any]) -> str:
    """Field names a later evidence transform may sort or filter on.

    Feature results expose their property names; a single-object result
    exposes its numeric fields, nested ones by dotted path.
    """

    if is_json_array(features):
        names = {
            key
            for feature in features[:50]
            if is_json_object(feature)
            for key, value in (
                json_object(feature.get("properties")) or feature
            ).items()
            if isinstance(value, (str, int, float)) and not isinstance(value, bool)
        }
    else:
        names = {
            key
            for key, value in with_nested_scalars(payload).items()
            if isinstance(value, (int, float)) and not isinstance(value, bool)
        }
    return ", ".join(sorted(names))[:300]


###############################################################################
def _feature_preview(features: list[Any]) -> list[dict[str, Any]]:
    """Expose a small, allowlisted feature sample for bounded answer synthesis."""

    # The values of a few records are the answer itself, so they are shown in full;
    # a longer list shows each record's leading measurements.
    few = len(features) <= 3
    preview: list[dict[str, Any]] = []
    for feature in features[:10]:
        if not is_json_object(feature):
            continue
        properties = feature.get("properties")
        values = properties if is_json_object(properties) else feature
        item: dict[str, Any] = {}
        for key in (
            "id",
            "name",
            "category",
            "latitude",
            "longitude",
            "address",
            "municipality",
            "dataType",
        ):
            value = values.get(key, feature.get(key))
            if isinstance(value, (str, int, float)):
                item[key] = value[:160] if isinstance(value, str) else value
        metadata = values.get("metadata")
        distance = values.get("distance_m")
        if distance is None and is_json_object(metadata):
            distance = metadata.get("distance_m")
        if isinstance(distance, (int, float)):
            item["distance_m"] = distance
        geometry = feature.get("geometry")
        coordinates = geometry.get("coordinates") if is_json_object(geometry) else None
        if (
            "latitude" not in item
            and "longitude" not in item
            and is_json_array(coordinates)
            and len(coordinates) >= 2
            and isinstance(coordinates[0], (int, float))
            and isinstance(coordinates[1], (int, float))
        ):
            item["longitude"], item["latitude"] = coordinates[:2]
        extra = {
            key: value[:160] if isinstance(value, str) else value
            for key, value in (with_nested_scalars(values) if few else values).items()
            if key not in item
            and key not in {"source", "url"}
            and isinstance(value, (str, int, float))
        }
        item.update(list(extra.items())[: 24 if few else 6])
        if item:
            preview.append(item)
    return preview


###############################################################################
def _map_eligibility(response: ProviderResponse) -> str:
    """Classify provider evidence before it is admitted to a map plan."""

    if response.result_status == "valid_empty":
        return "not_renderable"

    payload = response.payload
    features = payload.get("features")
    if is_json_array(features):
        if any(_feature_has_geometry(item) for item in features):
            return "renderable"
        return "not_renderable"

    if response.result_type == "raster" and _has_render_source(payload):
        return "renderable"

    render = payload.get("render")
    if is_json_object(render) and _has_render_source(render):
        return "renderable"

    if response.result_type == "metadata":
        return "not_renderable"
    return "unknown"


###############################################################################
def _feature_has_geometry(value: object) -> bool:
    feature = value if is_json_object(value) else {}
    geometry = feature.get("geometry")
    if is_json_object(geometry):
        return bool(geometry.get("type")) and (
            geometry.get("coordinates") is not None
            or geometry.get("geometries") is not None
        )
    latitude = feature.get("latitude")
    longitude = feature.get("longitude")
    return (
        isinstance(latitude, (int, float))
        and not isinstance(latitude, bool)
        and isinstance(longitude, (int, float))
        and not isinstance(longitude, bool)
    )


###############################################################################
def _has_render_source(value: object) -> bool:
    payload = value if is_json_object(value) else {}
    mode = (
        str(payload.get("renderingMode") or payload.get("rendering_mode") or "")
        .strip()
        .casefold()
    )
    if mode in {"metadata-only", "metadata_only"}:
        return False
    return any(
        isinstance(payload.get(key), str) and payload[key].strip()
        for key in (
            "url",
            "tileUrl",
            "tile_url_template",
            "tileUrlTemplate",
            "url_template",
            "serviceUrl",
            "service_url",
            "featuresUrl",
            "features_url",
        )
    )


###############################################################################
def _feature_bbox(value: object) -> list[float] | None:
    if not is_json_array(value):
        return None
    coordinates: list[tuple[float, float]] = []
    for raw_feature in value:
        feature = raw_feature if is_json_object(raw_feature) else {}
        latitude = feature.get("latitude")
        longitude = feature.get("longitude")
        if (
            isinstance(latitude, (int, float))
            and not isinstance(latitude, bool)
            and isinstance(longitude, (int, float))
            and not isinstance(longitude, bool)
        ):
            coordinates.append((float(longitude), float(latitude)))
            continue
        geometry = feature.get("geometry")
        if is_json_object(geometry):
            for longitude, latitude in _geometry_positions(geometry):
                coordinates.append((longitude, latitude))
    return extent_bbox([(lon, lat, lon, lat) for lon, lat in coordinates])


###############################################################################
def _geometry_positions(value: object) -> list[tuple[float, float]]:
    """Extract coordinate pairs from any bounded GeoJSON geometry."""

    geometry = value if is_json_object(value) else {}
    if geometry.get("type") == "GeometryCollection":
        geometries = geometry.get("geometries")
        if not is_json_array(geometries):
            return []
        positions: list[tuple[float, float]] = []
        for item in geometries:
            positions.extend(_geometry_positions(item))
        return positions
    coordinates = geometry.get("coordinates")
    positions: list[tuple[float, float]] = []

    def visit(value: object) -> None:
        if is_json_array(value):
            if (
                len(value) >= 2
                and isinstance(value[0], (int, float))
                and not isinstance(value[0], bool)
                and isinstance(value[1], (int, float))
                and not isinstance(value[1], bool)
            ):
                positions.append((float(value[0]), float(value[1])))
                return
            for item in value:
                visit(item)

    visit(coordinates)
    return positions


###############################################################################
def _summary_text(response: ProviderResponse, summary: dict[str, Any]) -> str:
    count = summary.get("feature_count")
    if response.result_status == "valid_empty":
        return f"Capability '{response.capability_id}' returned no matching data."
    if isinstance(count, int):
        return (
            f"Capability '{response.capability_id}' returned {count} feature(s) "
            f"from provider '{response.provider_id}'."
        )
    return (
        f"Capability '{response.capability_id}' returned a "
        f"{response.result_type} result from provider '{response.provider_id}'."
    )


###############################################################################
def _json_size(value: Any) -> int | None:
    try:
        return len(json.dumps(value, ensure_ascii=False, default=str).encode("utf-8"))
    except TypeError, ValueError:
        return None


###############################################################################
def _duration_ms(started: float) -> int:
    return max(0, int((time.perf_counter() - started) * 1000))


__all__ = ["CapabilityExecutionService", "ToolExecutionContext"]
