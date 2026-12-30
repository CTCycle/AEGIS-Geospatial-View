from __future__ import annotations

from server.domain.agent.capability_route import (
    AgentGoal,
    AgentPhase,
    AgentRunState,
    RequestObligation,
)
from server.domain.agent.tool_result import ToolExecutionMetadata, ToolResult
from server.services.agent.completion import (
    build_completion_summary,
    evidence_coordinates,
    evidence_numbers,
    evidence_utc_offsets,
)
from server.services.agent.final_answer_check import (
    check_final_answer,
    drop_unsupported_time_zone_claims,
    only_omissions,
)


###############################################################################
def test_claiming_two_markers_with_one_committed_is_flagged() -> None:
    violations = check_final_answer(
        "Both markers are now shown on the map.",
        target_names=["Rome"],
        layer_count=1,
        feature_count=1,
    )

    assert len(violations) == 1


###############################################################################
def test_naming_a_non_target_city_is_flagged() -> None:
    violations = check_final_answer(
        "The map now shows Paris with the weather layer.",
        target_names=["Rome"],
        other_places=["Paris"],
        layer_count=1,
        feature_count=1,
    )

    assert any("Paris" in item for item in violations)


###############################################################################
def test_completeness_wording_on_a_partial_result_is_flagged() -> None:
    assert check_final_answer(
        "The request was fully completed.",
        target_names=["Rome"],
        unmet=["render_verified"],
    )
    assert check_final_answer(
        "All done, everything is ready.",
        target_names=["Rome"],
        unmet=["render_verified"],
    )
    assert not check_final_answer(
        "Not completed: the forecast layer is missing.",
        target_names=["Rome"],
        unmet=["render_verified"],
    )


###############################################################################
def test_an_honest_answer_passes_unchanged() -> None:
    assert not check_final_answer(
        "The map shows Rome with one weather layer.",
        target_names=["Rome"],
        other_places=["Paris"],
        layer_count=1,
        feature_count=1,
    )


###############################################################################
def test_marker_claims_use_rendered_features_not_overlays() -> None:
    assert not check_final_answer(
        "The map shows 5 markers for the hospitals.",
        target_names=["Rome"],
        layer_count=1,
        feature_count=5,
    )
    assert not check_final_answer(
        "The map shows 5 markers.",
        target_names=["Rome"],
        layer_count=1,
        feature_count=None,
    )
    assert check_final_answer(
        "Two layers are visible.",
        target_names=["Rome"],
        layer_count=1,
        feature_count=5,
    )


###############################################################################
def test_completeness_wording_passes_when_the_limitation_is_disclosed() -> None:
    assert not check_final_answer(
        "I successfully retrieved data for Paris; Berlin data was unavailable.",
        target_names=["Paris", "Berlin"],
        unmet=["required_data_retrieved"],
    )
    assert not check_final_answer(
        "The request was fully completed.",
        target_names=["Rome"],
    )


###############################################################################
def test_claiming_an_unresolved_target_without_disclosure_is_flagged() -> None:
    claim = "The map now shows the Brandenburg Gate."
    assert check_final_answer(
        claim, target_names=["Berlin"], unresolved_targets=["Brandenburg Gate"]
    )
    assert not check_final_answer(
        "Berlin is shown; the Brandenburg Gate could not be resolved unambiguously.",
        target_names=["Berlin"],
        unresolved_targets=["Brandenburg Gate"],
    )


###############################################################################
def test_an_answer_about_two_places_must_name_both() -> None:
    required = [["Paris", "Paris, France"], ["Berlin", "Berlin, Germany"]]

    assert check_final_answer(
        "The map now shows Paris.",
        target_names=["Paris", "Berlin"],
        required_targets=required,
    )
    assert not check_final_answer(
        "The map now shows Paris and Berlin.",
        target_names=["Paris", "Berlin"],
        required_targets=required,
    )


###############################################################################
def test_map_content_is_not_described_when_no_map_was_verified() -> None:
    claim = "What's on the map: a thermal-anomaly overlay for Portugal."
    assert check_final_answer(claim, target_names=["Portugal"], map_rendered=False)
    assert not check_final_answer(claim, target_names=["Portugal"], map_rendered=None)
    assert not check_final_answer(
        "The map could not be shown, so no overlay was drawn.",
        target_names=["Portugal"],
        map_rendered=False,
    )
    assert not check_final_answer(
        "No fire source is available, and I couldn't get Portugal to draw on the map. "
        "I can still put Portugal on the map.",
        target_names=["Portugal"],
        map_rendered=False,
    )
    assert not check_final_answer(
        "No source provides road noise data, so there's nothing to layer on the map.",
        target_names=[],
        map_rendered=False,
    )


