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
    """Exception for PVGIS API failures."""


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
        self, latitude: float, longitude: float
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            self._fetch_point_estimate,
            latitude,
            longitude,
        )

    # -------------------------------------------------------------------------
    def _fetch_point_estimate(
        self, latitude: float, longitude: float
    ) -> dict[str, Any]:
        params = {
            "lat": f"{latitude:.6f}",
            "lon": f"{longitude:.6f}",
            "outputformat": "json",
            "loss": "14",
            "peakpower": "1",
        }
        url = f"{PVGIS_BASE_URL}/PVcalc?{urlencode(params)}"
        request = Request(url, headers={"User-Agent": self.user_agent})
        try:
            with urlopen(request, timeout=self.timeout_s) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except (HTTPError, URLError, TimeoutError, json.JSONDecodeError) as exc:
            raise PVGISError("PVGIS data unavailable") from exc

        inputs = json_object(json_object(payload).get("inputs"))
        mounting = json_object(inputs.get("mounting_system"))
        slope = json_object(json_object(mounting.get("fixed")).get("slope"))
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
