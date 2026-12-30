from __future__ import annotations

import re
from collections.abc import Collection, Sequence

_NUMBER_WORDS = {
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
}
_NUMBER_WORD = re.compile(r"\b(?:" + "|".join(_NUMBER_WORDS) + r")\b", re.IGNORECASE)
_COUNT_CLAIM = re.compile(
    # A digit inside a name ("PM2.5 layer", "END-2022 layer") is not a count.
    # A count and its noun share a line; "PM10: 14" above "The map layer" do not.
    r"(?<![\w.-])(?P<n>\d+|" + "|".join(_NUMBER_WORDS) + r"|both)[^\S\n]+"
    # "one point per city" counts points, not cities; "40 as one layer" is 1 layer.
    r"(?:(?!(?:per|each|every|as|in|on)\b)[a-z-]+[^\S\n]+){0,2}?"
    r"(?P<noun>layers?|markers?|overlays?|pins?|places?|locations?|cities|city)\b",
    re.IGNORECASE,
)
_LAYER_NOUNS = {"layer", "layers", "overlay", "overlays"}
# A count of mapped records ("all 205 events", "25 features") claimed in a
# sentence that says it is on the map. The number may not exceed what rendered.
_MAP_ITEM_CLAIM = re.compile(
    r"(?<!\bof )(?<!\bof the )(?<!\bout of )\b(?P<n>\d{1,3}(?:,\d{3})+|\d+)\s+"
    r"(?:[a-z-]+\s+){0,2}?(?:events?|features?|records?|results?|points?|items?|"
    r"earthquakes?|quakes?|incidents?|sites?|stations?|observations?)\b",
    re.IGNORECASE,
)
# Records said to be left out ("199 features outside the area removed") are
# the opposite of a claim that they are on the map.
_LEFT_OUT = (
    r"(?:removed|excluded|omitted|discarded|dropped|trimmed|left out|filtered out)"
)
_LEFT_OUT_BEFORE = re.compile(rf"\b{_LEFT_OUT}\s+(?:the\s+)?$", re.IGNORECASE)
_LEFT_OUT_AFTER = re.compile(rf"^[^,.;:()]{{0,60}}\b{_LEFT_OUT}\b", re.IGNORECASE)
_MAP_CONTEXT = re.compile(
    r"\b(?:map|plotted|rendered|displayed|drawn|markers?|pins?|layer)\b", re.IGNORECASE
)
_SENTENCE_BREAK = re.compile(r"(?<=[.!?;])\s+|\n+")
_COMPLETENESS = re.compile(
    r"\b(complete|completed|completely|fully|successfully|everything|"
    r"all (?:the )?requested)\b",
    re.IGNORECASE,
)
_DISCLOSURE = re.compile(
    r"\b(unavailable|could not|couldn't|cannot|can not|can't|can’t|not able|unable|missing|only|partial(?:ly)?|"
    r"no data|not (?:available|completed|retrieved)|failed|ambiguous|unresolved)\b",
    re.IGNORECASE,
)
_MAP_CLAIM = re.compile(
    r"\b(?:the map (?:now )?(?:shows|displays|contains|is showing)|on the map|"
    r"map (?:overlay|layer)s?|(?:I(?:'ve| have)?|we) (?:prepared|created|built|added|drawn) (?:the |a )?map)",
    re.IGNORECASE,
)
_TRUNCATION_DISCLOSURE = re.compile(
    r"\b(?:only|limited|truncated|subset|top \d+|first \d+|cut)\b", re.IGNORECASE
)
# Numbers an answer cites with a unit that evidence can confirm.
_UNIT_NUMBER = re.compile(
    r"(?<![\w.])(?P<n>-?\d+(?:\.\d+)?)\s?(?P<unit>°\s?[CF]?|m/s|km/h|kph|mph|hPa)(?!\w)"
    r"|\b(?:magnitude\s+|(?-i:M)\s?)(?P<m>\d+(?:\.\d+)?)\b",
    re.IGNORECASE,
)
# A bound restated from the request ("above 30 °C"), not a measured value.
_BOUND_BEFORE = re.compile(
    r"(?:\b(?:above|over|exceeding|below|under|at (?:least|most)|(?:more|greater|less|"
    r"higher|lower|hotter|warmer|colder|cooler) than)|[<>≤≥]=?)\s*$",
    re.IGNORECASE,
)
# A layer reported removed or hidden; only a committed map edit supports it.
_LAYER_EDIT_CLAIM = re.compile(
    r"\b(?:remov(?:ed|ing)|delet(?:ed|ing)|cleared|hidden|hid|taken off|turned off|switched off)\b",
    re.IGNORECASE,
)
# Data reported as received; imagery that never loaded delivered none.
_RECEIVED_CLAIM = re.compile(
    r"\b(?:data|imagery|values|measurements|records)\b(?P<gap>[^.!?;\n]{0,40}?)"
    r"\b(?:retrieved|fetched|obtained|received|downloaded)\b"
    r"|\b(?:retrieved|fetched|obtained|received|downloaded)\b[^.!?;\n]{0,24}?"
    r"\b(?:data|imagery|values|measurements|records)\b",
    re.IGNORECASE,
)
_NEGATIVE_WORD = re.compile(
    r"\b(?:not|no|never|none|nothing|cannot|unable|failed|without)\b|n['’]t\b",
    re.IGNORECASE,
)
_LAYER_WORD = re.compile(r"\b(?:layers?|overlays?)\b", re.IGNORECASE)
# A coordinate cited with a hemisphere ("45.76° N", "4.83 E") or an axis label
# ("latitude 41.89", "lon: -3.7"); either names the axis the value must match.
_HEMISPHERE_COORDINATE = re.compile(
    # A minus after a digit or degree sign is a range dash ("37-46°E").
    r"(?P<sign>(?<![\w.°])-)?(?<![\w.])"
    r"(?:(?P<deg>\d+(?:\.\d+)?)\s?°|(?P<dec>\d+\.\d+))\s?(?P<h>[NSEW])(?![A-Za-z])"
)
# The first value of a range whose hemisphere follows the second
# ("37.25–46.94°E" cites both values as longitudes).
_HEMISPHERE_RANGE_START = re.compile(
    r"(?P<sign>(?<![\w.°])-)?(?<![\w.])(?P<n>\d+(?:\.\d+)?)\s?°?\s?(?:–|—|-|to)\s?"
    r"(?=-?\d+(?:\.\d+)?\s?°?\s?(?P<h>[NSEW])(?![A-Za-z]))"
)
_LABELLED_COORDINATE = re.compile(
    r"\b(?P<axis>lat(?:itude)?|lon(?:gitude)?|lng)\b\s*(?:of|is|=|:)?\s*"
    r"(?P<n>-?\d+(?:\.\d+)?)(?!\d)",
    re.IGNORECASE,
)
_ANY_NUMBER = re.compile(r"(?<![\w.])-?\d+(?:\.\d+)?(?!\w)")
_NEGATION = re.compile(
    r"(?:\bnot|n't|\bnever|\bunable to|\bno)\s+(?:\w+\s+){0,2}$", re.IGNORECASE
)
# "couldn't get them to draw on the map": the clause denies what follows.
_DENIED_CLAUSE = re.compile(
    r"(?:\bnot|n't|\bnever|\bnothing|\bunable to)\b[^.!?;:,\n]*$", re.IGNORECASE
)
# "can be shown on the map" offers a map; it does not describe one.
# "I can still put London on the map" offers; "you can see fires on the map" claims.
_OFFER = re.compile(
    r"\b(?:can|could|may|might|would)\s+(?:\w+\s+){0,2}$"
    r"|\b(?:I|we)\s+(?:can|could|would)\s+(?:still |also |instead )?"
    r"(?:put|show|add|place|mark|display|draw|centre|center)\b[^.!?;\n]*$",
    re.IGNORECASE,
)


