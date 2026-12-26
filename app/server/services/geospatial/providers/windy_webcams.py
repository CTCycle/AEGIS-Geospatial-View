from __future__ import annotations

from server.common.typing import is_json_array, is_json_object, json_object

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

from server.services.geospatial.cache import GeospatialCache
from server.services.geospatial.normalizers import (
    NormalizationError,
    normalize_camera_feature,
)
from server.services.geospatial.providers.base import (
    GeospatialProvider,
    ProviderAuthError,
    ProviderMalformedPayloadError,
    ProviderRequest,
    ProviderResponse,
)
from server.services.geospatial.providers.http import (
    JsonFetcher,
    call_json_fetcher,
    fetch_json_url,
)

WINDY_WEBCAMS_ENDPOINT = "https://api.windy.com/webcams/api/v3/webcams"
STALE_CAMERA_AFTER = timedelta(hours=24)
# How long an earlier answer may stand in for a failed request.
STALE_ANSWER_SECONDS = 3600


###############################################################################
class WindyWebcamsProvider(GeospatialProvider):
    provider_id = "windy_webcams"

    # -------------------------------------------------------------------------
    def __init__(
        self, *, api_key: str | None = None, fetcher: JsonFetcher | None = None
    ) -> None:
        self.api_key = (api_key or "").strip()
        self.fetcher = fetcher or fetch_json_url
        self._answers = GeospatialCache(max_entries=32)

    # -------------------------------------------------------------------------
    async def fetch(self, request: ProviderRequest) -> ProviderResponse:
        if not self.api_key:
            raise ProviderAuthError("Windy Webcams API key is required.")
        raw_cameras = request.params.get("mock_cameras")
        if is_json_array(raw_cameras):
            return self._response_from_cameras(request, raw_cameras)
        if not request.params.get("live"):
            # A descriptor is not camera metadata; caching it would let a
            # later live failure pose as a stale, empty camera result.
            return replace(
                self._response_from_cameras(request, []),
                result_status="ok",
                result_type="metadata",
            )
        # The URL carries the area and category, so an outage can only be
        # covered by an earlier answer to the same question.
        url = _build_windy_webcams_url(request)
        try:
            payload = await call_json_fetcher(
                self.fetcher, url, {"x-windy-api-key": self.api_key}
            )
            cameras = _extract_windy_cameras(payload)
        except Exception:
            earlier = self._answers.get(url).value
            if isinstance(earlier, ProviderResponse):
                return replace(
                    earlier,
                    stale=True,
                    warnings=[
                        *earlier.warnings,
                        "Windy Webcams request failed; returning stale cached camera metadata.",
                    ],
                )
            raise
        response = self._response_from_cameras(request, cameras)
        total = json_object(payload).get("total")
        if isinstance(total, int) and total > len(cameras):
            response = replace(
                response,
                partial=True,
                result_status="partial",
                warnings=[
                    f"Windy lists {total} webcams here; the first {len(cameras)} are "
                    "returned."
                ],
            )
        self._answers.set(url, response, ttl_seconds=STALE_ANSWER_SECONDS)
        return response

    # -------------------------------------------------------------------------
    def _response_from_cameras(
        self, request: ProviderRequest, cameras: list[Any]
    ) -> ProviderResponse:
        features: list[dict[str, Any]] = []
        for item in cameras:
            if not is_json_object(item):
                continue
            try:
                features.append(
                    normalize_camera_feature(
                        item,
                        provider=self.provider_id,
                        camera_type=str(item.get("camera_type") or "webcam"),
                    ).model_dump(mode="json")
                )
            except NormalizationError:
                continue
        return ProviderResponse(
            capability_id=request.capability_id,
            provider_id=self.provider_id,
            payload={
                "renderingMode": "camera-points",
                "features": features,
                "totalResults": len(features),
                "previewRefreshRequired": True,
                "embeddingPolicy": "official-link-only-unless-explicitly-allowed",
            },
            attribution=["Windy Webcams"],
            result_status="ok" if features else "valid_empty",
            result_type="features",
        )


