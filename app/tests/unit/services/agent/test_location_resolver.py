from __future__ import annotations
import pytest
import unicodedata
import asyncio
from typing import Any

from tests.conftest import run_async_in_thread
from server.domain.agent.decision import ClarificationRequest, ResolvedLocation
from server.services.agent.location_resolver import LocationResolver
from server.contracts.location import LocationSignal

# --- test_location_resolver.py ---


###############################################################################
def test_hierarchical_normalized_location_does_not_duplicate_parent_query() -> None:
    calls = []

    ###############################################################################
    class Geocoder:
        # -------------------------------------------------------------------------
        async def extract_coordinates(self, **kwargs):
            calls.append(kwargs["address"])
            if kwargs["address"] != "Paris, Texas, USA":
                return None
            return {
                "display_name": "Paris, Lamar County, Texas, United States",
                "lat": 33.6609,
                "lon": -95.5555,
                "confidence": 0.9,
                "type": "city",
                "address": {
                    "city": "Paris",
                    "state": "Texas",
                    "country": "United States",
                    "country_code": "us",
                },
            }

    result = run_async_in_thread(
        LocationResolver(nominatim_service=Geocoder()).resolve_location_signals(
            [
                LocationSignal(
                    signal_type="city",
                    raw_value="Paris",
                    normalized_value="Paris, Texas, USA",
                    confidence=0.95,
                ),
                LocationSignal(
                    signal_type="state",
                    raw_value="Texas",
                    normalized_value="Texas, USA",
                    confidence=0.95,
                ),
            ],
            {},
        )
    )
    assert result.longitude == -95.5555
    assert calls == ["Paris, Texas, USA"]


###############################################################################
@pytest.mark.parametrize(
    ("display_name", "address", "expected_longitude"),
    [
        (
            "Embassy of Italy, Rome Alley, Central Tehran, Tehran Province, Iran",
            {
                "city": "Tehran",
                "state": "Tehran Province",
                "country": "Iran",
                "country_code": "ir",
            },
            None,
        ),
        (
            "Central Rome, Rome, Roma Capitale, Lazio, Italy",
            {
                "city": "Rome",
                "state": "Lazio",
                "country": "Italy",
                "country_code": "it",
            },
            12.4829,
        ),
    ],
)
def test_explicit_country_qualifier_rejects_unrelated_geocoder_candidate(
    display_name: str,
    address: dict[str, str],
    expected_longitude: float | None,
) -> None:

    ###############################################################################
    class Geocoder:
        # -------------------------------------------------------------------------
        async def extract_coordinates(self, **kwargs):  # noqa: ANN003, ANN201
            return {
                "display_name": display_name,
                "lat": 41.8933 if expected_longitude is not None else 35.6892,
                "lon": expected_longitude or 51.3890,
                "selected_result_type": "city",
                "selected_address_type": "city",
                "address": address,
            }

    result = run_async_in_thread(
        LocationResolver(nominatim_service=Geocoder()).resolve_location_signals(
            [
                LocationSignal(
                    signal_type="city",
                    raw_value="central Rome, Italy",
                    normalized_value="central Rome, Italy",
                    confidence=0.9,
                )
            ],
            {},
        )
    )

    if expected_longitude is None:
        assert isinstance(result, ClarificationRequest)
    else:
        assert isinstance(result, ResolvedLocation)
        assert result.longitude == expected_longitude


###############################################################################
def test_location_resolver_uses_coordinates_without_geocoder() -> None:
    resolver = LocationResolver()

    async def _run() -> None:
        result = await resolver.resolve_location_signals(
            [
                LocationSignal(
                    signal_type="coordinates",
                    raw_value="41.9, 12.5",
                    latitude=41.9,
                    longitude=12.5,
                    confidence=0.95,
                )
            ],
            {},
        )
        assert result.latitude == 41.9
        assert result.longitude == 12.5

    run_async_in_thread(_run())


###############################################################################
def test_location_resolver_accepts_native_administrative_geometry_target() -> None:
    calls: list[dict[str, object]] = []

    ###############################################################################
    class Geocoder:
        # -------------------------------------------------------------------------
        async def extract_coordinates(self, **kwargs):  # noqa: ANN003
            calls.append(kwargs)
            return {
                "display_name": "Vermont, United States",
                "lat": 44.0,
                "lon": -72.7,
                "confidence": 0.95,
                "selected_result_type": "administrative",
                "selected_result_class": "boundary",
                "selected_address_type": "state",
                "address": {
                    "state": "Vermont",
                    "country": "United States",
                    "country_code": "us",
                },
            }

    result = run_async_in_thread(
        LocationResolver(nominatim_service=Geocoder()).resolve_location_signals(
            [
                LocationSignal(
                    signal_type="administrative_geometry",
                    raw_value="Vermont, United States",
                    confidence=1.0,
                )
            ],
            {},
        )
    )

    assert isinstance(result, ResolvedLocation)
    assert result.latitude == 44.0
    assert result.longitude == -72.7
    assert calls[0]["expected_location_type"] == "administrative_geometry"


###############################################################################
def test_location_resolver_accepts_localized_hierarchical_city_boundary_target() -> (
    None
):

    ###############################################################################
    class Geocoder:
        # -------------------------------------------------------------------------
        async def extract_coordinates(self, **kwargs):  # noqa: ANN003
            return {
                "display_name": "Milan, Rodano, Milan, Lombardy, Italy",
                "lat": 45.4641943,
                "lon": 9.1896346,
                "confidence": 0.95,
                "selected_result_type": "administrative",
                "selected_result_class": "boundary",
                "selected_address_type": "city",
                "address": {
                    "city": "Milan",
                    "state": "Lombardy",
                    "country": "Italy",
                    "country_code": "it",
                },
                "namedetails": {
                    "name": "Milan",
                    "name:en": "Milan",
                    "name:it": "Milano",
                },
            }

    result = run_async_in_thread(
        LocationResolver(nominatim_service=Geocoder()).resolve_location_signals(
            [
                LocationSignal(
                    signal_type="city",
                    raw_value="Milano, Lombardia, Italia",
                    confidence=1.0,
                )
            ],
            {},
        )
    )

    assert isinstance(result, ResolvedLocation)
    assert result.label == "Milan, Lombardy, Italy"
    assert result.hierarchy.target.canonical_label == result.label
    assert result.latitude == 45.4641943
    assert result.longitude == 9.1896346
    assert result.country == "Italy"


