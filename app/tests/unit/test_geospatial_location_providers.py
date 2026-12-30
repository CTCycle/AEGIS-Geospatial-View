from __future__ import annotations
from datetime import UTC, datetime
from tests.conftest import run_async_in_thread
from server.services.geospatial.nominatim import NominatimService
from server.services.geospatial.place_titles import PlaceTitleLookup
from server.services.geospatial.providers.base import ProviderUnavailableError
import pytest

# --- test_nominatim_service.py ---


###############################################################################
def test_nominatim_rank_candidates_prefers_poi_when_expected() -> None:
    service = NominatimService(user_agent="test-suite", timeout=0.1)
    candidates = [
        {
            "lat": "41.8933",
            "lon": "12.4829",
            "display_name": "Rome, Lazio, Italy",
            "class": "boundary",
            "type": "administrative",
            "importance": 0.9,
            "boundingbox": ["41.7", "42.0", "12.2", "12.8"],
            "address": {"city": "Rome", "country": "Italy"},
        },
        {
            "lat": "41.8902",
            "lon": "12.4922",
            "display_name": "Colosseum, Piazza del Colosseo, Roma, Italia",
            "class": "tourism",
            "type": "attraction",
            "importance": 0.8,
            "boundingbox": ["41.8895", "41.8907", "12.4912", "12.4931"],
            "address": {
                "road": "Piazza del Colosseo",
                "city": "Rome",
                "country": "Italy",
            },
        },
    ]
    ranked = service.rank_candidates(
        candidates,
        address="Colosseum",
        city="Rome",
        country_name="Italy",
        country_code="IT",
        query="Colosseum, Rome, Italy",
        expected_location_type="poi",
        fetched_at=datetime(2026, 9, 1, 10, 0, tzinfo=UTC),
    )
    assert ranked
    assert ranked[0]["selected_result_type"] == "attraction"
    assert ranked[0]["lat"] == 41.8902
    assert ranked[0]["provider"] == "nominatim"
    assert ranked[0]["source_url"].endswith("/search")
    assert ranked[0]["fetched_at"] == "2026-09-01T10:00:00+00:00"


###############################################################################
def test_nominatim_rank_candidates_preserves_named_river_semantics() -> None:
    service = NominatimService(user_agent="test-suite", timeout=0.1)
    ranked = service.rank_candidates(
        [
            {
                "lat": "47.56",
                "lon": "7.59",
                "display_name": "Rhine, Basel, Switzerland",
                "class": "waterway",
                "type": "river",
                "importance": 0.8,
                "address": {"city": "Basel", "country": "Switzerland"},
            },
            {
                "lat": "47.56",
                "lon": "7.59",
                "display_name": "Basel, Switzerland",
                "class": "boundary",
                "type": "administrative",
                "importance": 0.95,
                "address": {"city": "Basel", "country": "Switzerland"},
            },
        ],
        address="Rhine river",
        city="Basel",
        country_name="Switzerland",
        country_code="CH",
        query="Rhine river, Basel, Switzerland",
        expected_location_type="river",
    )
    assert ranked
    assert ranked[0]["selected_result_type"] == "river"
    assert ranked[0]["selected_result_class"] == "waterway"


###############################################################################
def test_nominatim_rank_candidates_prefers_city_boundary_over_parent_region() -> None:
    service = NominatimService(user_agent="test-suite", timeout=0.1)
    candidates = [
        {
            "lat": "12.0",
            "lon": "45.0",
            "display_name": "Coastal Province, Republicland",
            "class": "administrative",
            "type": "administrative",
            "importance": 0.95,
            "address": {
                "state": "Coastal Province",
                "country": "Republicland",
            },
        },
        {
            "lat": "12.3",
            "lon": "45.6",
            "display_name": "Harborview, Coastal Province, Republicland",
            "class": "administrative",
            "type": "administrative",
            "importance": 0.65,
            "address": {
                "city": "Harborview",
                "state": "Coastal Province",
                "country": "Republicland",
            },
        },
    ]

    ranked = service.rank_candidates(
        candidates,
        address="Harborview, Republicland",
        city=None,
        country_name=None,
        country_code=None,
        query="Harborview, Republicland",
        expected_location_type="city",
    )

    assert ranked[0]["lat"] == 12.3


###############################################################################
def test_nominatim_uses_localized_city_name_metadata_before_parent_result() -> None:
    service = NominatimService(user_agent="test-suite", timeout=0.1)
    ranked = service.rank_candidates(
        [
            {
                "lat": "19.32",
                "lon": "-99.15",
                "display_name": "Mexico City, Mexico",
                "class": "boundary",
                "type": "state",
                "importance": 0.9,
                "address": {"state": "Mexico City", "country": "Mexico"},
                "namedetails": {"name": "Ciudad de México"},
            },
            {
                "lat": "19.43",
                "lon": "-99.13",
                "display_name": "Mexico City, Cuauhtémoc, Mexico",
                "class": "boundary",
                "type": "administrative",
                "importance": 0.7,
                "address": {
                    "city": "Mexico City",
                    "state": "Mexico City",
                    "country": "Mexico",
                },
                "namedetails": {"name": "Ciudad de México"},
            },
        ],
        address="Ciudad de México, México",
        city=None,
        country_name=None,
        country_code=None,
        query="Ciudad de México, México",
        expected_location_type="city",
    )

    assert ranked[0]["lat"] == 19.43


