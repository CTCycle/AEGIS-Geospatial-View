from __future__ import annotations

from server.common.typing import json_object

import asyncio
import json
import math
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from server.services.geospatial.providers.base import ProviderMalformedPayloadError

PVGIS_BASE_URL = "https://re.jrc.ec.europa.eu/api/v5_3"


###############################################################################
class PVGISError(Exception):
    """Exception for PVGIS API failures; ``status_code`` is set for HTTP ones."""

    # -------------------------------------------------------------------------
    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


###############################################################################
class PVGISService:
    # -------------------------------------------------------------------------
    def __init__(
        self,
        *,
        user_agent: str | None = None,
        timeout_s: float = 20.0,
    ) -> None:
        self.user_agent = user_agent or "AEGIS-PVGIS/1.0"
        self.timeout_s = timeout_s

    # -------------------------------------------------------------------------
    async def get_point_estimate(
        self,
        latitude: float,
        longitude: float,
        tilt_degrees: float | None = None,
        azimuth_degrees: float | None = None,
    ) -> dict[str, Any]:
        """Annual yield of a fixed 1 kWp system.

        ``azimuth_degrees`` is a compass bearing (180 faces south). Whatever is
        not given is optimised by PVGIS and reported back in the assumptions.
        """

        return await asyncio.to_thread(
            self._fetch_point_estimate,
            latitude,
            longitude,
            tilt_degrees,
            azimuth_degrees,
        )

    # -------------------------------------------------------------------------
    def _fetch_point_estimate(
        self,
        latitude: float,
        longitude: float,
        tilt_degrees: float | None,
        azimuth_degrees: float | None,
    ) -> dict[str, Any]:
        params = {
            "lat": f"{latitude:.6f}",
            "lon": f"{longitude:.6f}",
            "outputformat": "json",
            "loss": "14",
            "peakpower": "1",
        }
        if azimuth_degrees is not None:
            # PVGIS measures the aspect from south (east is -90, west is 90).
            params["aspect"] = f"{azimuth_degrees % 360 - 180:g}"
        if tilt_degrees is not None:
            params["angle"] = f"{tilt_degrees:g}"
            if azimuth_degrees is None:
                params["optimalinclination"] = "0"
                params["aspect"] = "0" if latitude >= 0 else "180"
        elif azimuth_degrees is not None:
            params["optimalinclination"] = "1"
        else:
            params["optimalangles"] = "1"
        url = f"{PVGIS_BASE_URL}/PVcalc?{urlencode(params)}"
        request = Request(url, headers={"User-Agent": self.user_agent})
        try:
            with urlopen(request, timeout=self.timeout_s) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            raise PVGISError(_http_error_message(exc), exc.code) from exc
        except (URLError, TimeoutError, json.JSONDecodeError) as exc:
            raise PVGISError("PVGIS data unavailable") from exc

        inputs = json_object(json_object(payload).get("inputs"))
        mounting = json_object(inputs.get("mounting_system"))
        fixed = json_object(mounting.get("fixed"))
        slope = json_object(fixed.get("slope"))
        azimuth = json_object(fixed.get("azimuth"))
        assumptions: dict[str, Any] = {"system_loss_percent": int(params["loss"])}
        tilt = slope.get("value")
        if (
            isinstance(tilt, (int, float))
            and not isinstance(tilt, bool)
            and 0 <= tilt <= 90
        ):
            assumptions["fixed_tilt_degrees"] = tilt
            if isinstance(slope.get("optimal"), bool):
                assumptions["tilt_optimized"] = slope["optimal"]
        aspect = azimuth.get("value")
        if isinstance(aspect, (int, float)) and not isinstance(aspect, bool):
            assumptions["azimuth_degrees"] = (aspect + 180) % 360
            assumptions["azimuth_convention"] = "compass bearing, 180 faces south"
            if isinstance(azimuth.get("optimal"), bool):
                assumptions["azimuth_optimized"] = azimuth["optimal"]

        outputs = json_object(json_object(payload).get("outputs"))
        totals = json_object(outputs.get("totals"))
        # PVcalc reports annual production directly for the requested 1 kWp.
        yearly_kwh = json_object(totals.get("fixed")).get("E_y")
        if (
            isinstance(yearly_kwh, bool)
            or not isinstance(yearly_kwh, (int, float))
            or not math.isfinite(yearly_kwh)
            or yearly_kwh < 0
        ):
            raise ProviderMalformedPayloadError(
                "PVGIS annual production is missing or invalid."
            )
        return {
            "provider": "pvgis",
            "latitude": latitude,
            "longitude": longitude,
            "yearly_kwh_per_kwp_estimate": yearly_kwh,
            "assumptions": assumptions,
            "raw": outputs,
            "attribution": "PVGIS (European Commission JRC)",
        }


###############################################################################
def _http_error_message(error: HTTPError) -> str:
    """PVGIS explains a rejected query in a JSON ``message`` body."""

    try:
        message = json_object(json.loads(error.read().decode("utf-8"))).get("message")
    except OSError, UnicodeDecodeError, json.JSONDecodeError:
        message = None
    return f"PVGIS rejected the query: {message or error.reason}"