###############################################################################
def test_location_resolver_prefers_specific_city_signal_over_country() -> None:

    calls: list[dict[str, object]] = []

    ###############################################################################
    class _FakeNominatim:
        # -------------------------------------------------------------------------
        async def extract_coordinates(
            self,
            *,
            address: str,
            city: str | None,
            country_name: str | None,
            country_code: str | None,
            expected_location_type: str | None = None,
        ) -> dict[str, object] | None:
            calls.append(
                {
                    "address": address,
                    "city": city,
                    "country_name": country_name,
                    "country_code": country_code,
                    "expected_location_type": expected_location_type,
                }
            )
            lookup = {
                "Rome": {
                    "display_name": "Rome, Lazio, Italy",
                    "lat": 41.9028,
                    "lon": 12.4964,
                    "confidence": 0.62,
                    "provider": "nominatim",
                    "source_url": "https://nominatim.openstreetmap.org/search",
                    "fetched_at": "2026-09-01T10:00:00+00:00",
                },
                "Italy": {
                    "display_name": "Italy",
                    "lat": 41.8719,
                    "lon": 12.5674,
                    "confidence": 0.61,
                    "provider": "nominatim",
                    "source_url": "https://nominatim.openstreetmap.org/search",
                    "fetched_at": "2026-09-01T10:00:00+00:00",
                },
            }
            return lookup.get(address)

    resolver = LocationResolver(nominatim_service=_FakeNominatim())

    async def _run() -> None:
        result = await resolver.resolve_location_signals(
            [
                LocationSignal(
                    signal_type="country",
                    raw_value="Italy",
                    normalized_value="Italy",
                    confidence=0.99,
                ),
                LocationSignal(
                    signal_type="city",
                    raw_value="Rome",
                    normalized_value="Rome",
                    confidence=0.20,
                ),
            ],
            {},
        )
        assert result.label == "Rome, Lazio, Italy"
        assert result.latitude == 41.9028
        assert result.longitude == 12.4964
        assert result.provenance is not None
        assert result.provenance.provider == "nominatim"
        assert result.provenance.source_url.endswith("/search")
        assert calls == [
            {
                "address": "Rome",
                "city": None,
                "country_name": "Italy",
                "country_code": None,
                "expected_location_type": "city",
            }
        ]

    run_async_in_thread(_run())


###############################################################################
def test_location_resolver_accepts_poi_when_parent_signal_is_canonicalized() -> None:

    ###############################################################################
    class _CanonicalizedParent:
        # -------------------------------------------------------------------------
        async def extract_coordinates(self, **kwargs):  # noqa: ANN003, ANN201
            assert kwargs["city"] == "Rome, Roma Capitale, Lazio, Italy"
            return {
                "display_name": (
                    "Colosseum, Celio, Municipio Roma I, Rome, "
                    "Roma Capitale, Lazio, 00184, Italy"
                ),
                "lat": 41.8909421,
                "lon": 12.491903,
                "selected_result_type": "pedestrian",
                "selected_result_class": "highway",
                "selected_address_type": "road",
                "address": {
                    "pedestrian": "Colosseum",
                    "city": "Rome",
                    "state": "Lazio",
                    "country": "Italy",
                    "country_code": "it",
                },
                "namedetails": {"name:en": "Colosseum"},
            }

    resolver = LocationResolver(nominatim_service=_CanonicalizedParent())

    async def _run() -> None:
        result = await resolver.resolve_location_signals(
            [
                LocationSignal(
                    signal_type="poi",
                    raw_value="Colosseum",
                    normalized_value="Colosseum",
                ),
                LocationSignal(
                    signal_type="city",
                    raw_value="Rome, Italy",
                    normalized_value="Rome, Roma Capitale, Lazio, Italy",
                    latitude=41.8933203,
                    longitude=12.4829321,
                ),
            ],
            {},
        )
        assert result.label.startswith("Colosseum")
        assert result.latitude == 41.8909421
        assert result.longitude == 12.491903

    run_async_in_thread(_run())


###############################################################################
@pytest.mark.parametrize(
    ("signal_type", "raw_value", "display_name"),
    [
        ("city", "München", "München, Bayern, Deutschland"),
        ("city", "Sao Paulo", "São Paulo, Brasil"),
        ("address", "Central Station", "Central Station, Metro City, Countryland"),
    ],
)
def test_location_resolver_preserves_specific_target_with_parent_context(
    signal_type: str,
    raw_value: str,
    display_name: str,
) -> None:
    calls: list[dict[str, object]] = []

    ###############################################################################
    class _FakeNominatim:
        # -------------------------------------------------------------------------
        @staticmethod
        def normalize_component(value: str) -> str:
            decomposed = unicodedata.normalize("NFKD", value)
            return " ".join(
                decomposed.encode("ascii", "ignore").decode("ascii").lower().split()
            )

        # -------------------------------------------------------------------------
        async def extract_coordinates(
            self,
            *,
            address: str,
            city: str | None,
            country_name: str | None,
            country_code: str | None,
            expected_location_type: str | None = None,
        ) -> dict[str, object] | None:
            calls.append(
                {
                    "address": address,
                    "city": city,
                    "country_name": country_name,
                    "country_code": country_code,
                    "expected_location_type": expected_location_type,
                }
            )
            return {
                "display_name": display_name,
                "lat": 48.1,
                "lon": 11.5,
                "selected_result_type": "city" if signal_type == "city" else "station",
                "selected_result_class": "place"
                if signal_type == "city"
                else "railway",
                "address": {
                    "city": "München" if "München" in display_name else "Metro City",
                    "country": "Deutschland"
                    if "Deutschland" in display_name
                    else "Brasil"
                    if "Brasil" in display_name
                    else "Countryland",
                },
            }

    resolver = LocationResolver(nominatim_service=_FakeNominatim())
    parents = [
        LocationSignal(
            signal_type="country",
            raw_value="Deutschland"
            if "Deutschland" in display_name
            else "Brasil"
            if "Brasil" in display_name
            else "Countryland",
            confidence=0.99,
        )
    ]
    if signal_type == "address":
        parents.insert(
            0,
            LocationSignal(
                signal_type="city",
                raw_value="Metro City",
                confidence=0.2,
            ),
        )

    async def _run() -> None:
        result = await resolver.resolve_location_signals(
            [
                *parents,
                LocationSignal(
                    signal_type=signal_type, raw_value=raw_value, confidence=0.1
                ),
            ],
            {},
        )
        assert result.label == display_name
        assert result.location_type == ("city" if signal_type == "city" else "station")

    run_async_in_thread(_run())
    assert calls
    assert calls[0]["expected_location_type"] == signal_type
    assert calls[0]["country_name"] is not None
    if signal_type == "address":
        assert calls[0]["city"] == "Metro City"