###############################################################################
def test_undelivered_obligations_must_be_disclosed() -> None:
    assert check_final_answer(
        "Lugano is 18.3 °C and Milan 19.4 °C.",
        target_names=["Lugano"],
        undelivered=["the requested map"],
    )
    assert not check_final_answer(
        "Lugano is 18.3 °C, but the map could not be confirmed.",
        target_names=["Lugano"],
        undelivered=["the requested map"],
    )


###############################################################################
def test_cited_values_must_match_the_evidence() -> None:
    evidence = [18.3, 19.4]
    assert check_final_answer(
        "It is 21.7 °C in Lugano.", target_names=[], evidence_numbers=evidence
    )
    assert not check_final_answer(
        "It is 18.3 °C in Lugano.", target_names=[], evidence_numbers=evidence
    )
    # A difference of two retrieved values is supported by them.
    assert not check_final_answer(
        "Milan is 1.1 °C warmer.", target_names=[], evidence_numbers=evidence
    )
    assert check_final_answer(
        "The strongest was magnitude 7.9.", target_names=[], evidence_numbers=[6.1, 5.4]
    )


###############################################################################
def test_a_truncated_layer_must_be_disclosed() -> None:
    assert check_final_answer(
        "The map shows the earthquakes.",
        target_names=[],
        truncations=[(25, 205)],
    )
    assert not check_final_answer(
        "The map shows only the strongest 25 of the earthquakes.",
        target_names=[],
        truncations=[(25, 205)],
    )
    assert not check_final_answer(
        "There were 205 earthquakes; the map shows 25.",
        target_names=[],
        truncations=[(25, 205)],
    )


###############################################################################
def test_a_count_claim_about_the_map_may_not_exceed_what_rendered() -> None:
    kwargs = {"target_names": [], "feature_count": 25, "truncations": [(25, 205)]}
    assert check_final_answer("The map shows all 205 events.", **kwargs)
    assert not check_final_answer("The map shows only 25 of the 205 events.", **kwargs)
    assert not check_final_answer(
        "USGS reported 205 events; the map shows 25.", **kwargs
    )


###############################################################################
def test_a_layer_removal_claim_needs_a_committed_layer_edit() -> None:
    claim = "The radar layer has been removed from the map."
    assert check_final_answer(claim, target_names=[], layer_edits=0)
    assert not check_final_answer(claim, target_names=[], layer_edits=1)
    assert not check_final_answer(
        "No layer was removed.", target_names=[], layer_edits=0
    )
    assert not check_final_answer(claim, target_names=[])
    # A layer that is switched off may be described as hidden.
    hidden = "The recurrence layer is loaded but hidden."
    assert check_final_answer(hidden, target_names=[], layer_edits=0)
    assert not check_final_answer(
        hidden, target_names=[], layer_edits=0, has_hidden_layers=True
    )
    assert check_final_answer(
        claim, target_names=[], layer_edits=0, has_hidden_layers=True
    )


###############################################################################
def test_a_year_in_a_dataset_name_is_not_a_layer_count() -> None:
    assert not check_final_answer(
        "The END-2022 Noise Exposure layer is on the map.",
        target_names=[],
        layer_count=1,
    )


###############################################################################
def test_a_comparison_answer_cites_each_targets_value_or_their_difference() -> None:
    groups = [[9.2, 8.8], [5.9, 6.1]]
    assert check_final_answer(
        "Top results: wind forecast: precipitation 0",
        target_names=[],
        cite_groups=groups,
    )
    assert check_final_answer("Vienna is warmer.", target_names=[], cite_groups=groups)
    assert not check_final_answer(
        "Vienna is 9.2 °C and Prague 5.9 °C.", target_names=[], cite_groups=groups
    )
    assert not check_final_answer(
        "Vienna is warmer by 3.3 °C.", target_names=[], cite_groups=groups
    )
    assert not check_final_answer(
        "The strongest was M 6.1.", target_names=[], cite_groups=[[6.1, 4.0]]
    )
    # Live 2026-12-26: a right answer was replaced for writing its count out.
    assert not check_final_answer(
        "Six pharmacies lie close to a hospital.", target_names=[], cite_groups=[[6.0]]
    )
    assert check_final_answer(
        "Four pharmacies lie close to a hospital.", target_names=[], cite_groups=[[6.0]]
    )


