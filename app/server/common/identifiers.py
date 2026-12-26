"""Stable identifiers shared by native agent boundaries."""

from __future__ import annotations

import re
import unicodedata

# "46.0037, 8.9511": a bare latitude/longitude pair (bounds checked separately).
COORDINATE_PAIR_RE = re.compile(
    r"^\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+))\s*[,;\s]\s*"
    r"([+-]?(?:\d+(?:\.\d*)?|\.\d+))\s*$"
)
_DEGREES = r"[+-]?(?:\d+(?:\.\d+)?|\.\d+)"
LABELED_COORDINATE_PAIR_RE = re.compile(
    r"\b(?P<first_axis>latitude|longitude|lat|lon|lng)\b\s*[:=]?\s*"
    rf"(?P<first>{_DEGREES})\s*(?:[,;]\s*|\band\s+|\s+)"
    r"(?P<second_axis>latitude|longitude|lat|lon|lng)\b\s*[:=]?\s*"
    rf"(?P<second>{_DEGREES})(?!\w|\.\d)",
    re.IGNORECASE,
)

# Typographic minus signs models and users paste in place of "-".
MINUS_SIGNS = str.maketrans(
    {"\u2212": "-", "\u2012": "-", "\u2013": "-", "\u2014": "-"}
)


def _hemisphere_component(n: int) -> str:
    return (
        rf"(?:(?<![A-Za-z])(?P<pre{n}>[NSEW])\s*)?(?P<sign{n}>[+-])?"
        rf"(?<![\d.])(?P<deg{n}>\d+(?:\.\d+)?)\s*(?:\u00b0|\u00ba|deg(?:rees?)?)?\s*"
        rf"(?:(?P<min{n}>\d+(?:\.\d+)?)\s*['\u2032]\s*"
        rf"(?:(?P<sec{n}>\d+(?:\.\d+)?)\s*(?:\"|\u2033|'')\s*)?)?"
        # A leading letter already names the axis, so a trailing one is the next pair's.
        rf"(?:(?(pre{n})(?!)|(?P<post{n}>[NSEW])(?![A-Za-z])))?"
    )


# Hemisphere-letter, degree-sign, decimal-minute and DMS pairs, in either
# order: "47.3769N 8.5417E", "N 40.7128 W 74.0060", "40°26'46\"N 79°58'56\"W".
HEMISPHERE_PAIR_RE = re.compile(
    rf"(?<![\w.]){_hemisphere_component(1)}\s*[,;]?\s*{_hemisphere_component(2)}(?!\w|\.\d)",
    re.IGNORECASE,
)


###############################################################################
def normalize_target_key(value: str) -> str:
    """Return a punctuation- and accent-insensitive target identity."""

    # Only accents are dropped: stripping to ASCII would erase every
    # non-Latin name (東京, Москва) and leave an empty identity.
    normalized = unicodedata.normalize("NFKD", str(value or ""))
    plain = "".join(char for char in normalized if not unicodedata.combining(char))
    plain = unicodedata.normalize("NFC", plain)  # recompose Hangul syllables
    plain = re.sub(r"(?<=\w)\.(?=\w)", "", plain)
    plain = re.sub(r"[\W_]+", " ", plain)
    return " ".join(plain.casefold().split())


###############################################################################
def location_ref_matches(requested: str, key: str, label: str | None) -> bool:
    """A resolved location answers to its reference key and its resolved label.

    The router and the model qualify the same place differently ("Springfield,
    Illinois" vs "Springfield, Illinois, United States"), so a reference also
    matches when it starts with the resolved place name and every remaining
    qualifier appears in that key or label. A parent such as "France" never
    matches a resolved "Paris, France" because the leading name differs.
    """

    if _matches(requested, key, label):
        return True
    # A parenthetical remark ("Gatineau (across from Ottawa)") is commentary
    # the geocoded label never repeats.
    plain = re.sub(r"\([^)]*\)", " ", requested)
    return plain != requested and _matches(plain, key, label)


