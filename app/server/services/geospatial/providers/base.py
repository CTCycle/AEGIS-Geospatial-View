from __future__ import annotations

from server.common.typing import is_json_array, is_json_object

from dataclasses import replace
from typing import Any, Literal, Protocol
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from server.domain.geospatial.providers import (
    ProviderRequest,
    ProviderResponse,
)

ProviderFailureClass = Literal[
    "transient", "capacity", "unsupported", "credential_missing", "malformed"
]


###############################################################################
class ProviderError(Exception):
    """Base error for geospatial provider execution failures.

    ``failure_class`` is the honest, provider-neutral reason a caller can act
    on; ``attempts`` counts transport attempts made before the error surfaced.
    """

    failure_class: ProviderFailureClass = "transient"
    attempts: int = 1


###############################################################################
class ProviderAuthError(ProviderError):
    """Raised when a provider needs credentials that are unavailable or invalid."""

    failure_class: ProviderFailureClass = "credential_missing"


###############################################################################
class ProviderCircuitOpenError(ProviderError):
    """Raised when a provider circuit is open after repeated failures."""


###############################################################################
class ProviderRateLimitError(ProviderError):
    """Raised when a provider rejects or cannot satisfy rate limits."""

    failure_class: ProviderFailureClass = "capacity"

    # -------------------------------------------------------------------------
    def __init__(
        self, message: str, *, retry_after_seconds: float | None = None
    ) -> None:
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


###############################################################################
class ProviderTimeoutError(ProviderError):
    """Raised when a provider request exceeds its timeout."""


###############################################################################
class ProviderUnavailableError(ProviderError):
    """Raised when a provider cannot be reached or is temporarily unhealthy."""


###############################################################################
class ProviderMalformedPayloadError(ProviderError):
    """Raised when a provider returns a payload that cannot be normalized."""

    failure_class: ProviderFailureClass = "malformed"


###############################################################################
class ProviderInvalidQueryError(ProviderError):
    """Raised when a provider rejects a deterministic or invalid query."""

    failure_class: ProviderFailureClass = "unsupported"


###############################################################################
class ProviderLocationRequiredError(ProviderInvalidQueryError):
    """Raised when a query needs a place and the request carries none."""


###############################################################################
class ProviderUnsupportedError(ProviderError):
    """Raised when a provider cannot serve the capability at query time at all."""

    failure_class: ProviderFailureClass = "unsupported"


###############################################################################
def provider_error_for_http_status(
    status_code: int, message: str, *, retry_after_seconds: float | None = None
) -> ProviderError:
    """Map an upstream HTTP failure status to its classified provider error.

    429 is provider capacity, 401/403 a missing or rejected credential, other
    4xx a semantic rejection, and 5xx (or anything else) a transient outage.
    """

    if status_code == 429:
        return ProviderRateLimitError(message, retry_after_seconds=retry_after_seconds)
    if status_code in {401, 403}:
        return ProviderAuthError(message)
    if 400 <= status_code < 500 and status_code != 408:
        return ProviderInvalidQueryError(message)
    return ProviderUnavailableError(message)


###############################################################################
def classify_provider_error(error: BaseException) -> ProviderFailureClass | None:
    """Return the failure class of a provider error, or None for foreign errors."""

    return error.failure_class if isinstance(error, ProviderError) else None


SENSITIVE_PARAM_MARKERS = (
    "apikey",
    "accesskey",
    "authkey",
    "consumerkey",
    "mapkey",
    "privatekey",
    "subscriptionkey",
    "secret",
    "token",
    "password",
    "authorization",
)


###############################################################################
def _is_sensitive_name(name: str) -> bool:
    """Whether a field carries a credential.

    A bare "key" or an API/access key does; an identifier that merely ends in
    "key" (``taxonKey``, ``datasetKey``, ``joinKey``) is provenance to keep.
    """

    compact = "".join(char for char in name.casefold() if char.isalnum())
    return compact == "key" or any(
        marker in compact for marker in SENSITIVE_PARAM_MARKERS
    )


###############################################################################
def safe_request_params(params: dict[str, Any]) -> dict[str, Any]:
    safe: dict[str, Any] = {}
    for key, value in sorted(params.items()):
        key_text = str(key)
        if _is_sensitive_name(key_text):
            safe[key_text] = "<redacted>"
        else:
            safe[key_text] = value
    return safe


###############################################################################
def response_without_credentials(response: ProviderResponse) -> ProviderResponse:
    # replace() keeps every other field, so a new one cannot be dropped here.
    return replace(
        response,
        payload=_redact_secrets(response.payload),
        attribution=list(response.attribution),
        warnings=list(response.warnings),
        result_status="stale" if response.stale else response.result_status,
        coverage=dict(response.coverage) if response.coverage is not None else None,
        units=dict(response.units),
        source_url=_redact_url_query(response.source_url)
        if response.source_url
        else None,
        applied_filters=list(response.applied_filters),
    )


###############################################################################
def _redact_secrets(value: Any) -> Any:
    if is_json_object(value):
        redacted: dict[str, Any] = {}
        for key, nested in value.items():
            key_text = str(key)
            if _is_sensitive_name(key_text):
                redacted[key_text] = "<redacted>"
            else:
                redacted[key_text] = _redact_secrets(nested)
        return redacted
    if is_json_array(value):
        return [_redact_secrets(item) for item in value]
    if isinstance(value, str) and "://" in value:
        return _redact_url_query(value)
    return value


###############################################################################
def _redact_url_query(value: str) -> str:
    try:
        parsed = urlsplit(value)
    except ValueError:
        return value
    if not parsed.query:
        return value
    query: list[tuple[str, str]] = []
    for key, nested in parse_qsl(parsed.query, keep_blank_values=True):
        if _is_sensitive_name(key):
            query.append((key, "<redacted>"))
        else:
            query.append((key, nested))
    return urlunsplit(
        (
            parsed.scheme,
            parsed.netloc,
            parsed.path,
            urlencode(query, safe="{}"),
            parsed.fragment,
        )
    )


###############################################################################
class GeospatialProvider(Protocol):
    provider_id: str

    # -------------------------------------------------------------------------
    async def fetch(self, request: ProviderRequest) -> ProviderResponse:
        """Fetch and normalize a provider payload for a geospatial capability."""
        raise NotImplementedError