###############################################################################
def test_a_rate_per_place_is_not_a_count_of_places() -> None:
    for text in (
        "Sampled at one point per city.",
        "Two samples for each city.",
        "One value every location.",
    ):
        assert not check_final_answer(text, target_names=[], feature_count=0)
    assert check_final_answer(
        "Two cities are marked.", target_names=[], feature_count=1
    )


###############################################################################
def test_coordinates_of_inspected_records_are_supported_but_invented_ones_are_not() -> (
    None
):
    # S08-T2: the strongest event's position sits under record keys that
    # evidence_numbers skips, so a correct answer was replaced.
    record = {"latitude": 34.9677, "longitude": 142.1175, "magnitude": 6.1}
    state = AgentRunState(
        phase=AgentPhase.RECEIVE_REQUEST,
        request_id="r",
        conversation_id="c",
        user_message="Which one was strongest?",
    )
    state.tool_results.append(
        ToolResult(
            call_id="1",
            tool_name="inspect_evidence",
            status="success",
            summary="Inspected.",
            data={
                "result": {"statistics": {"magnitude": {"max": 6.1, "argmax": record}}}
            },
            metadata=ToolExecutionMetadata(duration_ms=1),
        )
    )
    latitudes, longitudes = evidence_coordinates(state)

    def violations(text: str) -> list[str]:
        return check_final_answer(
            text,
            target_names=[],
            evidence_numbers=[6.1],
            latitudes=latitudes,
            longitudes=longitudes,
        )

    assert not violations("M6.1 at 34.9677° N, 142.1175° E.")
    assert violations("M6.1 at 35.5° N, 142.1175° E.")


###############################################################################
def test_an_unverified_time_zone_difference_is_dropped_and_the_answer_kept() -> None:
    # S02: "Lugano is 0.4 °C warmer" carried a false aside about time zones.
    answer = (
        "Lugano is 0.4 °C warmer. The cities are in different time zones. See the map."
    )

    assert (
        drop_unsupported_time_zone_claims(answer, {3600.0})
        == "Lugano is 0.4 °C warmer. See the map."
    )
    assert drop_unsupported_time_zone_claims(answer, {3600.0, 32400.0}) == answer
    same = "They are not in different time zones."
    assert drop_unsupported_time_zone_claims(same, set()) == same


###############################################################################
def test_identifying_a_record_is_delivered_by_its_evidence() -> None:
    # S08-T2 "Which one was strongest?": no place target, so a correct answer
    # was replaced for not disclosing "the name of the requested place".
    state = AgentRunState(
        phase=AgentPhase.RECEIVE_REQUEST,
        request_id="r",
        conversation_id="c",
        user_message="Which one?",
    )
    state.goal = AgentGoal(
        goal="Which one?",
        task_mode="execute",
        presentation="text",
        operation="inspect_evidence",
        location_mode="none",
        obligations=[
            RequestObligation(
                id="identification", kind="identification", variable="strongest"
            )
        ],
    )
    outcome = lambda: build_completion_summary(state, {}).obligations[0].status  # noqa: E731

    assert outcome() == "unmet"
    state.tool_results.append(
        ToolResult(
            call_id="1",
            tool_name="inspect_evidence",
            status="success",
            summary="Inspected.",
            evidence_refs=["e1"],
            metadata=ToolExecutionMetadata(duration_ms=1),
        )
    )
    assert outcome() == "met"


###############################################################################
def test_named_zones_with_the_same_offset_count_as_one() -> None:
    state = AgentRunState(
        phase=AgentPhase.RECEIVE_REQUEST,
        request_id="r",
        conversation_id="c",
        user_message="Compare.",
    )
    for call, zone in (("1", "Europe/Zurich"), ("2", "Europe/Rome")):
        state.tool_results.append(
            ToolResult(
                call_id=call,
                tool_name="execute_geospatial_capability",
                status="success",
                summary="Done.",
                data={"payload": {"timezone": zone}},
                metadata=ToolExecutionMetadata(duration_ms=1),
            )
        )

    assert len(evidence_utc_offsets(state)) == 1


###############################################################################
def test_cannot_counts_as_disclosure_and_missing_disclosure_is_an_omission() -> None:
    undelivered = ["the requested map"]

    assert not check_final_answer(
        "I can't add a legend to that layer.", target_names=[], undelivered=undelivered
    )
    assert only_omissions(
        check_final_answer(
            "Here is the basemap.", target_names=[], undelivered=undelivered
        )
    )


