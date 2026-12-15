from __future__ import annotations

import pytest

from server.services.agent.basemap_intent import (
    basemap_descriptions,
    match_requested_basemap,
    match_requested_basemaps,
    match_styled_basemaps,
    unsupported_basemap_styles,
)

BASEMAPS = [
    {
        "id": "osm_default",
        "metadata": {"label": "OpenStreetMap", "keywords": ["street", "street map"]},
    },
    {
        "id": "esri_world_imagery",
        "metadata": {
            "label": "Satellite Imagery",
            "keywords": ["satellite", "aerial", "from above"],
        },
    },
    {
        "id": "osm_dark",
        "metadata": {"label": "Dark Basemap", "keywords": ["dark", "night"]},
    },
    {
        "id": "positron",
        "metadata": {"label": "Positron", "keywords": ["light", "clean"]},
    },
]


###############################################################################
@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("Show Sanremo in satellite view", "esri_world_imagery"),
        ("an aerial map of Turin", "esri_world_imagery"),
        ("night map of Rome", "osm_dark"),
        ("Show Rome from above", "esri_world_imagery"),
        ("the layers above 500 m", None),
        ("satellite but dark please", None),
        ("show the light rail stations", None),
        ("show me a street map", "osm_default"),
        ("show the street names", None),
        ("show Sanremo", None),
    ],
)
def test_match_requested_basemap(message: str, expected: str | None) -> None:
    assert match_requested_basemap(message, BASEMAPS) == expected


###############################################################################
def test_basemap_descriptions_carry_label_and_keywords() -> None:
    assert basemap_descriptions(BASEMAPS)["esri_world_imagery"] == (
        "Satellite Imagery (satellite, aerial, from above)"
    )


###############################################################################
def test_match_requested_basemaps_reports_conflicting_styles() -> None:
    assert match_requested_basemaps("satellite but dark please", BASEMAPS) == [
        "esri_world_imagery",
        "osm_dark",
    ]


###############################################################################
def test_words_about_the_data_are_not_a_map_style() -> None:
    message = "Map night-time land surface temperature from satellite over Mongolia"
    assert match_styled_basemaps(message, BASEMAPS) == []
    assert match_styled_basemaps(f"{message} on a dark basemap", BASEMAPS) == [
        "osm_dark"
    ]


###############################################################################
@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("Switch to Google hybrid view", ["Google", "Hybrid"]),
        ("show it like Bing maps", ["Bing"]),
        ("Switch to satellite view", []),
    ],
)
def test_unsupported_basemap_styles_are_named(
    message: str, expected: list[str]
) -> None:
    assert unsupported_basemap_styles(message) == expected