###############################################################################
def _build_windy_webcams_url(request: ProviderRequest) -> str:
    params = ["include=images,location,urls,player", "limit=50"]
    if request.bbox is not None:
        west, south, east, north = request.bbox
        # Webcams API v3 orders the box north, east, south, west.
        params.append(f"bbox={north},{east},{south},{west}")
    camera_type = request.params.get("camera_type")
    if camera_type:
        params.append(f"categories={camera_type}")
    return f"{WINDY_WEBCAMS_ENDPOINT}?{'&'.join(params)}"


###############################################################################
def _extract_windy_cameras(payload: object) -> list[dict[str, object]]:
    raw_items = json_object(payload).get("webcams")
    if not is_json_array(raw_items):
        raise ProviderMalformedPayloadError(
            "Windy Webcams did not return a list of webcams."
        )
    return [_normalize_windy_camera(item) for item in raw_items if is_json_object(item)]


###############################################################################
def _normalize_windy_camera(item: dict[str, object]) -> dict[str, object]:
    location = json_object(item.get("location"))
    images = json_object(item.get("images"))
    urls = json_object(item.get("urls"))
    player = json_object(item.get("player"))
    official_url = _first_nested_url(urls, ("detail", "web", "provider")) or str(
        item.get("url") or ""
    )
    last_update_time = item.get("lastUpdatedOn") or item.get("last_update_time")
    preview_image_url = _preview_image_url(images)
    embedding_allowed = _embedding_allowed(item, player)
    return {
        "id": item.get("webcamId") or item.get("id"),
        "name": item.get("title") or item.get("name"),
        "latitude": location.get("latitude") or item.get("latitude"),
        "longitude": location.get("longitude") or item.get("longitude"),
        "official_url": official_url,
        "preview_image_url": preview_image_url,
        "embed_url": (
            _first_nested_url(player, ("day", "month", "lifetime"))
            if embedding_allowed
            else None
        ),
        "embedding_allowed": embedding_allowed,
        "last_update_time": last_update_time,
        "stale": bool(item.get("status") == "inactive")
        or _is_stale_timestamp(last_update_time),
        "preview_expired": preview_image_url is None
        and _first_nested_url(images, ("current", "preview", "thumbnail", "daylight"))
        is not None,
        "source_payload": item,
    }


###############################################################################
def _first_nested_url(payload: object, keys: tuple[str, ...]) -> str | None:
    if not is_json_object(payload):
        return None
    for key in keys:
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value
        if is_json_object(value):
            nested = value.get("url")
            if isinstance(nested, str) and nested:
                return nested
    return None


###############################################################################
def _preview_image_url(images: object) -> str | None:
    if not is_json_object(images):
        return None
    for key in ("current", "preview", "thumbnail", "daylight"):
        value = images.get(key)
        if isinstance(value, str) and value:
            return value
        if is_json_object(value):
            if _is_expired_timestamp(value.get("expiresAt") or value.get("expires_at")):
                continue
            nested = value.get("url")
            if isinstance(nested, str) and nested:
                return nested
    return None


###############################################################################
def _embedding_allowed(item: dict[str, object], player: object) -> bool:
    if item.get("embedding_allowed") is True or item.get("embeddingAllowed") is True:
        return True
    if is_json_object(player):
        return (
            player.get("embedding_allowed") is True
            or player.get("embeddingAllowed") is True
        )
    return False


###############################################################################
def _is_stale_timestamp(value: object) -> bool:
    timestamp = _parse_timestamp(value)
    if timestamp is None:
        return False
    return datetime.now(UTC) - timestamp > STALE_CAMERA_AFTER


###############################################################################
def _is_expired_timestamp(value: object) -> bool:
    timestamp = _parse_timestamp(value)
    if timestamp is None:
        return False
    return timestamp <= datetime.now(UTC)


###############################################################################
def _parse_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)