###############################################################################
def test_pending_render_wording_is_flagged_only_after_a_verified_render() -> None:
    text = "The map is currently awaiting render confirmation."

    assert check_final_answer(text, target_names=[], render_settled=True)
    assert not check_final_answer(text, target_names=[])


###############################################################################
def test_swapped_or_wrong_hemisphere_coordinates_are_rejected() -> None:
    # Live QA 2026-11-18: "Lyon ... 4.8320114° N, 45.7578137° E" passed because
    # both numbers belonged to the place, regardless of axis.
    def lyon(text: str) -> list[str]:
        return check_final_answer(
            text, target_names=[], latitudes=[45.7578137], longitudes=[4.8320114]
        )

    assert lyon("Lyon, France has coordinates 4.8320114° N, 45.7578137° E.")
    assert lyon("Lyon is at latitude 4.83, longitude 45.76.")
    assert lyon("Lyon is at 45.76° S, 4.83° E.")
    assert not lyon("Lyon, France has coordinates 45.7578137° N, 4.8320114° E.")
    assert not lyon("Lyon lies at 45.76 N, 4.83 E (latitude 45.758, longitude 4.832).")
    assert not lyon("Lyon is at roughly 45.75° N, 4.83° E.")  # truncated, not rounded

    def buenos_aires(text: str) -> list[str]:
        return check_final_answer(
            text, target_names=[], latitudes=[-34.6037], longitudes=[-58.3816]
        )

    assert not buenos_aires("Buenos Aires is at 34.6037° S, 58.3816° W.")
    assert not buenos_aires("Buenos Aires: lat -34.60, lon -58.38.")
    assert buenos_aires("Buenos Aires is at 58.3816° S, 34.6037° W.")
    assert buenos_aires("Buenos Aires is at 34.6037° N, 58.3816° W.")


###############################################################################
def test_a_result_extent_with_latitudes_labelled_east_is_rejected() -> None:
    # Live 2026-12-12: "6.87–18.66°E, 37.25–46.94°E" described Italy's quakes.
    state = AgentRunState(
        phase=AgentPhase.RECEIVE_REQUEST,
        request_id="r",
        conversation_id="c",
        user_message="Map earthquakes in Italy this week.",
    )
    state.tool_results.append(
        ToolResult(
            call_id="1",
            tool_name="execute_geospatial_capability",
            status="success",
            summary="69 events.",
            data={"feature_count": 69, "bbox": [6.87, 37.25, 18.66, 46.94]},
            metadata=ToolExecutionMetadata(duration_ms=1),
        )
    )
    latitudes, longitudes = evidence_coordinates(state)

    def violations(text: str) -> list[str]:
        return check_final_answer(
            text, target_names=[], latitudes=latitudes, longitudes=longitudes
        )

    assert violations("The extent spans roughly 6.87–18.66°E, 37.25–46.94°E.")
    assert violations("The extent spans 37.25–40.1°E.")
    assert not violations("The extent spans roughly 6.87–18.66°E, 37.25–46.94°N.")


###############################################################################
def test_coordinate_axes_are_unchecked_without_known_positions() -> None:
    assert not check_final_answer("Somewhere near 4.83° N, 45.76° E.", target_names=[])


###############################################################################
def test_a_figure_from_the_providers_completeness_note_is_supported() -> None:
    # Live 2026-12-06: "complete from about M2.5" was quoted from the USGS note
    # and the answer was replaced as citing an unsupported value.
    state = AgentRunState(
        phase=AgentPhase.RECEIVE_REQUEST,
        request_id="r",
        conversation_id="c",
        user_message="Earthquakes near Lugano this week?",
    )
    state.tool_results.append(
        ToolResult(
            call_id="1",
            tool_name="execute_geospatial_capability",
            status="success",
            summary="No events.",
            data={
                "coverage": {
                    "completeness_note": "Generally complete from about M2.5 in the US.",
                    "label": "USGS event 7000",
                },
                "feature_count": 0,
            },
            metadata=ToolExecutionMetadata(duration_ms=1),
        )
    )

    def violations(text: str) -> list[str]:
        return check_final_answer(
            text, target_names=[], evidence_numbers=evidence_numbers(state)
        )

    assert not violations("The catalog is complete from about magnitude 2.5.")
    assert violations("The catalog is complete from about magnitude 7000.5.")