###############################################################################
def test_nominatim_surfaces_unqualified_same_level_city_ambiguity() -> None:
    service = NominatimService(user_agent="test-suite", timeout=0.1)

    ranked = [
        {
            "display_name": "San Jose, Northland",
            "lat": 10.0,
            "lon": 20.0,
            "confidence": 0.72,
            "selected_result_type": "city",
            "selected_result_class": "place",
        },
        {
            "display_name": "San Jose, Southland",
            "lat": 30.0,
            "lon": 40.0,
            # A geocoder ranking gap must not turn an unqualified city into a
            # silently selected target.
            "confidence": 0.18,
            "selected_result_type": "town",
            "selected_result_class": "place",
        },
    ]

    async def _run() -> None:
        result = service._find_ambiguous_candidates(
            ranked,
            expected_location_type="city",
            query="San Jose",
            has_parent_context=False,
        )
        assert [item["display_name"] for item in result] == [
            "San Jose, Northland",
            "San Jose, Southland",
        ]

    run_async_in_thread(_run())


###############################################################################
def test_nominatim_uses_structured_city_context_for_ambiguity_labels() -> None:
    service = NominatimService(user_agent="test-suite", timeout=0.1)
    ranked = [
        {
            "display_name": "Milano, Milam County, Texas, 76556, United States",
            "lat": 30.7,
            "lon": -96.5,
            "confidence": 0.78,
            "geocoder_importance": 0.55,
            "selected_result_type": "city",
            "selected_result_class": "place",
            "address": {
                "city": "Milano",
                "county": "Milam County",
                "state": "Texas",
                "country": "United States",
            },
        },
        {
            "display_name": "Milan, Rodano, Milan, Lombardy, Italy",
            "lat": 45.46,
            "lon": 9.19,
            "confidence": 0.77,
            "geocoder_importance": 0.54,
            "selected_result_type": "city",
            "selected_result_class": "place",
            "address": {
                "city": "Milan",
                "suburb": "Rodano",
                "state": "Lombardy",
                "country": "Italy",
            },
            "namedetails": {"name:it": "Milano"},
        },
    ]

    candidates = service._find_ambiguous_candidates(
        ranked,
        expected_location_type="city",
        query="Milano",
        has_parent_context=False,
    )

    assert [item["display_name"] for item in candidates] == [
        "Milano, Texas, United States",
        "Milan, Lombardy, Italy",
    ]


###############################################################################
def test_nominatim_accepts_a_dominant_unqualified_city_candidate() -> None:
    service = NominatimService(user_agent="test-suite", timeout=0.1)
    ranked = [
        {
            "display_name": "Rome, Lazio, Italy",
            "lat": 41.9,
            "lon": 12.5,
            "confidence": 0.84,
            "geocoder_importance": 0.86,
            "selected_result_type": "administrative",
            "selected_address_type": "city",
            "address": {"city": "Rome", "country": "Italy"},
        },
        {
            "display_name": "Rome, Georgia, United States",
            "lat": 34.2,
            "lon": -85.1,
            "confidence": 0.81,
            "geocoder_importance": 0.52,
            "selected_result_type": "administrative",
            "selected_address_type": "city",
            "address": {"city": "Rome", "country": "United States"},
        },
    ]

    assert (
        service._find_ambiguous_candidates(
            ranked,
            expected_location_type="city",
            query="Rome",
            has_parent_context=False,
        )
        == []
    )


###############################################################################
def _city_candidate(
    name: str,
    region: str,
    country: str,
    *,
    lat: float,
    confidence: float,
    importance: float,
) -> dict[str, object]:
    return {
        "display_name": f"{name}, {region}, {country}",
        "lat": lat,
        "lon": 0.0,
        "confidence": confidence,
        "geocoder_importance": importance,
        "selected_result_type": "city",
        "selected_result_class": "place",
        "address": {"city": name, "state": region, "country": country},
    }


def test_nominatim_accepts_a_clearly_more_prominent_city_but_not_a_comparable_one() -> (
    None
):
    service = NominatimService(user_agent="test-suite", timeout=0.1)

    def ambiguous(
        first_importance: float, second_importance: float
    ) -> list[dict[str, object]]:
        return service._find_ambiguous_candidates(
            [
                _city_candidate(
                    "Wellington",
                    "Wellington",
                    "New Zealand",
                    lat=-41.3,
                    confidence=0.75,
                    importance=first_importance,
                ),
                _city_candidate(
                    "Wellington",
                    "Texas",
                    "United States",
                    lat=34.8,
                    confidence=0.7,
                    importance=second_importance,
                ),
            ],
            expected_location_type="city",
            query="Wellington",
            has_parent_context=False,
        )

    assert ambiguous(0.66, 0.46) == []
    assert len(ambiguous(0.6, 0.55)) == 2


###############################################################################
def test_nominatim_dominance_follows_recorded_geocoder_importance() -> None:
    # Importance values recorded from Nominatim for the bare queries.
    service = NominatimService(user_agent="test-suite", timeout=0.1)

    def ambiguous(
        query: str, places: list[tuple[str, str, str, float]]
    ) -> list[dict[str, object]]:
        return service._find_ambiguous_candidates(
            [
                _city_candidate(
                    name,
                    region,
                    country,
                    lat=index,
                    confidence=0.75 - 0.01 * index,
                    importance=importance,
                )
                for index, (name, region, country, importance) in enumerate(places)
            ],
            expected_location_type="city",
            query=query,
            has_parent_context=False,
        )

    assert (
        ambiguous(
            "Wellington",
            [
                ("Wellington", "Wellington", "New Zealand", 0.67),
                ("Wellington", "Texas", "United States", 0.511),
                ("Wellington", "Kansas", "United States", 0.486),
            ],
        )
        == []
    )
    assert (
        len(
            ambiguous(
                "Springfield",
                [
                    ("Springfield", "Illinois", "United States", 0.613),
                    ("Springfield", "Massachusetts", "United States", 0.611),
                    ("Springfield", "Missouri", "United States", 0.596),
                ],
            )
        )
        == 2
    )
    # The closest rival counts even when a lesser one ranks above it.
    riverside = ambiguous(
        "Riverside",
        [
            ("Riverside", "California", "United States", 0.617),
            ("Riverside", "New York", "United States", 0.463),
            ("Riverside", "Illinois", "United States", 0.482),
        ],
    )
    assert [item["display_name"] for item in riverside] == [
        "Riverside, California, United States",
        "Riverside, Illinois, United States",
    ]


