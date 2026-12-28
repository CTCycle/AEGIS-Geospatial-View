"""When a run stops or continues, judged from its state and latest results."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Literal, cast

from server.common.typing import is_json_array, is_json_object, json_array, json_object
from server.domain.agent.capability_route import (
    AgentRunState,
    CapabilityRoute,
    LoopDecision,
)
from server.domain.agent.decision import normalize_clarification_options
from server.domain.agent.presentation_contract import CompletionSummary
from server.domain.agent.tool_result import ToolExecutionMetadata, ToolResult
from server.services.agent.tool_executor import UNSUPPORTED_CODES
from server.services.agent.completion import (
    RASTER_ONLY_CODE,
    describe_requirements,
    served_source_labels,
)
from server.services.agent.tool_registry import route_target_location_available
from server.services.agent.run_obligations import (
    DISCOVERY_TOOLS,
    completion_checks,
    pending_native_requirements,
    tools_closing_requirements,
)
from server.services.agent.answer_text import limitation_disclosure

# Failures caused by the external source rather than by the call itself.
_PROVIDER_FAILURE_TYPES = frozenset(
    {"timeout", "rate_limit", "provider_unavailable", "provider_malformed_response"}
)

# Transient source failures that earn one retry before the target is failed.
_TRANSIENT_FAILURE_TYPES = frozenset({"timeout", "rate_limit"})

# Failures of the source itself, which no rewording of the call would fix.
_SOURCE_FAILURE_TYPES = frozenset(
    {"provider_unavailable", "provider_malformed_response", "authentication"}
)

# The diagnostic suffix capability execution adds to provider failures.
_FAILURE_DIAGNOSTIC = re.compile(
    r"\s*\(failure class: [^;)]*; (?P<attempts>\d+) attempt\(s\)\)"
)


###############################################################################
def evaluate_stop(
    state: AgentRunState,
    results: list[ToolResult],
    *,
    max_consecutive_tool_failures: int,
    max_validation_corrections: int,
    max_discovery_attempts: int,
) -> tuple[str, str] | None:
    if state.prepared_map_session is not None:
        return (
            "awaiting_render",
            "The map candidate is awaiting render acknowledgment.",
        )
    # Each invalid call returns a correction; stop only once the model has
    # used every allowed correction and is still calling tools invalidly.
    if state.validation_corrections > max_validation_corrections:
        return _invalid_call_stop(state)
    actionable_recovery = any(
        result.error is not None
        and result.error.recovery
        in {
            "correct_arguments",
            "retry_transport",
            "choose_alternate_tool",
            "replan",
        }
        for result in results
    )
    # A coverage rejection asks the user only when nothing else in the batch
    # succeeded and the run holds no data yet; otherwise an in-coverage
    # alternative is in hand.
    data_in_hand = any(
        result.tool_name == "execute_geospatial_capability"
        and result.status in {"success", "partial"}
        for result in state.tool_results
    )
    alternative_succeeded = data_in_hand or any(
        result.status != "failed" for result in results
    )
    # An unresolvable extra place (a model lookup of "Italian regions"
    # beside "Italy") asks nothing once every route target is resolved:
    # the request is answerable without it.
    locations_settled = route_target_location_available(state)
    asking = next(
        (
            result
            for result in results
            if result.error is not None
            and result.error.recovery == "request_user_input"
            and not (result.error.code == "policy_rejection" and alternative_succeeded)
            and not (
                result.tool_name == "resolve_geospatial_location" and locations_settled
            )
        ),
        None,
    )
    if asking is not None and asking.error is not None:
        options = asking.data.get("options") if isinstance(asking.data, dict) else None
        state.clarification_options = normalize_clarification_options(
            cast("list[Any]", options) if isinstance(options, list) else None
        )
        return "clarification_required", asking.error.message
    if _render_recovery_requires_map_action(state, results):
        return (
            "no_progress",
            "The map could not be corrected after it failed its display check.",
        )
    uncovered_date = next(
        (
            result
            for result in results
            if result.tool_name == "execute_geospatial_capability"
            and result.status == "valid_empty"
            and result.metadata.coverage is not None
            and result.metadata.coverage.get("temporal_scope_satisfied") is False
            and result.metadata.coverage.get("latest_available_date")
        ),
        None,
    )
    if uncovered_date is not None:
        # The layer publishes no imagery for the requested day; no other
        # call can satisfy that day, so the provider's disclosure is final.
        # Name the layer: another sensor may well have imagery that day.
        layer = uncovered_date.metadata.capability_label
        source = CompletionSummary(
            unserved_sources=list(state.unserved_source_names),
            served_sources=served_source_labels(state),
        ).source_sentence()
        return (
            "insufficient_evidence",
            (f"{source} " if source else "")
            + (
                f"{layer} has no imagery for the requested date."
                if layer
                else "The requested date has no imagery."
            )
            + empty_result_note(state),
        )
    raster_only = next(
        (
            result.error.message
            for result in results
            if result.error is not None
            and result.error.code == RASTER_ONLY_CODE
            and result.error.recovery == "terminal"
        ),
        None,
    )
    if raster_only is not None:
        # No capability can supply records the request needs: answer now.
        return "insufficient_evidence", raster_only
    if any(result.status != "failed" for result in results):
        if (
            all(result.status == "valid_empty" for result in results)
            and not state.capability_ids
            and state.discovery_attempts >= max_discovery_attempts
            # Data another source did return is still mapped and answered.
            and not data_in_hand
            and not (
                state.goal is not None
                and state.goal.operation == "discover_available_map_data"
            )
        ):
            failure = _last_provider_failure(state)
            if failure is not None and failure.error is not None:
                return (
                    "insufficient_evidence",
                    f"{provider_failure_subject(failure.metadata)} "
                    f"{provider_failure_clause(failure.error.message)}, "
                    "and no alternative capability matched the request after discovery.",
                )
            explanation = next(
                (
                    str(result.summary)
                    for result in reversed(state.tool_results)
                    if result.tool_name == "discover_geospatial_capabilities"
                    and isinstance(result.data, dict)
                    and result.data.get("diagnostics")
                ),
                None,
            )
            return (
                "insufficient_evidence",
                "No supported capability matched the request after discovery."
                + (f" {explanation}" if explanation else ""),
            )
        return None
    if results and all(result.status == "failed" for result in results):
        if state.consecutive_tool_failures >= max_consecutive_tool_failures:
            return "failed", limitation_disclosure(
                state,
                "The agent stopped after repeated tool failures."
                + empty_result_note(state),
            )
        if actionable_recovery or (
            data_in_hand
            and all(
                result.error is not None and result.error.code == "policy_rejection"
                for result in results
            )
        ):
            return None
        return "failed", "The requested tool could not complete successfully."
    return None


###############################################################################
def _invalid_call_stop(state: AgentRunState) -> tuple[str, str]:
    """Classify a stop on repeated invalid calls and say so honestly.

    Values outside a declared range cannot be corrected into a valid call,
    so the request is unsupported.  Any other repeated invalid call means
    valid tools and arguments existed and the model did not produce them.
    """

    impossible: list[str] = []
    for result in reversed(state.tool_results):
        if result.status != "failed":
            break
        issues = result.data.get("issues") if is_json_object(result.data) else None
        for issue in issues if is_json_array(issues) else []:
            if is_json_object(issue) and issue.get("code") in UNSUPPORTED_CODES:
                message = str(issue.get("message") or "")
                if message and message not in impossible:
                    impossible.append(message)
    if impossible:
        text = (
            "That request cannot be satisfied as stated: "
            + " ".join(impossible[:3])
            + " Ask again with a value inside the valid range."
        )
        return "unsupported_request", limitation_disclosure(state, text)
    last = state.tool_results[-1] if state.tool_results else None
    if (
        last is not None
        and last.error is not None
        and last.error.code == "targets_not_in_view"
    ):
        return "model_incapable", limitation_disclosure(
            state,
            "The map could not be fitted to show every requested place, "
            "so the request was not completed.",
        )
    text = (
        "The model repeatedly issued invalid tool calls even though valid "
        "tools and arguments were available, so the request was not completed."
    )
    return "model_incapable", limitation_disclosure(state, text)


###############################################################################
def evaluate_text_stop(
    state: AgentRunState,
    route: CapabilityRoute,
    text: str,
    *,
    available_tools: list[str] | None = None,
) -> tuple[str, str] | None:
    if route.task_mode == "clarify":
        state.clarification_options = list(route.clarification_options)
        return "clarification_required", text
    if state.prepared_map_session is not None:
        return "awaiting_render", text
    if text:
        tools = list(available_tools or [])
        pending = pending_native_requirements(state)
        if "location_resolved" in pending and not state.location_refs and "?" in text:
            # No place was given (for example "Show it" in a new chat): asking
            # which place or data to show is a clarification, not a stall.
            return "clarification_required", text
        if pending:
            # A correction only helps when an exposed tool can close the
            # gap; otherwise the answer is the truthful partial outcome.
            return (
                "no_progress"
                if tools_closing_requirements(pending, tools)
                else "insufficient_evidence",
                text,
            )
        if route.presentation in {"map", "both"}:
            # A verified render closes the presentation requirement.  The
            # finalization-only model call after a render acknowledgement
            # must be able to terminate successfully instead of being
            # mistaken for another no-progress map response.
            if state.render_verified:
                return "goal_satisfied", text
            return "no_progress" if tools else "insufficient_evidence", text
        return "goal_satisfied", text
    return None


###############################################################################
def _render_recovery_requires_map_action(
    state: AgentRunState,
    results: list[ToolResult],
) -> bool:
    """Require a new map candidate after a browser render failure."""

    return (
        not state.render_verified
        and state.prepared_map_session is None
        and _first_render_failure(state) is not None
        and not any(
            result.tool_name == "apply_map_plan" and result.status == "success"
            for result in results
        )
    )


###############################################################################
def _first_render_failure(state: AgentRunState) -> Any | None:
    """Return the first bounded render failure for this run.

    Later observations may be generic follow-on validation failures. They
    must not replace the first decisive cause in recovery instructions or
    terminal text; the checkpoint retains the bounded chronological list.
    """

    for observation in state.render_observations:
        if observation.status == "failed":
            return observation
    return None


###############################################################################
def render_retry_blocked(state: AgentRunState, fingerprint: str) -> bool:
    failures = [
        observation
        for observation in state.render_observations
        if observation.status == "failed"
        and observation.action_fingerprint == fingerprint
    ]
    recorded = state.failed_render_fingerprints.get(fingerprint, 0)
    timeouts = sum(1 for item in failures if item.failure_code == "render_timeout")
    if failures and timeouts == len(failures):
        return timeouts >= 2
    return bool(failures) or recorded >= 1


###############################################################################
def no_progress_correction(
    state: AgentRunState, tool_names: list[str]
) -> dict[str, Any]:
    pending = pending_native_requirements(state)
    render_failure = _first_render_failure(state)
    if render_failure is not None:
        return {
            "observation_type": "failed_render_recovery",
            "status": "action_required",
            "pending_requirements": pending,
            "failure_code": render_failure.failure_code,
            "failure_stage": render_failure.failure_stage,
            "failure_summary": render_failure.failure_summary,
            "failed_action_fingerprint": render_failure.action_fingerprint,
            "message": (
                "The map was prepared, but the retrieved data does not satisfy "
                "the request, so rendering again cannot fix it. Do not swap in "
                "a different dataset for the one requested; tell the user what "
                "is missing and any latest-available date the tool reported."
                if render_failure.failure_stage == "backend_validation"
                else "The browser did not confirm the previous map in time. Re-issue "
                "the same map plan once, keeping every requested layer; if it "
                "times out again, simplify the plan."
                if render_failure.failure_code == "render_timeout"
                and not render_retry_blocked(
                    state, str(render_failure.action_fingerprint or "")
                )
                else "The previous map action failed browser rendering. Do not "
                "repeat its action fingerprint; issue a materially revised "
                "map plan or choose a supported renderable source."
            ),
        }
    correction: dict[str, Any] = {
        "observation_type": "pending_requirements",
        "status": "action_required",
        "pending_requirements": pending,
        "message": (
            "The response did not complete the deterministic completion "
            "contract. Select and execute the next required tool action."
        ),
    }
    closing = tools_closing_requirements(pending, tool_names)
    if closing:
        correction["tools_that_close_pending"] = closing
    if state.evidence_refs:
        correction["evidence_refs"] = list(state.evidence_refs[-4:])
    return correction


###############################################################################
def progress_signature(state: AgentRunState) -> str:
    checks = completion_checks(state)
    usable = [
        result
        for result in state.tool_results
        if result.status in {"success", "partial"}
    ]
    payload = {
        "locations": sorted(state.location_refs),
        "evidence": sorted(
            {
                ref
                for result in usable
                if result.tool_name != "inspect_evidence"
                for ref in result.evidence_refs
            }
        ),
        "inspected": sorted(
            {
                ref
                for result in usable
                if result.tool_name == "inspect_evidence"
                for ref in result.evidence_refs
            }
        ),
        "described": sorted(
            {
                str(result.metadata.capability_id)
                for result in usable
                if result.tool_name == "describe_geospatial_capability"
            }
        ),
        "discovered": sorted(_discovered_entries(usable)),
        "capabilities": sorted(state.capability_ids),
        "excluded": sorted(state.excluded_capability_ids),
        "satisfied": sorted(name for name, value in checks.items() if value),
        "map": [
            state.prepared_map_session.session_id
            if state.prepared_map_session is not None
            else None,
            state.render_verified,
        ],
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


###############################################################################
def _discovered_entries(results: list[ToolResult]) -> set[str]:
    entries: set[str] = set()
    for result in results:
        if result.tool_name not in DISCOVERY_TOOLS:
            continue
        data = json_object(result.data)
        entries.add(f"cursor:{data.get('next_cursor')}")
        for key in ("capabilities", "items", "layers"):
            for item in json_array(data.get(key)):
                record = json_object(item)
                entries.add(
                    str(
                        record.get("id")
                        or record.get("capability_id")
                        or record.get("layer_id")
                        or item
                    )
                )
    return entries


###############################################################################
def apply_result(state: AgentRunState, result: ToolResult, target: str = "") -> None:
    if not any(item.call_id == result.call_id for item in state.tool_results):
        state.tool_results.append(result)
    if result.status == "failed":
        state.consecutive_tool_failures += 1
        transient_exhausted = False
        if (
            result.error is not None
            and result.error.error_type in _TRANSIENT_FAILURE_TYPES
            and result.tool_name == "execute_geospatial_capability"
            and result.metadata.capability_id
        ):
            # A rate limit or timeout is retried once for the same source
            # and target; a repeat fails that target's data for good.
            key = f"{result.metadata.capability_id}|{target}"
            state.transient_failures[key] = state.transient_failures.get(key, 0) + 1
            if state.transient_failures[key] <= 1:
                return
            transient_exhausted = True
            if target:
                state.failed_data_targets[target] = result.metadata.capability_id
        if result.tool_name == "execute_geospatial_capability" and (
            transient_exhausted
            or (
                result.error is not None
                and result.error.recovery in {"choose_alternate_tool", "replan"}
            )
        ):
            capability_id = result.metadata.capability_id
            if (
                target
                and target not in state.unavailable_targets
                and result.error is not None
                and (
                    transient_exhausted
                    or result.error.error_type in _SOURCE_FAILURE_TYPES
                )
            ):
                state.unavailable_targets.append(target)
            if capability_id and capability_id not in state.excluded_capability_ids:
                state.excluded_capability_ids.append(capability_id)
            # Re-open the discovery boundary after a provider/capability
            # failure.  Keeping only the failed ID would prevent the
            # model from selecting an equivalent source.  A rejection that
            # names the covering source hands over to that one directly.
            substitution = json_object(json_object(result.data).get("substitution"))
            alternative_id = str(substitution.get("alternative_id") or "")
            state.capability_ids = [alternative_id] if alternative_id else []
        return
    if (
        result.tool_name == "execute_geospatial_capability"
        and result.status == "valid_empty"
    ):
        # An empty result is a useful observation, but it must not lock
        # the next decision to the same shortlist.  Re-open capability
        # discovery while retaining exclusions and the bounded result
        # observation so the model can broaden the query or select an
        # alternate source.
        state.capability_ids = []
    state.consecutive_tool_failures = 0
    for evidence_ref in result.evidence_refs:
        if evidence_ref not in state.evidence_refs:
            state.evidence_refs.append(evidence_ref)


###############################################################################
def loop_decision(
    reason: str,
    status: Literal["continue", "terminal"],
) -> LoopDecision:
    if status == "continue":
        return LoopDecision.CONTINUE
    if reason == "clarification_required":
        return LoopDecision.REQUEST_CLARIFICATION
    if reason == "awaiting_render":
        return LoopDecision.AWAIT_RENDER
    if reason == "cancelled":
        return LoopDecision.CANCEL
    if reason == "superseded":
        return LoopDecision.SUPERSEDE
    if reason == "goal_satisfied":
        return LoopDecision.COMPLETE
    return LoopDecision.FAIL


###############################################################################
def empty_result_note(state: AgentRunState) -> str:
    """Carry a provider's own explanation of an empty result into the stop text."""

    warnings = next(
        (
            result.metadata.warnings
            for result in reversed(state.tool_results)
            if result.status == "valid_empty" and result.metadata.warnings
        ),
        list[str](),
    )
    return f" The provider reported: {' '.join(warnings)}" if warnings else ""