###############################################################################
def test_a_pollutant_name_before_layer_is_not_a_layer_count() -> None:
    # Live 2026-12-12: "a graduated PM2.5 layer" was read as "5 layer".
    text = "Both points are mapped with a graduated PM2.5 layer."
    assert not check_final_answer(text, target_names=[], layer_count=2)
    assert check_final_answer("The map shows 5 layers.", target_names=[], layer_count=2)


###############################################################################
def test_a_place_in_a_model_declared_id_is_not_reported_as_undelivered() -> None:
    # "Not delivered: roads data for Milan; the requested milan."
    state = AgentRunState(
        phase=AgentPhase.RECEIVE_REQUEST,
        request_id="r",
        conversation_id="c",
        user_message="Compare.",
    )
    state.goal = AgentGoal(
        goal="Compare.",
        task_mode="execute",
        presentation="map",
        operation="request_provider_data",
        location_mode="target",
        obligations=[
            RequestObligation(
                id="analysis:milan",
                kind="analysis",
                target_ids=["Milan"],
                variable="comparison",
            )
        ],
    )

    outcome = build_completion_summary(state, {}).obligations[0]

    assert outcome.label == "the requested comparison"


###############################################################################
def test_missing_data_is_told_apart_from_data_never_requested() -> None:
    # "The data lookups didn't return usable results", though none was made.
    state = AgentRunState(
        phase=AgentPhase.RECEIVE_REQUEST,
        request_id="r",
        conversation_id="c",
        user_message="Show restaurants in Zurich.",
    )
    state.goal = AgentGoal(
        goal="Show restaurants in Zurich.",
        task_mode="execute",
        presentation="map",
        operation="show",
        location_mode="target",
        obligations=[
            RequestObligation(
                id="data:zurich",
                kind="data",
                target_ids=["Zurich"],
                variable="restaurants",
            )
        ],
    )

    assert "data_requests" in build_completion_summary(state, {}).model_view()
    state.tool_results.append(
        ToolResult(
            call_id="1",
            tool_name="execute_geospatial_capability",
            status="failed",
            summary="The provider timed out.",
            metadata=ToolExecutionMetadata(duration_ms=1),
        )
    )
    assert "data_requests" not in build_completion_summary(state, {}).model_view()


###############################################################################
def test_imagery_that_never_loaded_is_not_reported_as_received() -> None:
    kwargs = {"target_names": [], "map_rendered": False, "imagery_unloaded": True}
    for text in (
        "The layer failed to load. The data itself was retrieved successfully for Paris.",
        "The layer could not load, but I successfully retrieved the data.",
    ):
        assert check_final_answer(text, **kwargs)
        assert not check_final_answer(text, target_names=[], map_rendered=False)
    for text in (
        "The noise layer could not load, so no data was received for Paris.",
        "The noise imagery could not be retrieved from the EEA service.",
        "The noise layer failed to load (HTTP 502). Try again later.",
    ):
        assert not check_final_answer(text, **kwargs)


###############################################################################
def test_failed_imagery_map_says_no_data_was_received() -> None:
    state = AgentRunState(
        request_id="r",
        conversation_id="c",
        phase=AgentPhase.ROUTE_REQUEST,
        user_message="road noise in Paris",
        render_retry_exhausted=True,
    )

    def execute(result_type: str) -> ToolResult:
        return ToolResult(
            call_id=result_type,
            tool_name="execute_geospatial_capability",
            status="success",
            summary="ok",
            data={"result_type": result_type},
            metadata=ToolExecutionMetadata(duration_ms=1),
        )

    state.tool_results.append(execute("raster"))
    assert "no data was received" in build_completion_summary(state, {}).disclosure()
    state.tool_results.append(execute("features"))
    assert "no data" not in build_completion_summary(state, {}).disclosure()


###############################################################################
def test_records_said_to_be_left_out_are_not_map_claims() -> None:
    kwargs = {"target_names": [], "feature_count": 181}
    for text in (
        "The map shows 120 stop records, with 199 features outside the area removed.",
        "The map leaves out nothing else: I excluded 199 features beyond the city.",
        "The layer plots 120 stop records, with 199 features outside the area removed.",
    ):
        assert not check_final_answer(text, layer_edits=0, **kwargs)
    assert check_final_answer("I removed the stops layer.", layer_edits=0, **kwargs)
    assert check_final_answer(
        "The map shows 199 features, with 5 records removed.", **kwargs
    )