_TIME_ZONE_DIFFERENCE = re.compile(
    r"\b(?:different|separate)\s+time[\s-]?zones?\b|\btime[\s-]?zones?\s+differ",
    re.IGNORECASE,
)
_SENTENCE_PARTS = re.compile(r"((?<=[.!?;])\s+|\n+)")
_OMISSION_PREFIX = "does not disclose: "
_RENDER_PENDING = re.compile(
    r"\bawaiting (?:the )?render\w*|\bonce it renders\b|\bis (?:now )?rendering\b",
    re.IGNORECASE,
)


# -----------------------------------------------------------------------------
def only_omissions(violations: Sequence[str]) -> bool:
    """Whether every violation is a missing disclosure, which appending repairs."""

    return bool(violations) and all(
        item.startswith(_OMISSION_PREFIX) for item in violations
    )


# -----------------------------------------------------------------------------
def drop_unsupported_time_zone_claims(text: str, utc_offsets: Collection[float]) -> str:
    """Remove sentences claiming a time-zone difference the evidence does not show.

    Such a claim is an aside no tool verified; dropping only that sentence keeps
    the verified answer around it. An answer that is nothing but the claim stays.
    """

    if len(utc_offsets) > 1:
        return text
    parts = _SENTENCE_PARTS.split(text)
    kept: list[str] = []
    for sentence, separator in zip(parts[::2], [*parts[1::2], ""], strict=True):
        claim = _TIME_ZONE_DIFFERENCE.search(sentence)
        if claim and not _NEGATION.search(
            sentence[max(0, claim.start() - 24) : claim.start()]
        ):
            continue
        kept.extend((sentence, separator))
    return "".join(kept).strip() or text