###############################################################################
def test_nominatim_does_not_rival_a_landmark_with_a_street_of_the_same_name() -> None:
    service = NominatimService(user_agent="test-suite", timeout=0.1)
    ranked = [
        {
            "display_name": "Brandenburger Tor, Berlin, Germany",
            "lat": 52.516,
            "lon": 13.378,
            "confidence": 0.7,
            "geocoder_importance": 0.6,
            "selected_result_type": "attraction",
            "selected_result_class": "tourism",
        },
        {
            "display_name": "Brandenburg Gate, Kaliningrad, Russia",
            "lat": 54.7,
            "lon": 20.5,
            "confidence": 0.7,
            "geocoder_importance": 0.55,
            "selected_result_type": "residential",
            "selected_result_class": "highway",
        },
    ]

    def ambiguous(expected: str) -> list[dict[str, object]]:
        return service._find_ambiguous_candidates(
            ranked,
            expected_location_type=expected,
            query="Brandenburg Gate",
            has_parent_context=False,
        )

    assert ambiguous("landmark") == []
    assert len(ambiguous("street")) == 2


###############################################################################
@pytest.mark.parametrize(
    ("query", "major", "minor"),
    [
        (
            "Turin",
            (
                "Turin, Piedmont, Italy",
                "Italy",
                0.77,
                ["44.99", "45.14", "7.58", "7.77"],
            ),
            (
                "Turin, Belvidere Township, Monona County, Iowa, United States",
                "United States",
                0.459,
                ["42.0187", "42.0230", "-95.9692", "-95.9631"],
            ),
        ),
        (
            "Madrid",
            (
                "Madrid, Community of Madrid, Spain",
                "Spain",
                0.819,
                ["40.31", "40.64", "-3.89", "-3.52"],
            ),
            (
                "Madrid, Boone County, Iowa, United States",
                "United States",
                0.463,
                ["41.8668", "41.8854", "-93.8326", "-93.8132"],
            ),
        ),
    ],
)
def test_nominatim_prefers_prominent_city_over_same_name_small_place(
    query: str,
    major: tuple[str, str, float, list[str]],
    minor: tuple[str, str, float, list[str]],
) -> None:
    service = NominatimService(user_agent="test-suite", timeout=0.1)
    candidates = [
        {
            "lat": bbox[0],
            "lon": bbox[2],
            "display_name": display_name,
            "class": "boundary",
            "type": "administrative",
            "addresstype": address_type,
            "importance": importance,
            "boundingbox": bbox,
            "address": {address_type: query, "country": country},
        }
        for (display_name, country, importance, bbox), address_type in (
            (major, "city"),
            (minor, "hamlet"),
        )
    ]

    ranked = service.rank_candidates(
        candidates,
        address=query,
        city=None,
        country_name=None,
        country_code=None,
        query=query,
        expected_location_type="city",
    )

    assert ranked[0]["display_name"] == major[0]
    assert (
        service._find_ambiguous_candidates(
            ranked,
            expected_location_type="city",
            query=query,
            has_parent_context=False,
        )
        == []
    )


###############################################################################
def test_nominatim_uses_exact_parent_for_qualified_city_ambiguity() -> None:
    service = NominatimService(user_agent="test-suite", timeout=0.1)
    ranked = [
        {
            "display_name": "Houston, Harris County, Texas, United States",
            "lat": 29.76,
            "lon": -95.37,
            "confidence": 0.76,
            "selected_result_type": "city",
            "address": {
                "city": "Houston",
                "county": "Harris County",
                "state": "Texas",
                "country": "United States",
            },
        },
        {
            "display_name": "Houston, Texas County, Missouri, United States",
            "lat": 37.33,
            "lon": -91.96,
            "confidence": 0.75,
            "selected_result_type": "city",
            "address": {
                "city": "Houston",
                "county": "Texas County",
                "state": "Missouri",
                "country": "United States",
            },
        },
    ]

    assert (
        service._find_ambiguous_candidates(
            ranked,
            expected_location_type="city",
            query="Houston, Texas",
            has_parent_context=True,
        )
        == []
    )


###############################################################################
def test_nominatim_prioritizes_exact_qualified_city_parent() -> None:
    service = NominatimService(user_agent="test-suite", timeout=0.1)

    service.perform_request = lambda params: [  # type: ignore[method-assign]
        {
            "display_name": "Houston, Texas County, Missouri, United States",
            "lat": "37.33",
            "lon": "-91.96",
            "class": "place",
            "type": "city",
            "importance": 0.9,
            "address": {
                "city": "Houston",
                "county": "Texas County",
                "state": "Missouri",
                "country": "United States",
            },
        },
        {
            "display_name": "Houston, Harris County, Texas, United States",
            "lat": "29.76",
            "lon": "-95.37",
            "class": "place",
            "type": "city",
            "importance": 0.6,
            "address": {
                "city": "Houston",
                "county": "Harris County",
                "state": "Texas",
                "country": "United States",
            },
        },
    ]

    async def _run() -> None:
        result = await service.extract_coordinates(
            address="Houston",
            city=None,
            country_name="Texas",
            country_code=None,
            expected_location_type="city",
        )
        assert result is not None
        assert result["display_name"].startswith("Houston, Harris County, Texas")

    run_async_in_thread(_run())