###############################################################################
def test_location_resolver_accepts_compound_city_signal_from_city_boundary() -> None:

    ###############################################################################
    class _CityBoundary:
        # -------------------------------------------------------------------------
        async def extract_coordinates(self, **kwargs):  # noqa: ANN003, ANN201
            return {
                "display_name": "Harborview, Coastal Province, Republicland",
                "lat": 12.3,
                "lon": 45.6,
                "selected_result_type": "administrative",
                "selected_result_class": "administrative",
                "address": {
                    "city": "Harborview",
                    "state": "Coastal Province",
                    "country": "Republicland",
                },
            }

    resolver = LocationResolver(nominatim_service=_CityBoundary())

    async def _run() -> None:
        result = await resolver.resolve_location_signals(
            [
                LocationSignal(
                    signal_type="city",
                    raw_value="Harborview, Republicland",
                    normalized_value="Harborview, Republicland",
                )
            ],
            {},
        )
        assert result.label.startswith("Harborview")
        assert result.location_type == "city"
        assert result.city == "Harborview"

    run_async_in_thread(_run())


###############################################################################
@pytest.mark.parametrize(
    ("raw_value", "address_type", "address_key", "iso_code", "country", "resolved"),
    [
        ("Tokyo", "province", "province", "JP-13", "Japan", True),
        ("New York", "state", "state", "US-NY", "United States", False),
    ],
)
def test_location_resolver_accepts_city_subdivision_only_by_iso_code(
    raw_value: str,
    address_type: str,
    address_key: str,
    iso_code: str,
    country: str,
    resolved: bool,
) -> None:

    ###############################################################################
    class _SubdivisionBoundary:
        # -------------------------------------------------------------------------
        async def extract_coordinates(self, **kwargs):  # noqa: ANN003, ANN201
            # Nominatim's live shape: both objects are first-level boundaries
            # without a city key; only the subdivision code differs.  The
            # extent is Tokyo Metropolis, which reaches the Ogasawara Islands.
            return {
                "display_name": f"{raw_value}, {country}",
                "lat": 35.68,
                "lon": 139.76,
                "bbox": [135.8536855, 20.2145811, 154.205541, 35.8984245],
                "selected_result_type": "administrative",
                "selected_address_type": address_type,
                "address": {
                    address_key: raw_value,
                    "ISO3166-2-lvl4": iso_code,
                    "country": country,
                },
                "namedetails": {"name:en": raw_value, "ISO3166-2": iso_code},
            }

    resolver = LocationResolver(nominatim_service=_SubdivisionBoundary())

    async def _run() -> None:
        result = await resolver.resolve_location_signals(
            [LocationSignal(signal_type="city", raw_value=raw_value)], {}
        )
        if resolved:
            assert isinstance(result, ResolvedLocation)
            assert result.label == f"{raw_value}, {country}"
            assert result.location_type == "city"
            assert result.bbox == pytest.approx([139.01, 34.93, 140.51, 35.8984245])
        else:
            assert isinstance(result, ClarificationRequest)
            assert "safely resolve" in result.question

    run_async_in_thread(_run())


###############################################################################
def test_location_resolver_rejects_parent_only_geocoder_result() -> None:

    ###############################################################################
    class _ParentOnly:
        # -------------------------------------------------------------------------
        async def extract_coordinates(self, **kwargs):  # noqa: ANN003, ANN201
            return {
                "display_name": "Example City, Example Country",
                "lat": 10.0,
                "lon": 20.0,
                "selected_result_type": "country",
                "selected_result_class": "boundary",
            }

    resolver = LocationResolver(nominatim_service=_ParentOnly())

    async def _run() -> None:
        result = await resolver.resolve_location_signals(
            [LocationSignal(signal_type="city", raw_value="Example City")], {}
        )
        assert result.missing_fields == ["location"]
        assert "safely resolve" in result.question

    run_async_in_thread(_run())


###############################################################################
def test_location_resolver_clarifies_conflicting_parent_context() -> None:

    ###############################################################################
    class _ShouldNotGeocode:
        # -------------------------------------------------------------------------
        async def extract_coordinates(self, **kwargs):  # noqa: ANN003, ANN201
            raise AssertionError("conflicting parents must be rejected before lookup")

    resolver = LocationResolver(nominatim_service=_ShouldNotGeocode())

    async def _run() -> None:
        result = await resolver.resolve_location_signals(
            [
                LocationSignal(signal_type="city", raw_value="Springfield"),
                LocationSignal(signal_type="country", raw_value="Freedonia"),
                LocationSignal(signal_type="country", raw_value="Sylvania"),
            ],
            {},
        )
        assert result.missing_fields == ["location"]
        assert "conflicting" in result.reason

    run_async_in_thread(_run())