# -----------------------------------------------------------------------------
def _mentions(text: str, name: str) -> bool:
    cleaned = name.strip()
    if not cleaned:
        return False
    return (
        re.search(rf"(?<!\w){re.escape(cleaned)}(?!\w)", text, re.IGNORECASE)
        is not None
    )


# -----------------------------------------------------------------------------
def value_is_supported(raw: str, unit: str, evidence: Sequence[float]) -> bool:
    """Whether evidence supports a cited value: a datum, a difference or a conversion."""

    value = float(raw)
    decimals = len(raw.split(".")[1]) if "." in raw else 0
    tolerance = 0.5 * 10**-decimals + 1e-9
    candidates = {round(item, 6) for item in evidence}
    if unit.upper().endswith("F"):
        candidates |= {round(item * 9 / 5 + 32, 6) for item in candidates}
    if any(abs(value - item) <= tolerance for item in candidates):
        return True
    ordered = sorted(candidates)
    return any(
        abs(abs(a - b) - abs(value)) <= tolerance for a in ordered for b in ordered
    )


# -----------------------------------------------------------------------------
def _cites_any(cited: Sequence[str], values: Sequence[float]) -> bool:
    for raw in cited:
        tolerance = 0.5 * 10 ** -(len(raw.split(".")[1]) if "." in raw else 0) + 1e-9
        if any(abs(float(raw) - value) <= tolerance for value in values):
            return True
    return False


# -----------------------------------------------------------------------------
def _coordinate_violation(
    text: str, latitudes: Sequence[float], longitudes: Sequence[float]
) -> str | None:
    """Return the first cited coordinate that is swapped or in the wrong hemisphere.

    A hemisphere letter or an axis label fixes which axis a value belongs to,
    so "4.83° N" for a place at 45.76 N, 4.83 E is rejected as swapped even
    though 4.83 is one of the place's numbers. Values matching neither axis,
    such as viewport bounds or extents, are left to the evidence checks.
    """

    cited: list[tuple[str, float, str]] = []
    for match in (
        *_HEMISPHERE_COORDINATE.finditer(text),
        *_HEMISPHERE_RANGE_START.finditer(text),
    ):
        named = match.groupdict()
        raw = named.get("n") or named.get("deg") or named["dec"]
        hemisphere = named["h"]
        # "-3°E" and the redundant "-3°W" both lie west.
        sign = -1.0 if hemisphere in "SW" or named["sign"] else 1.0
        cited.append((raw, sign * float(raw), "lat" if hemisphere in "NS" else "lon"))
    for match in _LABELLED_COORDINATE.finditer(text):
        raw = match.group("n")
        axis = "lat" if match.group("axis").lower().startswith("lat") else "lon"
        cited.append((raw.lstrip("-"), float(raw), axis))
    for raw, value, axis in cited:
        own, other = (
            (latitudes, longitudes) if axis == "lat" else (longitudes, latitudes)
        )
        if not own:
            continue
        # One unit in the last cited place accepts rounded and truncated values.
        tolerance = 10 ** -(len(raw.split(".")[1]) if "." in raw else 0) + 1e-9
        if any(abs(value - item) <= tolerance for item in own):
            continue
        name = "latitude" if axis == "lat" else "longitude"
        if any(abs(abs(value) - abs(item)) <= tolerance for item in other):
            return f"cites {raw} as a {name}, but it is the place's other axis (swapped coordinates)"
        if any(abs(abs(value) - abs(item)) <= tolerance for item in own):
            return f"cites {raw} as a {name} in the wrong hemisphere"
    return None