###############################################################################
def test_nominatim_deduplicates_city_boundary_and_centroid() -> None:
    service = NominatimService(user_agent="test-suite", timeout=0.1)
    ranked = service.rank_candidates(
        [
            {
                "lat": "52.1975",
                "lon": "0.1391",
                "display_name": ("Cambridge, Cambridgeshire, England, United Kingdom"),
                "class": "boundary",
                "type": "administrative",
                "addresstype": "city",
                "importance": 0.85,
                "address": {
                    "city": "Cambridge",
                    "county": "Cambridgeshire",
                    "state": "England",
                    "country": "United Kingdom",
                },
            },
            {
                "lat": "52.2055",
                "lon": "0.1186",
                "display_name": (
                    "Cambridge, Cambridgeshire, England, CB2 3NR, United Kingdom"
                ),
                "class": "place",
                "type": "city",
                "addresstype": "city",
                "importance": 0.8,
                "address": {
                    "city": "Cambridge",
                    "county": "Cambridgeshire",
                    "state": "England",
                    "country": "United Kingdom",
                    "postcode": "CB2 3NR",
                },
            },
        ],
        address="Cambridge",
        city=None,
        country_name="United Kingdom",
        country_code="GB",
        query="Cambridge, United Kingdom",
        expected_location_type="city",
    )

    assert len(ranked) == 2
    assert "ambiguous_candidates" not in ranked[0]


###############################################################################
def test_nominatim_deduplicates_city_boundary_without_parent_fields() -> None:
    service = NominatimService(user_agent="test-suite", timeout=0.1)
    ranked = [
        {
            "display_name": "Ljubljana, Upravna Enota Ljubljana, Slovenia",
            "lat": 46.06005,
            "lon": 14.5911883,
            "selected_result_type": "administrative",
            "selected_address_type": "municipality",
            "address": {"municipality": "Ljubljana", "country": "Slovenia"},
            "confidence": 0.7898,
        },
        {
            "display_name": "Ljubljana, Upravna Enota Ljubljana, 1000, Slovenia",
            "lat": 46.0500268,
            "lon": 14.5069289,
            "selected_result_type": "city",
            "selected_address_type": "city",
            "address": {"city": "Ljubljana", "country": "Slovenia"},
            "confidence": 0.8074,
        },
    ]

    assert (
        service._find_ambiguous_candidates(
            ranked,
            expected_location_type="city",
            query="Ljubljana, Slovenia",
            has_parent_context=True,
        )
        == []
    )


###############################################################################
def test_nominatim_prepares_language_and_name_metadata_for_validation() -> None:
    service = NominatimService(user_agent="test-suite", timeout=0.1)
    captured: dict[str, str] = {}

    def _perform_request(params: dict[str, str]) -> list[dict[str, object]]:
        captured.update(params)
        return [
            {
                "lat": "10.0",
                "lon": "20.0",
                "display_name": "Harborview, Countryland",
                "class": "place",
                "type": "city",
                "importance": 0.8,
                "address": {"city": "Harborview", "country": "Countryland"},
            }
        ]

    service.perform_request = _perform_request  # type: ignore[method-assign]

    async def _run() -> None:
        result = await service.extract_coordinates(
            address="Harborview",
            city=None,
            country_name="Countryland",
            country_code=None,
            expected_location_type="city",
        )
        assert result is not None
        assert result["lat"] == 10.0

    run_async_in_thread(_run())
    assert captured["namedetails"] == "1"
    assert captured["accept-language"] == "en"


###############################################################################
def test_nominatim_retries_generic_named_target_with_bounded_acronym_variant() -> None:
    service = NominatimService(user_agent="test-suite", timeout=0.1)
    queries: list[str] = []

    def _perform_request(params: dict[str, str]) -> list[dict[str, object]]:
        queries.append(params["q"])
        if params["q"].casefold().startswith("ncrc"):
            return [
                {
                    "lat": "52.2158",
                    "lon": "4.4165",
                    "display_name": "Northern Coastal Research Center, Noordwijk, Netherlands",
                    "class": "amenity",
                    "type": "research_institute",
                    "importance": 0.2,
                    "address": {"town": "Noordwijk", "country": "Netherlands"},
                    "namedetails": {"name": "Northern Coastal Research Center"},
                }
            ]
        return []

    service.perform_request = _perform_request  # type: ignore[method-assign]

    async def _run() -> None:
        result = await service.extract_coordinates(
            address="Northern Coastal Research Center facility",
            city="Noordwijk",
            country_name="Netherlands",
            country_code=None,
            expected_location_type="poi",
        )
        assert result is not None
        assert result["lat"] == 52.2158

    run_async_in_thread(_run())
    assert queries == [
        "Northern Coastal Research Center facility, Noordwijk, Netherlands",
        "northern coastal research center, Noordwijk, Netherlands",
        "ncrc, Noordwijk, Netherlands",
    ]