###############################################################################
def _matches(requested: str, key: str, label: str | None) -> bool:
    point = parse_coordinate_pair(requested)
    if point is not None:
        return any(
            point == parse_coordinate_pair(candidate)
            for candidate in (key, label or "")
        )
    target = normalize_target_key(requested)
    if not target:
        return False
    target_tokens = target.split()
    for candidate in (key, label or ""):
        if target == normalize_target_key(candidate):
            return True
        name = normalize_target_key(candidate.split(",", 1)[0]).split()
        if (
            name
            and target_tokens[: len(name)] == name
            and set(target_tokens[len(name) :])
            <= set(normalize_target_key(candidate).split())
        ):
            return True
    return False


###############################################################################
def parse_coordinate_pair(value: str) -> tuple[float, float] | None:
    """Return (latitude, longitude) when ``value`` is a valid coordinate pair."""

    pair = coordinate_values(value)
    if pair is None:
        return None
    latitude, longitude = pair
    if not -90 <= latitude <= 90 or not -180 <= longitude <= 180:
        return None
    return latitude, longitude


###############################################################################
def coordinate_values(value: str) -> tuple[float, float] | None:
    """Read a complete bare or axis-labeled pair without validating bounds."""

    value = value.translate(MINUS_SIGNS)
    match = COORDINATE_PAIR_RE.fullmatch(value)
    if match is not None:
        first, second = match.groups()
        return float(first), float(second)
    match = LABELED_COORDINATE_PAIR_RE.fullmatch(value.strip())
    if match is None:
        return hemisphere_pair_values(value)
    first_latitude = match["first_axis"].casefold().startswith("lat")
    second_latitude = match["second_axis"].casefold().startswith("lat")
    if first_latitude == second_latitude:
        return None
    first, second = float(match["first"]), float(match["second"])
    return (first, second) if first_latitude else (second, first)


###############################################################################
def hemisphere_pair_values(value: str) -> tuple[float, float] | None:
    """Read a pair written with hemisphere letters, degree signs or DMS."""

    match = HEMISPHERE_PAIR_RE.fullmatch(value.translate(MINUS_SIGNS).strip())
    return hemisphere_match_values(match) if match is not None else None


###############################################################################
def hemisphere_match_values(match: re.Match[str]) -> tuple[float, float] | None:
    """(latitude, longitude) of a HEMISPHERE_PAIR_RE match, or None if mixed up."""

    letters: list[str] = []
    values: list[float] = []
    for n in (1, 2):
        if match[f"pre{n}"] and match[f"post{n}"]:
            return None
        letter = (match[f"pre{n}"] or match[f"post{n}"] or "").upper()
        degrees = float(match[f"deg{n}"])
        degrees += (
            float(match[f"min{n}"] or 0) / 60 + float(match[f"sec{n}"] or 0) / 3600
        )
        if match[f"sign{n}"] == "-" or letter in ("S", "W"):
            degrees = -abs(degrees)
        letters.append(letter)
        values.append(degrees)
    text = match.group(0)
    # Bare "1.5 2.5" is not a notation; some letter, minute or degree mark is needed.
    if not (
        any(letters)
        or match["min1"]
        or match["min2"]
        or re.search("[\u00b0\u00ba]|deg", text, re.I)
    ):
        return None
    first, second = letters
    if first in ("N", "S", "") and second in ("E", "W", ""):
        return values[0], values[1]
    if first in ("E", "W", "") and second in ("N", "S", ""):
        return values[1], values[0]
    return None


###############################################################################
def mentions_coordinates(value: str) -> bool:
    return (
        re.search(r"\b(?:coordinates?|latitude|longitude)\b", value, re.IGNORECASE)
        is not None
    )


__all__ = [
    "COORDINATE_PAIR_RE",
    "HEMISPHERE_PAIR_RE",
    "MINUS_SIGNS",
    "LABELED_COORDINATE_PAIR_RE",
    "coordinate_values",
    "hemisphere_match_values",
    "hemisphere_pair_values",
    "location_ref_matches",
    "mentions_coordinates",
    "normalize_target_key",
    "parse_coordinate_pair",
]
