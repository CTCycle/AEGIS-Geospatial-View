from server.services.agent.context_assembler import AgentContextAssembler
from server.services.agent.agent_state_factory import AgentStateFactory
from server.services.agent.instruction_state import ConversationInstructionService
from server.domain.llm.types import ModelContextProfile
from server.services.llm.context_budget import estimate_json_tokens


###############################################################################
class _ExplicitProfileResolver:
    # -------------------------------------------------------------------------
    def resolve(self, provider: str, model: str) -> ModelContextProfile:  # noqa: ARG002
        if model == "4k-local":
            return ModelContextProfile(
                provider=provider,
                model=model,
                context_window_tokens=4096,
                maximum_output_tokens=512,
                default_output_reserve=512,
                metadata_source="provider_metadata",
            )
        return ModelContextProfile(
            provider=provider,
            model=model,
            context_window_tokens=1_048_576,
            maximum_output_tokens=8192,
            default_output_reserve=8192,
            metadata_source="provider_metadata",
        )


###############################################################################
def _messages(count: int) -> list[dict]:
    return [
        {
            "id": i,
            "turn_index": i,
            "role": "user" if i % 2 else "assistant",
            "content": f"message {i} " + "x" * 500,
        }
        for i in range(1, count + 1)
    ]


###############################################################################
def test_known_model_profiles_drive_compaction_without_unknown_fallback() -> None:
    assembler = AgentContextAssembler(_ExplicitProfileResolver())
    messages = _messages(80)
    kwargs = {
        "current_user_message": "Current request",
        "messages": messages,
        "directives": [],
        "task_state": {"current_task_id": "task-1"},
        "map_memory": {},
    }
    small = assembler.assemble(provider="ollama", model="4k-local", **kwargs)
    large = assembler.assemble(provider="google", model="gemini-2.5-flash", **kwargs)
    assert len(small.recent_messages) < len(large.recent_messages)
    assert small.current_user_message == "Current request"
    assert small.summary is not None
    assert small.omitted_message_ids


###############################################################################
def test_durable_instruction_is_scoped_and_deduplicated() -> None:
    service = ConversationInstructionService()
    first = service.apply_user_message(
        [], "For this conversation, always use satellite imagery.", 1
    )
    unchanged = service.apply_user_message(first, "Show Rome.", 2)
    repeated = service.apply_user_message(
        unchanged, "For this conversation, always use satellite imagery.", 3
    )
    assert len(service.active(repeated)) == 1
    assert service.active(repeated)[0].source_turn_index == 1
    assert service.active([]) == []


###############################################################################
def test_policy_constraints_are_hydrated_into_native_state() -> None:
    constraints = {
        "allowed_tool_names": ["discover_geospatial_capabilities"],
        "completion_requirements": ["resolved_location"],
    }
    package = AgentContextAssembler(_ExplicitProfileResolver()).assemble(
        provider="ollama",
        model="4k-local",
        current_user_message="Show traffic in Rome.",
        messages=[],
        directives=[],
        task_state={},
        map_memory={},
        policy_constraints=constraints,
    )

    state = AgentStateFactory.create(
        request_id="request-1",
        conversation_id="conversation-1",
        user_message="Show traffic in Rome.",
        context_package=package,
    )

    assert package.policy_constraints == constraints
    assert state.policy_constraints == constraints


###############################################################################
def test_later_conflicting_instruction_supersedes_prior_directive() -> None:
    service = ConversationInstructionService()
    directives = service.apply_user_message(
        [], "From now on, use satellite imagery.", 1
    )
    directives = service.apply_user_message(
        directives, "From now on, do not use satellite imagery.", 2
    )
    assert len(service.active(directives)) == 1
    assert service.active(directives)[0].source_turn_index == 2
    assert any(item.status == "superseded" for item in directives)


###############################################################################
def test_oversized_newest_history_is_compacted_without_losing_location_state() -> None:
    location = {"active_location": {"name": "Rome", "lat": 41.9, "lon": 12.5}}
    package = AgentContextAssembler(_ExplicitProfileResolver()).assemble(
        provider="ollama",
        model="4k-local",
        current_user_message="Zoom there",
        messages=[{"id": 1, "turn_index": 1, "role": "user", "content": "x" * 100_000}],
        directives=[],
        task_state={},
        map_memory=location,
    )
    assert package.recent_messages == []
    assert package.omitted_message_ids == [1]
    assert package.map_memory == location
    assert estimate_json_tokens(package.model_dump(mode="json")) < 3072