###############################################################################
def test_nominatim_retries_mount_feature_when_exact_results_are_pois() -> None:
    service = NominatimService(user_agent="test-suite", timeout=0.1)
    queries: list[str] = []

    def _perform_request(params: dict[str, str]) -> list[dict[str, object]]:
        queries.append(params["q"])
        if params["q"].casefold() == "mount kilimanjaro, tanzania":
            return [
                {
                    "lat": "-3.0674",
                    "lon": "37.3556",
                    "display_name": "Mount Kilimanjaro Primary School, Tanzania",
                    "class": "amenity",
                    "type": "school",
                    "importance": 0.2,
                    "address": {"country": "Tanzania"},
                }
            ]
        if params["q"].casefold() == "kilimanjaro, tanzania":
            return [
                {
                    "lat": "-3.0674",
                    "lon": "37.3556",
                    "display_name": "Kilimanjaro, Northern Zone, Tanzania",
                    "class": "natural",
                    "type": "massif",
                    "importance": 0.6,
                    "address": {
                        "state": "Kilimanjaro",
                        "country": "Tanzania",
                    },
                }
            ]
        return []

    service.perform_request = _perform_request  # type: ignore[method-assign]

    async def _run() -> None:
        result = await service.extract_coordinates(
            address="Mount Kilimanjaro",
            city=None,
            country_name="Tanzania",
            country_code=None,
            expected_location_type="feature",
        )
        assert result is not None
        assert result["selected_result_type"] == "massif"
        assert result["lat"] == -3.0674

    run_async_in_thread(_run())
    assert queries == [
        "Mount Kilimanjaro, Tanzania",
        "kilimanjaro, Tanzania",
    ]


###############################################################################
def test_nominatim_asks_for_the_state_when_only_a_same_name_river_answers() -> None:
    service = NominatimService(user_agent="test-suite", timeout=0.1)
    river = {
        "lat": "-2.6",
        "lon": "-56.7",
        "display_name": "Amazon River, Parintins, Amazonas, Brazil",
        "type": "river",
        "addresstype": "river",
        "importance": 0.65,
    }
    state = {
        "lat": "-4.48",
        "lon": "-63.52",
        "display_name": "Amazonas, North Region, Brazil",
        "type": "administrative",
        "addresstype": "state",
        "importance": 0.64,
    }
    service.perform_request = (  # type: ignore[method-assign]
        lambda params: [state] if params.get("featureType") == "state" else [river]
    )

    result = run_async_in_thread(
        service.extract_coordinates(
            address="Amazonas",
            city=None,
            country_name="Brazil",
            country_code=None,
            expected_location_type="administrative_geometry",
        )
    )

    assert result is not None
    assert result["selected_address_type"] == "state"
    assert result["lat"] == -4.48


###############################################################################
def test_nominatim_rejects_partial_acronym_child_for_named_target() -> None:
    service = NominatimService(user_agent="test-suite", timeout=0.1)

    ranked = service.rank_candidates(
        [
            {
                "lat": "52.2158",
                "lon": "4.4165",
                "display_name": "NCRC Visitor Shop, Noordwijk, Netherlands",
                "class": "shop",
                "type": "gift",
                "importance": 0.8,
                "address": {"town": "Noordwijk", "country": "Netherlands"},
                "namedetails": {"name": "NCRC Visitor Shop"},
            }
        ],
        address="Northern Coastal Research Center facility",
        city="Noordwijk",
        country_name="Netherlands",
        country_code=None,
        query="ncrc, Noordwijk, Netherlands",
        expected_location_type="poi",
    )

    assert ranked == []


###############################################################################
def test_nominatim_keeps_station_candidate_for_transport_qualified_query() -> None:
    service = NominatimService(user_agent="test-suite", timeout=0.1)

    ranked = service.rank_candidates(
        [
            {
                "lat": "46.0049",
                "lon": "8.9468",
                "display_name": "Lugano, Via Paolo Regazzoni, Lugano, Ticino, Switzerland",
                "class": "railway",
                "type": "station",
                "importance": 0.4,
                "address": {"city": "Lugano", "country": "Switzerland"},
                "namedetails": {"name": "Lugano"},
            }
        ],
        address="Lugano railway station",
        city=None,
        country_name=None,
        country_code=None,
        query="Lugano railway station",
        expected_location_type="station",
    )

    assert len(ranked) == 1


###############################################################################
def test_nominatim_asks_for_context_when_query_is_only_a_generic_descriptor() -> None:
    service = NominatimService(user_agent="test-suite", timeout=0.1)
    ranked = [
        {
            "display_name": "Amsterdam Centraal, Amsterdam, Netherlands",
            "lat": 52.378,
            "lon": 4.9,
            "confidence": 0.9,
            "geocoder_importance": 0.8,
            "selected_result_type": "train_station",
            "selected_result_class": "railway",
        },
        {
            "display_name": "Zurich Hauptbahnhof, Zurich, Switzerland",
            "lat": 47.378,
            "lon": 8.54,
            "confidence": 0.5,
            "geocoder_importance": 0.2,
            "selected_result_type": "station",
            "selected_result_class": "railway",
        },
    ]

    result = service._find_ambiguous_candidates(
        ranked,
        expected_location_type=None,
        query="central station",
        has_parent_context=False,
    )
    named = service._find_ambiguous_candidates(
        ranked,
        expected_location_type=None,
        query="Amsterdam Centraal",
        has_parent_context=False,
    )

    assert len(result) == 2
    assert named == []