###############################################################################
def _last_provider_failure(state: AgentRunState) -> ToolResult | None:
    return next(
        (
            result
            for result in reversed(state.tool_results)
            if result.status == "failed"
            and result.error is not None
            and result.error.error_type in _PROVIDER_FAILURE_TYPES
            and result.metadata.provider_id
        ),
        None,
    )


###############################################################################
def provider_failure_subject(metadata: ToolExecutionMetadata) -> str:
    if metadata.capability_label:
        return f"The {metadata.capability_label} source"
    return f"The {metadata.provider_id} provider"


###############################################################################
def provider_failure_clause(message: str) -> str:
    # "The provider did not respond ... (failure class: x; 3 attempt(s))"
    # -> "did not respond ... after 3 attempts"; the class is for the model.
    diagnostic = _FAILURE_DIAGNOSTIC.search(message)
    clause = _FAILURE_DIAGNOSTIC.sub("", message).strip().rstrip(".").strip()
    attempts = int(diagnostic.group("attempts")) if diagnostic else 1
    if attempts > 1:
        clause = f"{clause} after {attempts} attempts"
    prefix = "The provider "
    if clause.startswith(prefix):
        return clause[len(prefix) :]
    return f"failed ({clause})"


###############################################################################
def preserve_render_failure_cause(state: AgentRunState, text: str, reason: str) -> str:
    if reason in {"awaiting_render", "goal_satisfied"} or state.render_verified:
        return text
    observation = _first_render_failure(state)
    if observation is None:
        return text
    marker = "The map was not updated"
    if marker in text:
        return text
    summary = (
        observation.failure_summary or "The renderer did not verify the prepared map."
    )
    failed_checks = "Required map completion checks failed: "
    if summary.startswith(failed_checks):
        # Backend validation names internal obligations; users need the
        # meaning, while the run trace keeps the exact codes.
        names = [item.strip() for item in summary[len(failed_checks) :].split(",")]
        summary = describe_requirements([item for item in names if item]) + "."
        summary = summary[:1].upper() + summary[1:]
    suffix = f"{marker}: {summary}"
    if state.active_map_session is not None:
        suffix += " The previous map is still shown."
    return f"{text.rstrip()}\n\n{suffix}" if text.strip() else suffix