###############################################################################
def test_location_resolver_clarifies_same_level_targets() -> None:
    resolver = LocationResolver(nominatim_service=None)

    async def _run() -> None:
        result = await resolver.resolve_location_signals(
            [
                LocationSignal(signal_type="city", raw_value="Springfield"),
                LocationSignal(signal_type="city", raw_value="Shelbyville"),
            ],
            {},
        )
        assert result.missing_fields == ["location"]
        assert "Springfield" in result.question
        assert "Shelbyville" in result.question
        assert result.options == ["Springfield", "Shelbyville"]

    run_async_in_thread(_run())


###############################################################################
@pytest.mark.parametrize(
    "response",
    [None, {}, {"lat": "not-a-number", "lon": 10.0}],
)
def test_location_resolver_clarifies_empty_or_malformed_geocoder_response(
    response: dict[str, object] | None,
) -> None:

    ###############################################################################
    class _Malformed:
        # -------------------------------------------------------------------------
        async def extract_coordinates(self, **kwargs):  # noqa: ANN003, ANN201
            return response

    resolver = LocationResolver(nominatim_service=_Malformed())

    async def _run() -> None:
        result = await resolver.resolve_location_signals(
            [LocationSignal(signal_type="city", raw_value="Example City")], {}
        )
        assert result.missing_fields == ["location"]

    run_async_in_thread(_run())


###############################################################################
def test_location_resolver_surfaces_geocoder_same_level_ambiguity() -> None:

    ###############################################################################
    class _Ambiguous:
        # -------------------------------------------------------------------------
        async def extract_coordinates(self, **kwargs):  # noqa: ANN003, ANN201
            return {
                "display_name": "Springfield, North",
                "lat": 1.0,
                "lon": 2.0,
                "selected_result_type": "city",
                "ambiguous_candidates": [
                    {"display_name": "Springfield, North"},
                    {"display_name": "Springfield, South"},
                ],
            }

    resolver = LocationResolver(nominatim_service=_Ambiguous())

    async def _run() -> None:
        result = await resolver.resolve_location_signals(
            [LocationSignal(signal_type="city", raw_value="Springfield")], {}
        )
        assert result.missing_fields == ["location"]
        assert "North" in result.question and "South" in result.question

    run_async_in_thread(_run())


###############################################################################
def test_location_resolver_accepts_localized_named_poi_with_generic_descriptor() -> (
    None
):

    ###############################################################################
    class _LocalizedPoi:
        # -------------------------------------------------------------------------
        async def extract_coordinates(self, **kwargs):  # noqa: ANN003, ANN201
            return {
                "display_name": "Centre de recherche du port, Port Azure, Pays Exemple",
                "namedetails": {"name:en": "North Harbor Research Center"},
                "lat": 20.0,
                "lon": 30.0,
                "selected_result_type": "attraction",
                "selected_result_class": "tourism",
                "address": {"city": "Port Azure", "country": "Exampleland"},
            }

    resolver = LocationResolver(nominatim_service=_LocalizedPoi())

    async def _run() -> None:
        result = await resolver.resolve_location_signals(
            [
                LocationSignal(
                    signal_type="poi",
                    raw_value="North Harbor Research Center facility",
                    normalized_value="North Harbor Research Center facility",
                ),
                LocationSignal(signal_type="city", raw_value="Port Azure"),
                LocationSignal(signal_type="country", raw_value="Exampleland"),
            ],
            {},
        )
        assert result.label.startswith("Centre de recherche")
        assert result.location_type == "attraction"

    run_async_in_thread(_run())


###############################################################################
def test_location_resolver_builds_district_city_country_hierarchy_once() -> None:
    calls: list[dict[str, object]] = []

    ###############################################################################
    class _HierarchyGeocoder:
        # -------------------------------------------------------------------------
        async def extract_coordinates(self, **kwargs):  # noqa: ANN003, ANN201
            calls.append(kwargs)
            return {
                "display_name": "EUR, Rome, Lazio, Italy",
                "lat": 41.831,
                "lon": 12.466,
                "selected_result_type": "suburb",
                "selected_address_type": "suburb",
                "selected_result_class": "place",
                "confidence": 0.93,
                "bbox": [12.43, 41.80, 12.50, 41.86],
                "address": {
                    "suburb": "EUR",
                    "city": "Rome",
                    "state": "Lazio",
                    "country": "Italy",
                    "country_code": "it",
                },
                "provider": "nominatim",
                "source_url": "https://example.test/search",
            }

    resolver = LocationResolver(nominatim_service=_HierarchyGeocoder())

    async def _run() -> None:
        result = await resolver.resolve_location_signals(
            [
                LocationSignal(
                    signal_type="district",
                    raw_value="EUR district",
                    normalized_value="EUR",
                    confidence=0.9,
                ),
                LocationSignal(
                    signal_type="city",
                    raw_value="Rome",
                    normalized_value="Rome",
                    confidence=0.9,
                ),
                LocationSignal(
                    signal_type="country",
                    raw_value="Italy",
                    normalized_value="Italy",
                    confidence=0.9,
                ),
            ],
            {},
        )

        assert isinstance(result, ResolvedLocation)
        assert len(calls) == 1
        assert calls[0]["address"] == "EUR"
        assert calls[0]["city"] == "Rome"
        assert calls[0]["country_name"] == "Italy"
        assert calls[0]["expected_location_type"] == "district"
        assert result.bbox == [12.43, 41.80, 12.50, 41.86]
        assert result.hierarchy is not None
        assert result.hierarchy.target.signal_type == "district"
        assert result.hierarchy.target.raw_value == "EUR district"
        assert [item.signal_type for item in result.hierarchy.parents[:3]] == [
            "city",
            "region",
            "country",
        ]

    run_async_in_thread(_run())