###############################################################################
def test_nominatim_district_ranking_rejects_nearby_child_features() -> None:
    service = NominatimService(user_agent="test-suite", timeout=0.1)
    ranked = service.rank_candidates(
        [
            {
                "lat": "41.8338",
                "lon": "12.4709",
                "display_name": "E.U.R., Municipio Roma IX, Rome, Italy",
                "class": "place",
                "type": "suburb",
                "importance": 0.5,
                "address": {"suburb": "E.U.R.", "city": "Rome", "country": "Italy"},
            },
            {
                "lat": "41.8566",
                "lon": "12.4759",
                "display_name": "Centro Primario di distribuzione Roma EUR, Rome, Italy",
                "class": "amenity",
                "type": "post_depot",
                "importance": 0.8,
                "address": {"quarter": "San Paolo", "city": "Rome", "country": "Italy"},
            },
        ],
        address="EUR district",
        city="Rome",
        country_name="Italy",
        country_code=None,
        query="EUR district, Rome, Italy",
        expected_location_type="district",
    )

    assert len(ranked) == 1
    assert ranked[0]["selected_result_type"] == "suburb"


###############################################################################
def test_nominatim_does_not_rival_an_exact_city_with_a_longer_name_that_only_lists_it_as_alias() -> (
    None
):
    service = NominatimService(user_agent="test-suite", timeout=0.1)
    city = {
        "display_name": "Saint-Étienne, Loire, Auvergne-Rhône-Alpes, France",
        "lat": 45.43,
        "lon": 4.39,
        "confidence": 0.82,
        "geocoder_importance": 0.65,
        "selected_result_type": "administrative",
        "selected_address_type": "city",
        "address": {
            "city": "Saint-Étienne",
            "state": "Auvergne-Rhône-Alpes",
            "country": "France",
        },
        "namedetails": {"name": "Saint-Étienne", "name:fr": "Saint-Étienne"},
    }
    village = {
        "display_name": "Saint-Étienne-la-Cigogne, Plaine-d'Argenson, Nouvelle-Aquitaine, France",
        "lat": 46.2,
        "lon": -0.4,
        "confidence": 0.8159,
        "geocoder_importance": 0.52,
        "selected_result_type": "village",
        "address": {
            "village": "Saint-Étienne-la-Cigogne",
            "state": "Nouvelle-Aquitaine",
            "country": "France",
        },
        "namedetails": {
            "name": "Saint-Étienne-la-Cigogne",
            "alt_name": "Saint-Étienne",
        },
    }

    assert (
        service._find_ambiguous_candidates(
            [city, village],
            expected_location_type="city",
            query="Saint-Etienne, France",
            has_parent_context=True,
        )
        == []
    )


###############################################################################
def test_nominatim_retries_a_transient_dns_failure_but_not_a_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from urllib.error import URLError
    import socket

    import server.services.geospatial.nominatim as module

    class _Response:
        def __enter__(self) -> "_Response":
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def read(self) -> bytes:
            return b"[]"

    def run(failures: list[Exception]) -> int:
        calls: list[int] = []

        def fake_urlopen(*args: object, **kwargs: object) -> _Response:
            calls.append(1)
            if failures:
                raise failures.pop(0)
            return _Response()

        monkeypatch.setattr(module, "urlopen", fake_urlopen)
        monkeypatch.setattr(module.time, "sleep", lambda _s: None)
        service = NominatimService()
        service._min_request_interval_s = 0.0  # pyright: ignore[reportPrivateUsage]
        outage = bool(failures) and isinstance(failures[0].args[0], TimeoutError)
        try:
            service.perform_request({"q": f"x{len(calls)}-{id(failures)}"})
        except module.GeocoderUnavailableError:
            assert outage
        else:
            assert not outage
        return len(calls)

    assert run([URLError(OSError(11001, "getaddrinfo failed"))]) == 2
    assert run([ConnectionResetError(10054, "connection reset")]) == 2
    # An unanswered lookup is an outage, not an unknown place.
    assert run([URLError(socket.timeout("timed out"))]) == 1


###############################################################################
_LOUVRE_PEAK = {
    "lat": "47.3",
    "lon": "-120.9",
    "display_name": "The Louvre, Kittitas County, Washington, United States",
    "class": "natural",
    "type": "peak",
    "importance": 0.16,
    "address": {"county": "Kittitas County", "country": "United States"},
}
_LOUVRE_MUSEUM = {
    "lat": "48.8611",
    "lon": "2.3364",
    "display_name": "Louvre Museum, Rue de Rivoli, Paris, France",
    "class": "tourism",
    "type": "museum",
    "importance": 0.7,
    "address": {"tourism": "Louvre Museum", "city": "Paris", "country": "France"},
}


###############################################################################
@pytest.mark.parametrize(
    ("article_free", "expected_lat"),
    [
        # "The Louvre" is indexed as "Louvre": the prominent museum wins.
        ([_LOUVRE_MUSEUM], 48.8611),
        # A same-name result that is not clearly more prominent keeps the article.
        ([{**_LOUVRE_MUSEUM, "importance": 0.2}], 47.3),
    ],
)
def test_nominatim_retries_a_leading_article_only_for_a_more_prominent_place(
    article_free: list[dict[str, object]], expected_lat: float
) -> None:
    service = NominatimService(user_agent="test-suite", timeout=0.1)
    queries: list[str] = []

    def _perform_request(params: dict[str, str]) -> list[dict[str, object]]:
        queries.append(params["q"])
        return (
            [_LOUVRE_PEAK]
            if params["q"].casefold().startswith("the ")
            else article_free
        )

    service.perform_request = _perform_request  # type: ignore[method-assign]

    async def _run() -> dict[str, object] | None:
        return await service.extract_coordinates(
            address="The Louvre",
            city=None,
            country_name=None,
            country_code=None,
            expected_location_type="landmark",
        )

    result = run_async_in_thread(_run())
    assert result is not None
    assert result["lat"] == expected_lat
    assert queries == ["The Louvre", "Louvre"]


