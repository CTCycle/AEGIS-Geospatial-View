from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any, cast

from server.common.typing import json_object

# Terms too generic to signal a basemap choice on their own.
_GENERIC_TERMS = frozenset(
    {
        "light",
        "clean",
        "places",
        "presentation",
        "contrast",
        "roads",
        "street",
        "vector",
        "navigation",
        "addresses",
    }
)
# Words that point at the centre of the place already on the map.
CENTRE_TERMS = frozenset({"center", "centre", "downtown", "centro", "middle"})
# Words that make a map-state target a layer rather than a place.
_LAYER_TERMS = frozenset({"layer", "layers", "overlay", "overlays"})
# Words that make the term before them a map style.
_STYLE_NOUNS = frozenset(
    {"map", "basemap", "background", "view", "style", "mode", "theme"}
)
# Commercial styles users name that no catalog basemap provides.
_UNSUPPORTED_STYLE_TERMS = frozenset(
    {"google", "bing", "mapbox", "apple", "yandex", "hybrid"}
)


###############################################################################
def basemap_label(item: Mapping[str, Any]) -> str:
    metadata = json_object(item.get("metadata"))
    return str(
        metadata.get("label") or item.get("name") or item.get("id") or ""
    ).strip()


###############################################################################
def basemap_terms(item: Mapping[str, Any]) -> list[str]:
    """Return the manifest keywords and map-type tags describing a basemap."""

    metadata = json_object(item.get("metadata"))
    terms: list[str] = []
    for key in ("keywords", "map_type_tags"):
        raw = metadata.get(key)
        if isinstance(raw, list):
            terms.extend(
                str(term).strip().casefold()
                for term in cast(list[object], raw)
                if str(term).strip()
            )
    return list(dict.fromkeys(terms))


###############################################################################
def basemap_descriptions(basemaps: Iterable[Mapping[str, Any]]) -> dict[str, str]:
    """Map each basemap ID to a short label + keyword description for the model."""

    descriptions: dict[str, str] = {}
    for item in basemaps:
        basemap_id = str(item.get("id") or "").strip()
        if not basemap_id:
            continue
        label = basemap_label(item)
        terms = ", ".join(basemap_terms(item))
        descriptions[basemap_id] = f"{label} ({terms})" if terms else label
    return descriptions


###############################################################################
def match_requested_basemaps(
    user_message: str, basemaps: Iterable[Mapping[str, Any]]
) -> list[str]:
    """Return every basemap whose specific keywords the message names."""

    padded = " " + " ".join(re.findall(r"\w+", user_message.casefold())) + " "
    matched: list[str] = []
    for item in basemaps:
        basemap_id = str(item.get("id") or "").strip()
        if not basemap_id:
            continue
        terms = (term for term in basemap_terms(item) if term not in _GENERIC_TERMS)
        if any(f" {term} " in padded for term in terms):
            matched.append(basemap_id)
    return matched


###############################################################################
def match_styled_basemaps(
    user_message: str, basemaps: Iterable[Mapping[str, Any]]
) -> list[str]:
    """Return the basemaps named as a map style ("dark map", "satellite view").

    On a data map the bare words describe the data instead: "night-time
    temperature from satellite" asks for neither a dark nor a satellite basemap.
    """

    words = re.findall(r"\w+", user_message.casefold())
    styled = [
        " ".join(words[max(0, index - 2) : index])
        for index, word in enumerate(words)
        if word in _STYLE_NOUNS
    ]
    return match_requested_basemaps(" | ".join(styled), basemaps)


###############################################################################
def names_basemap_style(text: str, basemaps: Iterable[Mapping[str, Any]]) -> bool:
    """Return whether the text names a catalog basemap by label or keyword."""

    if match_requested_basemaps(text, basemaps):
        return True
    padded = " " + " ".join(re.findall(r"\w+", text.casefold())) + " "
    return any(
        (label := " ".join(re.findall(r"\w+", basemap_label(item).casefold())))
        and f" {label} " in padded
        for item in basemaps
    )


###############################################################################
def match_requested_basemap(
    user_message: str, basemaps: Iterable[Mapping[str, Any]]
) -> str | None:
    """Return the one basemap the message names, or None if unclear."""

    matched = match_requested_basemaps(user_message, basemaps)
    return matched[0] if len(matched) == 1 else None


###############################################################################
def refers_to_layer(text: str) -> bool:
    """Return whether a target names a map layer ("the earthquake layer"), not a place."""

    return bool(set(re.findall(r"\w+", text.casefold())) & _LAYER_TERMS)


# Reserved target for "this area" requests: the viewport the user sees.
_CURRENT_VIEW_NAMES = frozenset({"current map view", "current view"})


###############################################################################
def names_current_view(text: str) -> bool:
    """Return whether the text is the reserved name of the view the user sees."""

    return " ".join(text.casefold().replace("_", " ").split()) in _CURRENT_VIEW_NAMES


###############################################################################
def names_centre(text: str) -> bool:
    """Return whether the text points at a place's centre ("the city centre")."""

    return bool(set(re.findall(r"\w+", text.casefold())) & CENTRE_TERMS)


###############################################################################
def unsupported_basemap_styles(user_message: str) -> list[str]:
    """Return third-party basemap styles the message names that the catalog lacks."""

    words = re.findall(r"\w+", user_message.casefold())
    return [
        word.capitalize()
        for word in dict.fromkeys(words)
        if word in _UNSUPPORTED_STYLE_TERMS
    ]


###############################################################################
def refers_to_basemap(text: str, basemaps: Iterable[Mapping[str, Any]]) -> bool:
    """Return whether a route target names a basemap rather than a place or layer."""

    words = set(re.findall(r"\w+", text.casefold()))
    if words & {"basemap", "basemaps"}:
        return True
    for item in basemaps:
        known = {
            *basemap_terms(item),
            *re.findall(r"\w+", basemap_label(item).casefold()),
        }
        if known & words:
            return True
    return False