###############################################################################
def test_named_signal_coordinates_are_hints_not_a_hierarchy_bypass() -> None:
    calls: list[dict[str, object]] = []

    ###############################################################################
    class _NamedEntityGeocoder:
        # -------------------------------------------------------------------------
        async def extract_coordinates(self, **kwargs):  # noqa: ANN003, ANN201
            calls.append(kwargs)
            return {
                "display_name": "EUR, Rome, Italy",
                "lat": 41.8338,
                "lon": 12.4709,
                "selected_result_type": "suburb",
                "selected_address_type": "suburb",
                "address": {
                    "suburb": "EUR",
                    "city": "Rome",
                    "country": "Italy",
                },
            }

    resolver = LocationResolver(nominatim_service=_NamedEntityGeocoder())

    async def _run() -> None:
        result = await resolver.resolve_location_signals(
            [
                LocationSignal(
                    signal_type="district",
                    raw_value="EUR district",
                    normalized_value="EUR, Rome, Italy",
                    latitude=41.8322,
                    longitude=12.4706,
                    confidence=0.8,
                    source="model",
                ),
                LocationSignal(
                    signal_type="city",
                    raw_value="Rome",
                    normalized_value="Rome",
                    confidence=0.9,
                    source="model",
                ),
            ],
            {},
        )

        assert isinstance(result, ResolvedLocation)
        assert len(calls) == 1
        assert calls[0]["address"] == "EUR, Rome, Italy"
        assert calls[0]["city"] == "Rome"
        assert result.latitude == 41.8338
        assert result.hierarchy is not None
        assert result.hierarchy.target.signal_type == "district"
        assert [item.signal_type for item in result.hierarchy.parents[:2]] == [
            "city",
            "country",
        ]

    run_async_in_thread(_run())


###############################################################################
def test_location_resolver_repairs_model_same_level_district_city_conflict() -> None:
    calls: list[dict[str, object]] = []

    ###############################################################################
    class _RelationshipGeocoder:
        # -------------------------------------------------------------------------
        async def extract_coordinates(self, **kwargs):  # noqa: ANN003, ANN201
            calls.append(kwargs)
            if kwargs["address"] == "EUR" and kwargs["city"] == "Rome":
                return {
                    "display_name": "EUR, Rome, Italy",
                    "lat": 41.831,
                    "lon": 12.466,
                    "selected_result_type": "suburb",
                    "selected_address_type": "suburb",
                    "address": {
                        "suburb": "EUR",
                        "city": "Rome",
                        "country": "Italy",
                        "country_code": "it",
                    },
                }
            return {
                "display_name": "Rome, Italy",
                "lat": 41.9028,
                "lon": 12.4964,
                "selected_result_type": "city",
                "address": {"city": "Rome", "country": "Italy"},
            }

    resolver = LocationResolver(nominatim_service=_RelationshipGeocoder())

    async def _run() -> None:
        result = await resolver.resolve_location_signals(
            [
                LocationSignal(
                    signal_type="city",
                    raw_value="EUR",
                    normalized_value="EUR",
                    source="model",
                ),
                LocationSignal(
                    signal_type="city",
                    raw_value="Rome",
                    normalized_value="Rome",
                    source="model",
                ),
            ],
            {},
        )

        assert isinstance(result, ResolvedLocation)
        assert result.label.startswith("EUR")
        assert result.hierarchy is not None
        assert result.hierarchy.target.signal_type == "district"
        assert len(calls) == 2

    run_async_in_thread(_run())


###############################################################################
def test_location_resolver_accepts_country_alias_and_preserves_raw_span() -> None:
    calls: list[dict[str, object]] = []

    ###############################################################################
    class _AliasGeocoder:
        # -------------------------------------------------------------------------
        async def extract_coordinates(self, **kwargs):  # noqa: ANN003, ANN201
            calls.append(kwargs)
            return {
                "display_name": "Cambridge, England, United Kingdom",
                "lat": 52.2053,
                "lon": 0.1218,
                "selected_result_type": "city",
                "address": {
                    "city": "Cambridge",
                    "state": "England",
                    "country": "United Kingdom",
                    "country_code": "gb",
                },
            }

    resolver = LocationResolver(nominatim_service=_AliasGeocoder())

    async def _run() -> None:
        result = await resolver.resolve_location_signals(
            [
                LocationSignal(
                    signal_type="city",
                    raw_value="Cambridge",
                    normalized_value="Cambridge, UK",
                    confidence=0.9,
                ),
                LocationSignal(
                    signal_type="country",
                    raw_value="UK",
                    normalized_value="UK",
                    confidence=0.9,
                ),
            ],
            {},
        )

        assert isinstance(result, ResolvedLocation)
        assert result.hierarchy is not None
        assert result.hierarchy.target.raw_value == "Cambridge"
        assert calls[0]["address"] == "Cambridge, UK"
        assert calls[0]["country_name"] == "UK"

    run_async_in_thread(_run())


###############################################################################
def test_location_resolver_uses_deictic_signal_as_memory_context() -> None:

    ###############################################################################
    class _ShouldNotGeocode:
        # -------------------------------------------------------------------------
        async def extract_coordinates(self, **kwargs):  # noqa: ANN003, ANN201
            raise AssertionError("deictic-only follow-up must reuse memory")

    resolver = LocationResolver(nominatim_service=_ShouldNotGeocode())

    async def _run() -> None:
        result = await resolver.resolve_location_signals(
            [LocationSignal(signal_type="deictic", raw_value="there")],
            {
                "active_location": {
                    "label": "Trastevere, Rome",
                    "latitude": 41.889,
                    "longitude": 12.469,
                    "location_type": "district",
                    "hierarchy": {
                        "target": {
                            "signal_type": "district",
                            "raw_value": "Trastevere",
                            "normalized_value": "Trastevere",
                        },
                        "parents": [],
                    },
                }
            },
        )

        assert isinstance(result, ResolvedLocation)
        assert result.source == "memory"
        assert result.hierarchy is not None
        assert result.hierarchy.target.raw_value == "Trastevere"

    run_async_in_thread(_run())


