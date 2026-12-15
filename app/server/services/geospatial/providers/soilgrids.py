from __future__ import annotations

import math
from urllib.parse import urlencode

from server.common.typing import json_array, json_object
from server.services.geospatial.providers._request import request_center
from server.services.geospatial.providers.base import (
    GeospatialProvider,
    ProviderInvalidQueryError,
    ProviderMalformedPayloadError,
    ProviderRequest,
    ProviderResponse,
)
from server.services.geospatial.providers.http import (
    JsonFetcher,
    call_json_fetcher,
    fetch_json_url,
)

SOILGRIDS_QUERY_URL = "https://rest.isric.org/soilgrids/v2.0/properties/query"
SOILGRIDS_PROPERTIES: dict[str, dict[str, object]] = {
    "bdod": {"label": "Bulk density", "unit": "cg/cm3", "conversion_factor": 100},
    "cec": {
        "label": "Cation exchange capacity at pH 7",
        "unit": "mmol(c)/kg",
        "conversion_factor": 10,
    },
    "cfvo": {"label": "Coarse fragments", "unit": "cm3/dm3", "conversion_factor": 10},
    "clay": {"label": "Clay", "unit": "g/kg", "conversion_factor": 10},
    "nitrogen": {"label": "Total nitrogen", "unit": "cg/kg", "conversion_factor": 100},
    "ocd": {
        "label": "Organic carbon density",
        "unit": "hg/m3",
        "conversion_factor": 10,
    },
    "ocs": {"label": "Organic carbon stock", "unit": "t/ha", "conversion_factor": 10},
    "soc": {"label": "Soil organic carbon", "unit": "dg/kg", "conversion_factor": 10},
    "phh2o": {"label": "Soil pH in water", "unit": "pH x 10", "conversion_factor": 10},
    "sand": {"label": "Sand", "unit": "g/kg", "conversion_factor": 10},
    "silt": {"label": "Silt", "unit": "g/kg", "conversion_factor": 10},
    "wv0010": {
        "label": "Volumetric water content at 10 kPa",
        "unit": "1e-3 cm3/cm3",
        "conversion_factor": 10,
    },
    "wv1500": {
        "label": "Volumetric water content at 1500 kPa",
        "unit": "1e-3 cm3/cm3",
        "conversion_factor": 10,
    },
    "wv0033": {
        "label": "Volumetric water content at 33 kPa",
        "unit": "1e-3 cm3/cm3",
        "conversion_factor": 10,
    },
}
SOILGRIDS_STANDARD_DEPTHS = {
    "0-5cm",
    "5-15cm",
    "15-30cm",
    "30-60cm",
    "60-100cm",
    "100-200cm",
}
SOILGRIDS_QUANTILES = {"mean", "Q0.05", "Q0.5", "Q0.95"}