# Trimmed live answers in the wire format, which names the class "category".
_BOSTON = [
    ("boundary", "administrative", "city", 0.773, 42.36, -71.06, "Q100",
     "Boston, Suffolk County, Massachusetts, United States",
     {"city": "Boston", "state": "Massachusetts", "country": "United States"}),
    ("place", "town", "town", 0.536, 52.98, -0.02, "Q311975",
     "Boston, Lincolnshire, England, United Kingdom",
     {"town": "Boston", "state": "England", "country": "United Kingdom"}),
]  # fmt: skip
_BARI = [
    ("amenity", "bar", "amenity", 0.0, 41.153, 16.773, None,
     "Station, Tangenziale di Bari, Bari, Apulia, Italy", {"city": "Bari"}),
    ("railway", "station", "railway", 0.38, 41.118, 16.870, "Q801354",
     "Bari Centrale, Municipio 2, Bari, Apulia, Italy", {"city": "Bari"}),
]  # fmt: skip
_ETNA = [
    ("boundary", "administrative", "village", 0.34, 40.74, -85.56, None,
     "Mount Etna, Huntington County, Indiana, United States", {}),
    ("boundary", "protected_area", "protected_area", 0.347, 37.75, 14.97, None,
     "Mount Etna, Catania, Sicily, Italy", {}),
]  # fmt: skip
_BRIDGE = [
    ("bridge", "yes", "bridge", 0.541, 37.82, -122.47, "Q44440",
     "Golden Gate Bridge, San Francisco, California, United States", {}),
    ("man_made", "bridge", "man_made", 0.541, 37.81, -122.48, "Q44440",
     "Golden Gate Bridge, Marin County, California, United States", {}),
]  # fmt: skip
_COVENT_GARDEN = [
    ("amenity", "arts_centre", "amenity", 0.619, 51.513, -0.122, None,
     "Royal Opera House, Bow Street, Covent Garden, London, United Kingdom", {}),
    ("place", "suburb", "suburb", 0.585, 51.512, -0.124, None,
     "Covent Garden, City of Westminster, London, United Kingdom", {}),
]  # fmt: skip
_DANUBE = [
    ("waterway", "river", "river", 0.734, 47.53, 19.04, None,
     "Danube, 5th district, Budapest, Hungary", {}),
    ("waterway", "river", "river", 0.734, 48.05, 17.21, None,
     "Danube, Bratislava, Slovakia", {}),
]  # fmt: skip


###############################################################################
@pytest.mark.parametrize(
    ("rows", "name", "expected_type", "latitude"),
    [
        (_BOSTON, "Boston", "city", 42.36),
        (_BARI, "Bari station", "station", 41.118),
        (_ETNA, "Mount Etna", "feature", 37.75),
        (_BRIDGE, "Golden Gate Bridge", "landmark", 37.81),
        (_COVENT_GARDEN, "Covent Garden", "landmark", 51.512),
        (_DANUBE, "Danube", "river", 47.53),
    ],
)
def test_nominatim_picks_the_requested_kind_from_live_shaped_answers(
    monkeypatch: pytest.MonkeyPatch,
    rows: list[tuple],
    name: str,
    expected_type: str,
    latitude: float,
) -> None:
    payload = [
        {
            "category": category,
            "type": kind,
            "addresstype": address_type,
            "importance": importance,
            "lat": str(lat),
            "lon": str(lon),
            "name": label.split(",")[0],
            "display_name": label,
            "address": address,
            "extratags": {"wikidata": wikidata} if wikidata else {},
        }
        for category, kind, address_type, importance, lat, lon, wikidata, label, address in rows
    ]
    service = NominatimService(user_agent="test-suite", timeout=0.1)
    monkeypatch.setattr(service, "_perform_json_request", lambda **_: payload)

    selected = run_async_in_thread(
        service.extract_coordinates(
            address=name,
            city=None,
            country_name=None,
            country_code=None,
            expected_location_type=expected_type,
        )
    )

    assert selected is not None
    assert selected["lat"] == latitude
    assert "ambiguous_candidates" not in selected


###############################################################################
@pytest.mark.parametrize(
    ("address", "latitude"), [("central Padua", 45.41), ("Central Park", 40.78)]
)
def test_nominatim_reads_central_as_a_qualifier_unless_it_is_part_of_the_name(
    monkeypatch: pytest.MonkeyPatch, address: str, latitude: float
) -> None:
    def place(name: str, kind: str, importance: float, lat: float) -> dict:
        return {
            "category": "place",
            "type": kind,
            "addresstype": kind,
            "importance": importance,
            "lat": str(lat),
            "lon": "11.88",
            "name": name,
            "display_name": name,
            "address": {"country": "X", kind: name},
        }

    answers = {
        "central Padua": [place("Padua", "village", 0.2, 5.13)],
        "Padua": [place("Padua", "city", 0.7, 45.41)],
        "Central Park": [place("Central Park", "park", 0.6, 40.78)],
        "Park": [place("Park", "city", 0.9, 1.0)],
    }
    service = NominatimService(user_agent="test-suite", timeout=0.1)
    monkeypatch.setattr(service, "perform_request", lambda params: answers[params["q"]])

    selected = run_async_in_thread(
        service.extract_coordinates(address, None, None, None)
    )

    assert selected is not None
    assert selected["lat"] == latitude


# --- place titles ---