###############################################################################
def _left_out(sentence: str, count: re.Match[str]) -> bool:
    """Whether a count of records is said to have been left out."""

    return bool(
        _LEFT_OUT_BEFORE.search(sentence[: count.start()])
        or _LEFT_OUT_AFTER.search(sentence[count.end() :])
    )


###############################################################################
def _counts_left_out(sentence: str) -> bool:
    return any(_left_out(sentence, item) for item in _MAP_ITEM_CLAIM.finditer(sentence))


###############################################################################
def check_final_answer(
    text: str,
    *,
    target_names: Sequence[str],
    other_places: Sequence[str] = (),
    layer_count: int | None = None,
    feature_count: int | None = None,
    unmet: Sequence[str] = (),
    unresolved_targets: Sequence[str] = (),
    required_targets: Sequence[Sequence[str]] = (),
    undelivered: Sequence[str] = (),
    map_rendered: bool | None = None,
    evidence_numbers: Sequence[float] = (),
    truncations: Sequence[tuple[int, int]] = (),
    layer_edits: int | None = None,
    has_hidden_layers: bool = False,
    cite_groups: Sequence[Sequence[float]] = (),
    latitudes: Sequence[float] = (),
    longitudes: Sequence[float] = (),
    prior_numbers: Sequence[float] = (),
    stated_numbers: Sequence[float] = (),
    cell_counts: Sequence[int] = (),
    render_settled: bool = False,
    imagery_unloaded: bool = False,
) -> list[str]:
    """Return the claims in ``text`` that the verified run facts contradict.

    ``other_places`` are places the run knows about that are not targets of
    the request; ``layer_count`` is the number of visible committed overlays
    and ``feature_count`` the number of rendered point features. Either is
    ``None`` when unknown, which skips the matching claim check.
    ``unresolved_targets`` are requested places no resolution answered to; an
    answer may name them only to disclose that they were not shown.
    ``required_targets`` lists, per resolved target of a multi-place request,
    the spellings that name it; an answer must name every one of them.
    ``undelivered`` describes unmet or failed obligations the answer must
    disclose; ``map_rendered`` is False when no verified map exists, so the
    answer may not describe map content; ``evidence_numbers`` are the values
    the run's data carries, which numbers cited with a unit must match; and
    ``truncations`` are (shown, total) layers whose records were cut; and
    ``layer_edits`` counts the layers the committed map-state diff removed or
    hid (``None`` skips the claim check); and ``cite_groups`` are the figures an
    analysis answer must cite: one of each group, or, for several groups, the
    difference between two of them; ``latitudes`` and ``longitudes`` are the
    resolved places' and inspected records' positions, which a number with a
    bare degree sign may cite and a hemisphere or axis label must match;
    and ``prior_numbers`` are values earlier turns verified, which an answer may
    repeat but not derive from (their long series would support any difference);
    ``stated_numbers`` are values the user's message states, which an answer may
    repeat as the requested bound ("above 30 °C") but not as a measurement;
    ``cell_counts`` are the records behind drawn grid cells, per cell and per
    source: a heatmap of 112 cells does show 458 events;
    and ``imagery_unloaded`` is set when the only sources were imagery whose map
    failed, so no data of theirs was ever received.
    """

    # "−73 °C" with a typographic minus is a negative number, not 73.
    text = text.replace("\u2212", "-")
    violations: list[str] = []
    targets = {name.strip().lower() for name in target_names if name.strip()}

    if render_settled and (pending := _RENDER_PENDING.search(text)):
        violations.append(
            f"says the render is pending ({pending.group(0)!r}) after it was verified"
        )

    if targets:
        for place in other_places:
            if place.strip().lower() not in targets and _mentions(text, place):
                violations.append(
                    f"names '{place.strip()}', which is not a resolved target"
                )

    for match in _COUNT_CLAIM.finditer(text):
        raw = match.group("n").lower()
        claimed = (
            2 if raw == "both" else int(raw) if raw.isdigit() else _NUMBER_WORDS[raw]
        )
        verified = (
            layer_count
            if match.group("noun").lower() in _LAYER_NOUNS
            else feature_count
        )
        if verified is not None and claimed > verified:
            violations.append(f"claims {match.group(0)!r} but only {verified} verified")

    for sentence in _SENTENCE_BREAK.split(text):
        if not _MAP_CONTEXT.search(sentence) or _TRUNCATION_DISCLOSURE.search(sentence):
            continue
        for match in _MAP_ITEM_CLAIM.finditer(sentence):
            if _left_out(sentence, match):
                continue
            claimed = int(match.group("n").replace(",", ""))
            cut_total = any(claimed == total > shown for shown, total in truncations)
            if cut_total or (
                feature_count is not None
                and claimed > feature_count
                and not (feature_count and claimed in cell_counts)
            ):
                violations.append(
                    f"claims {match.group(0)!r} on the map but the map shows "
                    f"{feature_count if feature_count is not None else 'fewer'}"
                )
                break

    for spellings in required_targets:
        if spellings and not any(_mentions(text, spelling) for spelling in spellings):
            violations.append(f"does not name the requested place '{spellings[0]}'")

    if not _DISCLOSURE.search(text):
        for name in unresolved_targets:
            if _mentions(text, name):
                violations.append(
                    f"names '{name}' without disclosing it was not resolved"
                )

    if unmet and not _DISCLOSURE.search(text):
        for match in _COMPLETENESS.finditer(text):
            if not _NEGATION.search(text[max(0, match.start() - 24) : match.start()]):
                violations.append(
                    f"uses completeness wording ({match.group(0)!r}) while the result is incomplete"
                )
                break

    if undelivered and not _DISCLOSURE.search(text):
        violations.append(_OMISSION_PREFIX + "; ".join(undelivered))

    if map_rendered is False:
        for match in _MAP_CLAIM.finditer(text):
            before = text[max(0, match.start() - 24) : match.start()]
            clause = text[max(0, match.start() - 80) : match.start()]
            if not (
                _NEGATION.search(before)
                or _DENIED_CLAUSE.search(clause)
                or _OFFER.search(clause)
            ):
                violations.append(
                    f"describes map content ({match.group(0)!r}) but no map was verified"
                )
                break

    if imagery_unloaded:
        for match in _RECEIVED_CLAIM.finditer(text):
            before = text[max(0, match.start() - 40) : match.start()]
            clause = re.split(r"[.!?;,\n]", before)[-1] + match.group(0)
            if not _NEGATIVE_WORD.search(clause):
                violations.append(
                    f"says data was received ({match.group(0)!r}) but the imagery never loaded"
                )
                break

    for shown, total in truncations:
        if str(total) not in text and not _TRUNCATION_DISCLOSURE.search(text):
            violations.append(
                f"{_OMISSION_PREFIX}the map layer shows {shown} of {total} records"
            )

    if layer_edits == 0:
        for sentence in _SENTENCE_BREAK.split(text):
            claim = _LAYER_EDIT_CLAIM.search(sentence)
            if (
                claim
                # "Loaded but hidden" describes a layer that is switched off.
                and not (has_hidden_layers and claim.group(0).casefold() == "hidden")
                and _LAYER_WORD.search(sentence)
                # "199 features outside the area removed" counts records.
                and not _counts_left_out(sentence)
                and not _NEGATION.search(
                    sentence[max(0, claim.start() - 24) : claim.start()]
                )
            ):
                violations.append(
                    f"claims a layer was changed ({claim.group(0)!r}) but the map edit removed or hid none"
                )
                break

    if evidence_numbers:
        for match in _UNIT_NUMBER.finditer(text):
            raw = match.group("n") or match.group("m")
            unit = match.group("unit") or ""
            if (
                unit == "°" and _cites_any([raw], [*latitudes, *longitudes])
            ) or _cites_any([raw], prior_numbers):
                continue
            if _BOUND_BEFORE.search(text[: match.start()]) and _cites_any(
                [raw], stated_numbers
            ):
                continue
            if not value_is_supported(raw, unit, evidence_numbers):
                violations.append(
                    f"cites {match.group(0)!r}, which the evidence does not support"
                )
                break

    if coordinate := _coordinate_violation(text, latitudes, longitudes):
        violations.append(coordinate)

    groups = [group for group in cite_groups if group]
    if groups:
        # "Six pharmacies lie within 300 m" cites the count as a word.
        cited = [
            *_ANY_NUMBER.findall(text),
            *(
                str(_NUMBER_WORDS[word.casefold()])
                for word in _NUMBER_WORD.findall(text)
            ),
        ]
        differences = [
            abs(a - b)
            for i, first in enumerate(groups)
            for second in groups[i + 1 :]
            for a in first
            for b in second
        ]
        if not all(_cites_any(cited, group) for group in groups) and not (
            len(groups) > 1 and _cites_any(cited, differences)
        ):
            violations.append(
                "cites no value for the requested result although the evidence has them"
            )

    return violations