###############################################################################
def test_location_resolver_uses_active_city_as_parent_for_finer_follow_up() -> None:
    calls: list[dict[str, object]] = []

    ###############################################################################
    class _FollowUpGeocoder:
        # -------------------------------------------------------------------------
        async def extract_coordinates(self, **kwargs):  # noqa: ANN003, ANN201
            calls.append(kwargs)
            return {
                "display_name": "EUR district, Rome, Italy",
                "lat": 41.8338,
                "lon": 12.4709,
                "selected_result_type": "suburb",
                "selected_address_type": "suburb",
                "address": {
                    "suburb": "EUR",
                    "city": "Rome",
                    "country": "Italy",
                },
            }

    resolver = LocationResolver(nominatim_service=_FollowUpGeocoder())

    async def _run() -> None:
        result = await resolver.resolve_location_signals(
            [
                LocationSignal(
                    signal_type="district",
                    raw_value="EUR district",
                    normalized_value="EUR district",
                    confidence=0.9,
                    source="model",
                ),
                # The user said "there": the district refers to the active city.
                LocationSignal(signal_type="deictic", raw_value="there"),
            ],
            {
                "active_location": {
                    "label": "Rome, Italy",
                    "latitude": 41.9,
                    "longitude": 12.5,
                    "city": "Rome",
                    "country": "Italy",
                    "location_type": "city",
                    "confidence": 0.9,
                }
            },
        )

        assert isinstance(result, ResolvedLocation)
        assert len(calls) == 1
        assert calls[0]["city"] == "Rome"
        assert calls[0]["country_name"] == "Italy"
        assert result.hierarchy is not None
        assert [item.signal_type for item in result.hierarchy.parents[:2]] == [
            "city",
            "country",
        ]

    run_async_in_thread(_run())


###############################################################################
_PREVIOUS_PLACE_RESULTS = {
    "Colosseum": (
        "Colosseum, Rome, Italy",
        41.8902,
        12.4922,
        "attraction",
        "Rome",
        "Italy",
    ),
    "Brandenburg Gate": (
        "Brandenburg Gate, Berlin, Germany",
        52.5163,
        13.3777,
        "attraction",
        "Berlin",
        "Germany",
    ),
    "Shibuya": ("Shibuya, Tokyo, Japan", 35.6595, 139.7005, "suburb", "Tokyo", "Japan"),
    "main station": (
        "Main Station, Rome, Italy",
        41.9009,
        12.5016,
        "station",
        "Rome",
        "Italy",
    ),
}


def _previous_place_case(
    value: str,
    signal_type: str,
    active_city: str,
    active_country: str,
):
    calls: list[dict[str, object]] = []
    key = next(
        name for name in _PREVIOUS_PLACE_RESULTS if name.lower() in value.lower()
    )
    display, lat, lon, result_type, city, country = _PREVIOUS_PLACE_RESULTS[key]

    class Geocoder:
        async def extract_coordinates(self, **kwargs):  # noqa: ANN003, ANN201
            calls.append(kwargs)
            return {
                "display_name": display,
                "lat": lat,
                "lon": lon,
                "selected_result_type": result_type,
                "selected_address_type": result_type,
                "address": {"city": city, "country": country},
            }

    signal = LocationSignal(
        signal_type=signal_type,  # type: ignore[arg-type]
        raw_value=value,
        normalized_value=key,
        confidence=0.9,
        source="model",
    )
    memory = {
        "active_location": {
            "label": f"{active_city}, {active_country}",
            "latitude": 0.0,
            "longitude": 0.0,
            "city": active_city,
            "country": active_country,
            "location_type": "city",
            "confidence": 0.9,
        }
    }
    return LocationResolver(nominatim_service=Geocoder()), signal, memory, calls


@pytest.mark.parametrize(
    ("value", "signal_type", "active", "expected_city"),
    [
        # Independent proper names never inherit the previous city.
        ("Colosseum", "landmark", ("Paris", "France"), None),
        ("Brandenburg Gate", "landmark", ("Berlin", "Germany"), None),
        # Districts are independent unless the wording points back at context.
        ("Shibuya", "district", ("Tokyo", "Japan"), None),
        # A generic feature noun refers to the active place (centre phrases are
        # covered by the centre-phrase test).
        ("main station", "station", ("Rome", "Italy"), "Rome"),
    ],
)
def test_location_resolver_inherits_previous_place_only_for_references(
    value: str,
    signal_type: str,
    active: tuple[str, str],
    expected_city: str | None,
) -> None:
    resolver, signal, memory, calls = _previous_place_case(value, signal_type, *active)

    async def _run() -> None:
        result = await resolver.resolve_location_signals([signal], memory)
        assert isinstance(result, ResolvedLocation)
        assert len(calls) == 1
        assert calls[0]["city"] == expected_city
        if expected_city is None:
            assert calls[0]["country_name"] is None

    run_async_in_thread(_run())


def test_location_resolver_deictic_signal_makes_landmark_inherit_active_city() -> None:
    resolver, signal, memory, calls = _previous_place_case(
        "Colosseum", "landmark", "Rome", "Italy"
    )
    signals = [signal, LocationSignal(signal_type="deictic", raw_value="there")]

    async def _run() -> None:
        result = await resolver.resolve_location_signals(signals, memory)
        assert not isinstance(result, ClarificationRequest)
        assert calls[0]["city"] == "Rome"

    run_async_in_thread(_run())


def test_location_resolver_explicit_parent_is_not_duplicated() -> None:
    resolver, signal, memory, calls = _previous_place_case(
        "Colosseum", "landmark", "Rome", "Italy"
    )
    signals = [
        signal,
        LocationSignal(
            signal_type="city",
            raw_value="Rome",
            normalized_value="Rome",
            confidence=0.9,
            source="model",
        ),
    ]

    async def _run() -> None:
        result = await resolver.resolve_location_signals(signals, memory)
        assert not isinstance(result, ClarificationRequest)
        assert len(calls) == 1
        assert calls[0]["city"] == "Rome"
        assert str(calls[0]["address"]).count("Rome") <= 1

    run_async_in_thread(_run())