###############################################################################
def test_active_overlay_identity_survives_context_bounding() -> None:
    package = AgentContextAssembler(_ExplicitProfileResolver()).assemble(
        provider="opencode-go",
        model="deepseek-v4.1-flash",
        current_user_message="Remove the earthquake layer.",
        messages=[],
        directives=[],
        task_state={},
        map_memory={
            "active_visualization": {
                "overlay_collection": {
                    "revision": 1,
                    "instances": [
                        {
                            "instance_id": "evidence:usgs:earthquakes",
                            "capability_id": "usgs_earthquakes",
                            "descriptor": {"label": "USGS Earthquakes"},
                            "visible": True,
                            "opacity": 1.0,
                            "payload": {"features": ["large renderer payload"]},
                        },
                        {
                            "instance_id": "evidence:gibs:rain",
                            "capability_id": "fixture_rain",
                            "descriptor": {
                                "label": "Rain rate",
                                "legend": {
                                    "kind": "continuous",
                                    "title": "Rain rate",
                                    "units": "mm/h",
                                    "entries": [
                                        {
                                            "color": f"#0000{value:02x}",
                                            "value": value,
                                            "label": str(value),
                                        }
                                        for value in range(1, 40)
                                    ],
                                },
                            },
                        },
                    ],
                }
            }
        },
    )

    collection = package.map_memory["active_visualization"]["overlay_collection"]
    assert collection == {
        "revision": 1,
        "instances": [
            {
                "instance_id": "evidence:usgs:earthquakes",
                "capability_id": "usgs_earthquakes",
                "label": "USGS Earthquakes",
                "visible": True,
                "opacity": 1.0,
            },
            {
                "instance_id": "evidence:gibs:rain",
                "capability_id": "fixture_rain",
                "label": "Rain rate",
                "visible": True,
                "opacity": 1.0,
                # The full legend stays out of context; only its range and a few
                # colours remain.
                "legend_summary": {
                    "title": "Rain rate",
                    "units": "mm/h",
                    "kind": "continuous",
                    "min": 1.0,
                    "max": 39.0,
                    "colors": [
                        {"value": 1.0, "color": "#000001"},
                        {"value": 11.0, "color": "#00000b"},
                        {"value": 20.0, "color": "#000014"},
                        {"value": 29.0, "color": "#00001d"},
                        {"value": 39.0, "color": "#000027"},
                    ],
                },
            },
        ],
    }


###############################################################################
def test_oversized_history_item_does_not_hide_smaller_relevant_messages() -> None:
    package = AgentContextAssembler(_ExplicitProfileResolver()).assemble(
        provider="ollama",
        model="4k-local",
        current_user_message="Use the earlier location.",
        messages=[
            {"id": 1, "turn_index": 1, "role": "user", "content": "Rome"},
            {
                "id": 2,
                "turn_index": 2,
                "role": "assistant",
                "content": "x" * 100_000,
            },
            {
                "id": 3,
                "turn_index": 3,
                "role": "user",
                "content": "Keep the previous scope.",
            },
        ],
        directives=[],
        task_state={},
        map_memory={},
    )

    assert package.included_message_ids == [1, 3]
    assert package.omitted_message_ids == [2]


###############################################################################
def test_unknown_model_history_is_bounded_and_excludes_renderer_payloads() -> None:
    for turns in (10, 25, 50):
        messages = _messages(turns)
        for message in messages:
            message["tool_payload"] = {"features": ["geometry" * 10_000]}
            message["map_session"] = {"geometry": "coordinates" * 10_000}
        package = AgentContextAssembler().assemble(
            provider="unknown",
            model="unknown",
            current_user_message="Back to Rome",
            messages=messages,
            directives=[],
            task_state={},
            map_memory={},
        )
        assert estimate_json_tokens(package.model_dump(mode="json")) < 16_384
        assert all(
            "tool_payload" not in item and "map_session" not in item
            for item in package.recent_messages
        )
        assert package.relevant_tool_outcomes == []
