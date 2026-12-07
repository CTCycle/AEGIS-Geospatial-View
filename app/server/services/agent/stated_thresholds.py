"""Numeric bounds the user states for a capability's declared threshold filters.

Route models drop or misspell filters such as "magnitude 5 or higher"; a
dropped bound silently widens the provider query. The manifest declares which
thresholds a capability accepts and the words users write for them, so the
server binds the user's own bound instead of trusting the model to copy it.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

from server.common.typing import json_array

_NUMBER = r"(?P<n>\d+(?:\.\d+)?)"
_COMPARATORS = {
    "minimum": (
        r"(?:>=|≥|=>|>|at\s+least|of\s+at\s+least|greater\s+than|more\s+than|"
        r"above|over|exceeding|no\s+less\s+than|minimum(?:\s+of)?)",
        r"(?:\+|\s*or\s+(?:higher|greater|more|above|larger|bigger|stronger)|"
        r"\s*and\s+(?:above|up|higher|over))",
    ),
    "maximum": (
        r"(?:<=|≤|<|at\s+most|less\s+than|below|under|no\s+more\s+than|up\s+to|"
        r"maximum(?:\s+of)?)",
        r"(?:\s*or\s+(?:lower|less|below|smaller|weaker)|\s*and\s+(?:below|under|lower))",
    ),
}


###############################################################################
def stated_thresholds(
    user_message: str, threshold_filters: Iterable[Mapping[str, Any]]
) -> dict[str, float]:
    """Return {filter key: bound} for each declared threshold the message states."""

    bound_values: dict[str, float] = {}
    for item in threshold_filters:
        key = str(item.get("filter") or "").strip()
        bound = str(item.get("bound") or "")
        terms = [
            term
            for term in json_array(item.get("terms"))
            if isinstance(term, str) and term.strip()
        ]
        if not key or bound not in _COMPARATORS or not terms:
            continue
        prefix, suffix = _COMPARATORS[bound]
        term = "(?:" + "|".join(re.escape(t) for t in terms) + ")"
        patterns = (
            # "magnitude 5 or higher", "M5+", "magnitude of 5 and above"
            rf"\b{term}\s*(?:of\s+)?{_NUMBER}{suffix}",
            # "magnitude at least 5", "magnitude >= 5"
            rf"\b{term}\s*(?:of\s+)?{prefix}\s*{_NUMBER}\b",
            # "at least magnitude 5", "above M 5"
            rf"{prefix}\s+{term}\s*{_NUMBER}\b",
        )
        for pattern in patterns:
            match = re.search(pattern, user_message, re.IGNORECASE)
            if match is not None:
                bound_values[key] = float(match.group("n"))
                break
    return bound_values