###############################################################################
@pytest.mark.parametrize(
    ("raw", "active_city", "expected_city"),
    [
        ("the city centre", "Rome", "Rome"),
        ("Rome city centre", "Rome", "Rome"),
        ("Berlin city centre", "Paris", "Berlin"),
        ("Rome city centre, Rome, Italy", "Rome", "Rome"),
        ("city centre, Berlin, Germany", "Paris", "Berlin"),
    ],
)
def test_location_resolver_centre_phrase_resolves_to_the_city_itself(
    raw: str, active_city: str, expected_city: str
) -> None:
    calls: list[dict[str, object]] = []

    class Geocoder:
        async def extract_coordinates(self, **kwargs):  # noqa: ANN003, ANN201
            calls.append(kwargs)
            return {
                "display_name": f"{kwargs['address']}, Country",
                "lat": 41.9,
                "lon": 12.5,
                "selected_result_type": "city",
                "selected_address_type": "city",
                "address": {"city": kwargs["address"], "country": "Country"},
            }

    resolver = LocationResolver(nominatim_service=Geocoder())
    signal = LocationSignal(
        signal_type="district",
        raw_value=raw,
        normalized_value=raw,
        confidence=0.9,
        source="model",
    )
    memory = {
        "active_location": {
            "city": active_city,
            "country": "Country",
            "location_type": "city",
        }
    }

    async def _run() -> None:
        result = await resolver.resolve_location_signals([signal], memory)
        assert isinstance(result, ResolvedLocation)
        assert result.location_type == "city"
        assert [call["address"] for call in calls] == [expected_city]
        assert calls[0]["city"] is None

    run_async_in_thread(_run())


###############################################################################
def test_location_resolver_ambiguous_street_retries_with_parent_only_after_miss() -> (
    None
):
    calls: list[dict[str, object]] = []

    class Geocoder:
        async def extract_coordinates(self, **kwargs):  # noqa: ANN003, ANN201
            calls.append(kwargs)
            if kwargs["city"] is None:
                return None
            return {
                "display_name": "Via Appia, Rome, Italy",
                "lat": 41.86,
                "lon": 12.51,
                "selected_result_type": "road",
                "selected_address_type": "road",
                "address": {"road": "Via Appia", "city": "Rome", "country": "Italy"},
            }

    resolver = LocationResolver(nominatim_service=Geocoder())
    signal = LocationSignal(
        signal_type="street",
        raw_value="Via Appia",
        normalized_value="Via Appia",
        confidence=0.9,
        source="model",
    )
    memory = {
        "active_location": {"city": "Rome", "country": "Italy", "location_type": "city"}
    }

    async def _run() -> None:
        result = await resolver.resolve_location_signals([signal], memory)
        assert isinstance(result, ResolvedLocation)
        assert [call["city"] for call in calls] == [None, "Rome"]

    run_async_in_thread(_run())


###############################################################################
def test_location_resolver_matches_local_ordinals_from_signage_to_english_display() -> (
    None
):

    ###############################################################################
    class _EnglishOrdinalGeocoder:
        # -------------------------------------------------------------------------
        async def extract_coordinates(self, **kwargs):  # noqa: ANN003, ANN201
            return {
                "display_name": (
                    "Avenue Gustave Eiffel, Quartier du Gros-Caillou, 7th Arrondissement, "
                    "Paris, Ile-de-France, Metropolitan France, 75007, France"
                ),
                "lat": 48.8576,
                "lon": 2.2956,
                "selected_result_type": "pedestrian",
                "selected_result_class": "highway",
                "selected_address_type": "road",
                "address": {
                    "pedestrian": "Avenue Gustave Eiffel",
                    "suburb": "7th Arrondissement",
                    "city": "Paris",
                    "country": "France",
                    "country_code": "fr",
                },
            }

    resolver = LocationResolver(nominatim_service=_EnglishOrdinalGeocoder())
    raw = "Avenue Gustave Eiffel, 7e Arrondissement, Paris, France"
    result = run_async_in_thread(
        resolver.resolve_location_signals(
            [LocationSignal(signal_type="street", raw_value=raw, normalized_value=raw)],
            {},
        )
    )
    assert isinstance(result, ResolvedLocation)
    assert result.latitude == 48.8576


# --- test_location_resolver_country_contract.py ---


###############################################################################
class _CountryGeocoder:
    # -------------------------------------------------------------------------
    def __init__(self, target: str, code: str, *, subordinate: bool = False) -> None:
        self.target = target
        self.code = code
        self.subordinate = subordinate

    # -------------------------------------------------------------------------
    async def extract_coordinates(self, **_: object) -> dict[str, object]:
        if self.subordinate:
            display = f"{self.target} Region, {self.target}"
            name = f"{self.target} Region"
        else:
            display = self.target
            name = self.target
        return {
            "display_name": display,
            "name": name,
            "lat": 10.0,
            "lon": 20.0,
            "selected_result_type": "administrative",
            "address": {
                "country": self.target,
                "country_code": self.code,
            },
        }


###############################################################################
@pytest.mark.parametrize(
    ("country", "code"),
    [
        ("France", "fr"),
        ("Germany", "de"),
        ("Italy", "it"),
        ("Iceland", "is"),
        ("Japan", "jp"),
        ("Switzerland", "ch"),
    ],
)
def test_country_administrative_boundary_requires_matching_country_identity(
    country: str, code: str
) -> None:
    resolver = LocationResolver(nominatim_service=_CountryGeocoder(country, code))

    result = asyncio.run(
        resolver.resolve_location_signals(
            [LocationSignal(signal_type="country", raw_value=country)], {}
        )
    )

    assert isinstance(result, ResolvedLocation)
    assert result.location_type == "country"


###############################################################################
def test_country_rejects_subordinate_administrative_region() -> None:
    resolver = LocationResolver(
        nominatim_service=_CountryGeocoder("France", "fr", subordinate=True)
    )

    result = asyncio.run(
        resolver.resolve_location_signals(
            [LocationSignal(signal_type="country", raw_value="France")], {}
        )
    )

    assert not isinstance(result, ResolvedLocation)
    assert result.missing_fields == ["location"]