###############################################################################
def test_a_kelvin_scale_supports_its_celsius_values() -> None:
    # Live 2026-12-28: a correct reading of the 200-350 K legend was rejected
    # because "−73 °C" was read as 73 and kelvin was never converted.
    state = AgentRunState(
        request_id="kelvin",
        conversation_id="kelvin",
        user_message="Show the land surface temperature and explain the colours",
        phase="update_state",
    )
    state.tool_results.append(
        ToolResult(
            call_id="1",
            tool_name="execute_geospatial_capability",
            status="success",
            summary="Raster.",
            data={"map_legend": {"units": "K", "min": 200.0, "max": 350.0}},
            metadata=ToolExecutionMetadata(duration_ms=1),
        )
    )

    def violations(text: str) -> list[str]:
        return check_final_answer(
            text, target_names=[], evidence_numbers=evidence_numbers(state)
        )

    assert not violations("It runs from 200 K (−73 °C) to 350 K (77 °C, 170 °F).")
    assert violations("It runs from 200 K (73 °C) to 350 K.")
    assert violations("It runs from −73 °C to 91 °C.")


###############################################################################
def test_a_typographic_minus_is_read_as_a_negative_value() -> None:
    assert not check_final_answer(
        "Oslo is −5.2 °C.",
        target_names=[],
        evidence_numbers=[-5.2],
        cite_groups=[[-5.2]],
    )
    assert check_final_answer(
        "Oslo is −5.2 °C.", target_names=[], evidence_numbers=[5.2]
    )


###############################################################################
def test_a_number_ending_one_line_does_not_count_the_next_lines_noun() -> None:
    kwargs = {"target_names": [], "layer_count": 1, "feature_count": 10}

    assert not check_final_answer("- Italy: 14\n\nThe map layer is drawn.", **kwargs)
    assert check_final_answer("The map has 14 map layers.", **kwargs)


###############################################################################
def test_a_year_or_a_layers_source_count_is_not_a_map_count() -> None:
    kwargs = {"target_names": [], "feature_count": 10, "truncations": [(10, 117)]}

    assert not check_final_answer(
        "The map shows hotspots for 22–28 Dec 2026, from EMSC observations: "
        "10 of 117 cells.",
        **kwargs,
    )
    assert not check_final_answer(
        "The map shows a heatmap based on 414 EMSC-recorded earthquakes. "
        "It has the top 10 of 117 cells.",
        cell_counts=[414],
        **kwargs,
    )
    assert check_final_answer(
        "The map shows 1,414 earthquakes. These are the top 10 of 117.",
        cell_counts=[414],
        **kwargs,
    )


###############################################################################
def test_records_drawn_as_one_layer_are_not_that_many_layers() -> None:
    # Live 2026-12-30: "The map shows all 40 as one layer" was read as 40 layers.
    kwargs = {"target_names": [], "layer_count": 1, "feature_count": 40}

    assert not check_final_answer("The map shows all 40 as one layer.", **kwargs)
    assert check_final_answer("The map shows all 40 as two layers.", **kwargs)


###############################################################################
def test_a_signed_longitude_keeps_its_hemisphere() -> None:
    kwargs = {"target_names": [], "latitudes": [37.5], "longitudes": [-3.5, 26.5]}

    for text in (
        "Spain (\u22124 to \u22123°E)",
        "Spain (-4–-3°E)",
        "Spain (-3.5°W)",
        "Crete (26-27°E)",
    ):
        assert not check_final_answer(text, **kwargs)
    for text in ("Spain (4 to 3°E)", "Spain (3.5°E)", "Crete (-26.5°E)"):
        assert check_final_answer(text, **kwargs)


###############################################################################
def test_a_bound_the_user_stated_is_repeated_but_not_measured() -> None:
    kwargs = {
        "target_names": [],
        "evidence_numbers": [12.0, 14.0],
        "stated_numbers": [30.0],
    }

    assert not check_final_answer("No areas above 30 °C were found.", **kwargs)
    assert check_final_answer("It is 30 °C in Seville.", **kwargs)
    assert check_final_answer("No areas above 35 °C were found.", **kwargs)


###############################################################################
def test_a_missing_truncation_note_is_an_omission_not_a_false_claim() -> None:
    omitted = check_final_answer(
        "The map shows the wettest points.", target_names=[], truncations=[(10, 354)]
    )

    assert only_omissions(omitted)
    assert not only_omissions(
        check_final_answer(
            "The map shows 354 points.",
            target_names=[],
            feature_count=10,
            truncations=[(10, 354)],
        )
    )
