from __future__ import annotations

from server.services.geospatial.providers.base import (
    GeospatialProvider,
    ProviderInvalidQueryError,
    ProviderRequest,
    ProviderResponse,
)

FEMA_NFHL_EXPORT_URL = (
    "https://hazards.fema.gov/arcgis/rest/services/public/NFHL/MapServer/export?"
    "bbox={bbox-epsg-3857}&bboxSR=3857&imageSR=3857&size=256,256&format=png32"
    "&transparent=true&layers=show:28&f=image"
)
# NFHL coverage (west, south, east, north): the states with Alaska, Hawaii, Puerto
# Rico and the Virgin Islands, Guam and the Marianas, and American Samoa.
NFHL_COVERAGE_BBOXES = (
    (-180.0, 17.0, -64.0, 72.0),
    (144.0, 13.0, 146.5, 21.0),
    (-171.0, -15.0, -168.0, -14.0),
    (172.0, 51.0, 180.0, 53.0),
)


###############################################################################
class FEMAProvider(GeospatialProvider):
    provider_id = "fema"

    # -------------------------------------------------------------------------
    async def fetch(self, request: ProviderRequest) -> ProviderResponse:
        if request.bbox is not None:
            west, south, east, north = request.bbox
            if not any(
                west <= box[2]
                and east >= box[0]
                and south <= box[3]
                and north >= box[1]
                for box in NFHL_COVERAGE_BBOXES
            ):
                raise ProviderInvalidQueryError(
                    "FEMA flood zones cover the United States and its territories "
                    "only; the requested area is outside that coverage."
                )
        return ProviderResponse(
            capability_id=request.capability_id,
            provider_id=self.provider_id,
            payload={
                "renderingMode": "raster-tile",
                "tileUrl": FEMA_NFHL_EXPORT_URL,
                "layer": "28",
                "layerName": "NFHL Flood Hazard Zones",
                "legend": {"type": "flood-zone", "label": "NFHL flood hazard zone"},
                "freshnessLabel": "FEMA NFHL public map service",
            },
            result_type="raster",
            attribution=["Federal Emergency Management Agency"],
        )