###############################################################################
def test_country_rejects_mismatched_country_code() -> None:
    resolver = LocationResolver(nominatim_service=_CountryGeocoder("France", "de"))

    result = asyncio.run(
        resolver.resolve_location_signals(
            [LocationSignal(signal_type="country", raw_value="France")], {}
        )
    )

    assert not isinstance(result, ResolvedLocation)
    assert result.missing_fields == ["location"]


###############################################################################
@pytest.mark.parametrize(
    ("raw_value", "signal_type", "display", "address", "resolved"),
    [
        (
            "Greece",
            "country",
            "Greece",
            {"country": "Greece", "country_code": "gr"},
            True,
        ),
        (
            "Greece",
            "country",
            "Greece",
            {"country": "Greece", "country_code": "tr"},
            False,
        ),
        (
            "Rome, Georgia",
            "city",
            "Rome, Floyd County, Georgia, United States",
            {
                "city": "Rome",
                "county": "Floyd County",
                "state": "Georgia",
                "country": "United States",
                "country_code": "us",
            },
            True,
        ),
        (
            "Rome, Georgia",
            "city",
            "Rome, Lazio, Italy",
            {
                "city": "Rome",
                "state": "Lazio",
                "country": "Italy",
                "country_code": "it",
            },
            False,
        ),
    ],
)
def test_location_resolver_country_matching_uses_reference_catalog_and_parent_states(
    raw_value: str,
    signal_type: str,
    display: str,
    address: dict[str, str],
    resolved: bool,
) -> None:

    ###############################################################################
    class _Geocoder:
        # -------------------------------------------------------------------------
        async def extract_coordinates(self, **kwargs):  # noqa: ANN003, ANN201
            return {
                "display_name": display,
                "lat": 38.0,
                "lon": 23.0,
                "selected_result_type": "administrative"
                if signal_type == "country"
                else "city",
                "selected_address_type": "country"
                if signal_type == "country"
                else "city",
                "address": address,
                "namedetails": {"name:en": raw_value.split(",")[0]},
            }

    async def _run() -> None:
        result = await LocationResolver(
            nominatim_service=_Geocoder()
        ).resolve_location_signals(
            [LocationSignal(signal_type=signal_type, raw_value=raw_value)], {}
        )
        assert isinstance(result, ResolvedLocation) is resolved

    run_async_in_thread(_run())


###############################################################################
@pytest.mark.parametrize(
    ("name", "display", "local_name"),
    [
        ("\u6771\u4eac", "Tokyo, Japan", "\u6771\u4eac\u90fd"),
        (
            "\u0421\u0435\u043e\u0443\u043b",
            "Seoul, South Korea",
            "\u0421\u0435\u043e\u0443\u043b",
        ),
        ("\uc11c\uc6b8", "Seoul, South Korea", "\uc11c\uc6b8\ud2b9\ubcc4\uc2dc"),
        (
            "\u0627\u0644\u0642\u0627\u0647\u0631\u0629",
            "Cairo, Egypt",
            "\u0627\u0644\u0642\u0627\u0647\u0631\u0629",
        ),
    ],
)
def test_non_latin_place_names_resolve_against_local_name_details(
    name: str, display: str, local_name: str
) -> None:
    class Geocoder:
        # -------------------------------------------------------------------------
        async def extract_coordinates(self, **_kwargs):
            return {
                "display_name": display,
                "lat": 35.0,
                "lon": 139.0,
                "confidence": 0.9,
                "type": "administrative",
                "selected_result_type": "administrative",
                "namedetails": {"name": local_name, "name:en": display.split(",")[0]},
                "address": {"country": display.split(", ")[-1]},
            }

    result = run_async_in_thread(
        LocationResolver(nominatim_service=Geocoder()).resolve_location_signals(
            [
                LocationSignal(
                    signal_type="city",
                    raw_value=name,
                    normalized_value=name,
                    confidence=0.9,
                )
            ],
            {},
        )
    )

    assert isinstance(result, ResolvedLocation)
    assert result.label.startswith(display.split(",")[0])


###############################################################################
def test_symbol_only_target_asks_for_a_place_instead_of_failing() -> None:
    class Geocoder:
        async def extract_coordinates(self, **_kwargs):
            raise AssertionError("nothing to geocode")

    result = run_async_in_thread(
        LocationResolver(nominatim_service=Geocoder()).resolve_location_signals(
            [
                LocationSignal(
                    signal_type="city",
                    raw_value="\u25cb\u25cb\u25cb",
                    normalized_value="\u25cb\u25cb\u25cb",
                    confidence=0.9,
                )
            ],
            {},
        )
    )

    assert isinstance(result, ClarificationRequest)


###############################################################################
@pytest.mark.parametrize(
    "signal_type, target, display_name, result_type, accepted",
    [
        ("region", "Sahara desert", "Sahara, Tamanrasset, Algeria", "desert", True),
        (
            "poi",
            "Nile Delta",
            "Nile Nus and Pri Montessori School, Warri, Delta State, Nigeria",
            "school",
            False,
        ),
    ],
)
def test_location_resolver_matches_the_name_not_scattered_words(
    signal_type: Any, target: str, display_name: str, result_type: str, accepted: bool
) -> None:
    class _Geocoder:
        async def extract_coordinates(self, **kwargs: Any) -> dict[str, Any]:
            return {
                "display_name": display_name,
                "lat": 22.0,
                "lon": 9.0,
                "selected_result_type": result_type,
            }

    async def _run() -> None:
        result = await LocationResolver(
            nominatim_service=_Geocoder()
        ).resolve_location_signals(
            [LocationSignal(signal_type=signal_type, raw_value=target)], {}
        )
        assert (getattr(result, "latitude", None) is not None) is accepted

    run_async_in_thread(_run())
