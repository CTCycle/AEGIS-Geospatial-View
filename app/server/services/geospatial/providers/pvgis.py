from __future__ import annotations

from typing import Any

from server.services.geospatial.providers._request import request_center
from server.services.geospatial.providers.base import (
    GeospatialProvider,
    ProviderInvalidQueryError,
    ProviderRequest,
    ProviderResponse,
    ProviderUnavailableError,
    provider_error_for_http_status,
)
from server.services.geospatial.pvgis import PVGISError, PVGISService


###############################################################################
class PVGISProvider(GeospatialProvider):
    provider_id = "pvgis"

    # -------------------------------------------------------------------------
    def __init__(self, *, service: PVGISService | None = None) -> None:
        self.service = service or PVGISService()

    # -------------------------------------------------------------------------
    async def fetch(self, request: ProviderRequest) -> ProviderResponse:
        latitude, longitude = request_center(request)
        tilt = _angle(request.params, "tilt_degrees", maximum=90)
        azimuth = _angle(request.params, "azimuth_degrees", maximum=360)
        try:
            payload = await self.service.get_point_estimate(
                latitude, longitude, tilt, azimuth
            )
        except PVGISError as exc:
            if exc.status_code is not None:
                raise provider_error_for_http_status(exc.status_code, str(exc)) from exc
            raise ProviderUnavailableError(str(exc)) from exc
        except ValueError as exc:
            raise ProviderInvalidQueryError(str(exc)) from exc
        return ProviderResponse(
            capability_id=request.capability_id,
            provider_id=self.provider_id,
            payload={
                "renderingMode": "metadata-only",
                "provider": self.provider_id,
                "latitude": payload.get("latitude", latitude),
                "longitude": payload.get("longitude", longitude),
                "yearlyKwhPerKwpEstimate": payload.get("yearly_kwh_per_kwp_estimate"),
                "assumptions": payload.get("assumptions"),
                "raw": payload.get("raw") or {},
            },
            attribution=[
                str(payload.get("attribution") or "PVGIS (European Commission JRC)")
            ],
            result_type="metadata",
        )


###############################################################################
def _angle(params: dict[str, Any], name: str, *, maximum: float) -> float | None:
    value = params.get(name)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ProviderInvalidQueryError(f"{name} must be a number of degrees.")
    try:
        angle = float(value)
    except ValueError as exc:
        raise ProviderInvalidQueryError(f"{name} must be a number of degrees.") from exc
    if not 0 <= angle <= maximum:
        raise ProviderInvalidQueryError(f"{name} must be between 0 and {maximum:g}.")
    return angle