###############################################################################
class SoilGridsProvider(GeospatialProvider):
    provider_id = "soilgrids"

    # -------------------------------------------------------------------------
    def __init__(self, *, fetcher: JsonFetcher | None = None) -> None:
        self.fetcher = fetcher or fetch_json_url

    # -------------------------------------------------------------------------
    async def fetch(self, request: ProviderRequest) -> ProviderResponse:
        property_id = str(request.params.get("property") or "phh2o").strip().lower()
        depth = str(request.params.get("depth") or "").strip()
        quantile = str(request.params.get("quantile") or "mean").strip()
        if quantile == "Q0.50":
            quantile = "Q0.5"

        if property_id not in SOILGRIDS_PROPERTIES:
            raise ProviderInvalidQueryError(
                f"Unsupported SoilGrids property '{property_id}'; choose one of "
                f"{', '.join(sorted(SOILGRIDS_PROPERTIES))}."
            )
        allowed_depths = (
            {"0-30cm"} if property_id == "ocs" else SOILGRIDS_STANDARD_DEPTHS
        )
        allowed_quantiles = {"mean"} if property_id == "ocs" else SOILGRIDS_QUANTILES
        depth = depth or ("0-30cm" if property_id == "ocs" else "0-5cm")
        if depth not in allowed_depths:
            raise ProviderInvalidQueryError(
                f"Unsupported SoilGrids depth '{depth}' for property "
                f"'{property_id}'; choose one of {', '.join(sorted(allowed_depths))}."
            )
        if quantile not in allowed_quantiles:
            raise ProviderInvalidQueryError(
                f"Unsupported SoilGrids quantile '{quantile}' for property "
                f"'{property_id}'; choose one of {', '.join(sorted(allowed_quantiles))}."
            )

        try:
            latitude, longitude = request_center(request)
        except ValueError as exc:
            raise ProviderInvalidQueryError(str(exc)) from exc
        source_url = f"{SOILGRIDS_QUERY_URL}?" + urlencode(
            {
                "lon": f"{longitude:.6f}",
                "lat": f"{latitude:.6f}",
                "property": property_id,
                "depth": depth,
                "value": quantile,
            }
        )
        payload = await call_json_fetcher(self.fetcher, source_url)
        raw_value, d_factor, target_unit = _extract_value(
            payload, property_id, depth, quantile
        )
        property_metadata = SOILGRIDS_PROPERTIES[property_id]
        value = raw_value / d_factor if raw_value is not None else None
        unit = "pH" if property_id == "phh2o" else target_unit
        warnings = [
            "SoilGrids values are model predictions at 250 m resolution and "
            "should not be treated as parcel-scale soil measurements."
        ]
        if value is None:
            warnings.append(
                "SoilGrids has no value at this point (water, ice or masked land)."
            )

        return ProviderResponse(
            capability_id=request.capability_id,
            provider_id=self.provider_id,
            payload={
                "renderingMode": "metadata-only",
                "latitude": latitude,
                "longitude": longitude,
                "property": property_id,
                "propertyLabel": property_metadata["label"],
                "depth": depth,
                "quantile": quantile,
                "value": value,
                "unit": unit,
                "rawValue": raw_value,
                "mappedUnit": property_metadata["unit"],
                "conversionFactor": d_factor,
                "availableProperties": sorted(SOILGRIDS_PROPERTIES),
                "availableDepths": sorted(allowed_depths),
                "availableQuantiles": sorted(allowed_quantiles),
                "freshnessLabel": "ISRIC SoilGrids rolling global release",
                "spatialResolution": "250 m",
                "sourceUrl": source_url,
            },
            attribution=["ISRIC - World Soil Information, SoilGrids"],
            warnings=warnings,
            result_status="ok" if value is not None else "valid_empty",
            result_type="metadata",
            source_url=source_url,
            spatial_resolution="250 m",
            units={property_id: unit} if unit else {},
        )


###############################################################################
def _extract_value(
    payload: object, property_id: str, depth: str, quantile: str
) -> tuple[float | None, float, str]:
    """The raw quantile value, its ``d_factor`` divisor and converted unit."""

    properties = json_object(json_object(payload).get("properties"))
    for raw_layer in json_array(properties.get("layers")):
        layer = json_object(raw_layer)
        if layer.get("name") != property_id:
            continue
        measure = json_object(layer.get("unit_measure"))
        d_factor = measure.get("d_factor")
        if (
            isinstance(d_factor, bool)
            or not isinstance(d_factor, (int, float))
            or d_factor <= 0
        ):
            break
        for raw_depth in json_array(layer.get("depths")):
            entry = json_object(raw_depth)
            if entry.get("label") != depth:
                continue
            raw = json_object(entry.get("values")).get(quantile)
            if raw is not None and (
                isinstance(raw, bool)
                or not isinstance(raw, (int, float))
                or not math.isfinite(raw)
            ):
                break
            return (
                float(raw) if raw is not None else None,
                float(d_factor),
                str(measure.get("target_units") or ""),
            )
    raise ProviderMalformedPayloadError(
        "SoilGrids response does not contain the requested property and depth."
    )