###############################################################################
def _title_payload(title: str, qid: str, **page: object) -> dict[str, object]:
    return {
        "query": {
            "pages": [{"title": title, "pageprops": {"wikibase_item": qid}, **page}]
        }
    }


###############################################################################
def _airport(name: str, qid: str, importance: float = 0.5) -> dict[str, object]:
    return {
        "lat": "52.3",
        "lon": "4.7",
        "display_name": f"{name}, Netherlands",
        "class": "aeroway",
        "type": "aerodrome",
        "importance": importance,
        "boundingbox": ["52.28", "52.36", "4.70", "4.80"],
        "namedetails": {"name": name},
        "extratags": {"wikidata": qid},
    }


###############################################################################
@pytest.mark.parametrize(("found_id", "resolved"), [("Q9694", True), ("Q1", False)])
def test_place_title_result_must_be_the_same_entity(
    found_id: str, resolved: bool
) -> None:
    async def fetch(url: str, headers: dict[str, str]) -> object:
        return _title_payload("Amsterdam Airport Schiphol", "Q9694")

    service = NominatimService(place_titles=PlaceTitleLookup(fetcher=fetch))
    service.perform_request = lambda params: (  # type: ignore[method-assign]
        [_airport("Amsterdam Airport Schiphol", found_id)]
        if params["q"] == "Amsterdam Airport Schiphol"
        else []
    )
    result = run_async_in_thread(
        service.extract_coordinates(
            "Schiphol airport", None, None, None, expected_location_type="airport"
        )
    )
    assert (result is not None) is resolved
    if result is not None:
        assert result["wikidata_id"] == "Q9694"
        assert "Schiphol airport" in result["namedetails"].values()


###############################################################################
def test_place_title_failure_or_ambiguity_yields_no_title() -> None:
    calls: list[str] = []

    async def fetch(url: str, headers: dict[str, str]) -> object:
        calls.append(url)
        if "Down" in url:
            raise ProviderUnavailableError("offline")
        return _title_payload(
            "Po", "Q1", pageprops={"wikibase_item": "Q1", "disambiguation": ""}
        )

    lookup = PlaceTitleLookup(fetcher=fetch)
    for name in ("Down", "Down", "Po", "Po"):
        assert run_async_in_thread(lookup.find(name)) is None
    # An outage is asked again; a settled answer is not.
    assert len(calls) == 3


###############################################################################
def test_station_named_in_the_local_language_is_found() -> None:
    station = {
        "lat": "41.12",
        "lon": "16.87",
        "display_name": "Bari Centrale, Bari, Italy",
        "class": "railway",
        "type": "station",
        "importance": 0.38,
        "namedetails": {"name": "Bari Centrale"},
        "extratags": {"wikidata": "Q790420"},
    }
    site = {
        "lat": "41.09",
        "lon": "16.86",
        "display_name": "Stazione di servizio, Bari, Italy",
        "class": "landuse",
        "type": "construction",
        "importance": 0.08,
    }
    service = NominatimService(user_agent="test-suite", timeout=0.1)
    service.perform_request = lambda params: (  # type: ignore[method-assign]
        [station] if params["q"] == "Bari station" else [site]
    )
    result = run_async_in_thread(
        service.extract_coordinates(
            "stazione di Bari", None, None, None, expected_location_type="station"
        )
    )
    assert result is not None and result["wikidata_id"] == "Q790420"


###############################################################################
def test_road_number_is_not_a_station_or_a_junction() -> None:
    def item(kind: str, name: str, type_name: str) -> dict[str, object]:
        return {
            "lat": "45.4",
            "lon": "11.8",
            "display_name": f"{name}, Italy",
            "class": kind,
            "type": type_name,
            "importance": 0.5,
            "namedetails": {"ref": "A4"},
        }

    ranked = NominatimService(user_agent="test-suite").rank_candidates(
        [
            item("railway", "Ikebukuro", "station"),
            item("highway", "A4/A5 Diramazione", "motorway_junction"),
            item("highway", "Autostrada Serenissima", "motorway"),
        ],
        address="A4 motorway",
        city=None,
        country_name="Italy",
        country_code=None,
        query="A4, Italy",
        expected_location_type="road",
    )
    assert [entry["selected_result_type"] for entry in ranked] == [
        "motorway",
        "motorway_junction",
    ]


###############################################################################
def test_named_airport_prefers_the_prominent_one() -> None:
    ranked = NominatimService(user_agent="test-suite").rank_candidates(
        [
            _airport("San Nicolás de Bari Airport", "Q7415027", 0.25),
            _airport("Bari Palese Airport", "Q779805", 0.49),
        ],
        address="Bari airport",
        city=None,
        country_name=None,
        country_code=None,
        query="Bari airport",
        expected_location_type="airport",
    )
    assert ranked[0]["wikidata_id"] == "Q779805"


###############################################################################
def test_region_lookup_prefers_the_desert_over_a_city() -> None:
    ranked = NominatimService(user_agent="test-suite").rank_candidates(
        [
            {
                "lat": "35.4",
                "lon": "139.6",
                "display_name": "Yokohama, Japan",
                "class": "boundary",
                "type": "administrative",
                "importance": 0.7,
            },
            {
                "lat": "22.2",
                "lon": "9.8",
                "display_name": "Sahara, Algeria",
                "name": "Sahara",
                "class": "natural",
                "type": "desert",
                "importance": 0.65,
            },
        ],
        address="Sahara",
        city=None,
        country_name=None,
        country_code=None,
        query="Sahara",
        expected_location_type="region",
    )
    assert ranked[0]["selected_result_type"] == "desert"
