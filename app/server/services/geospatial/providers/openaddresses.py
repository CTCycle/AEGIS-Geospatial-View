from __future__ import annotations

from server.services.geospatial.providers.base import (
    GeospatialProvider,
    ProviderRequest,
    ProviderResponse,
    ProviderUnsupportedError,
)


###############################################################################
class OpenAddressesProvider(GeospatialProvider):
    provider_id = "openaddresses"

    # -------------------------------------------------------------------------
    async def fetch(self, request: ProviderRequest) -> ProviderResponse:
        # The source is a bulk download and no ingested index is wired in; a
        # descriptor is not evidence, so say so instead of returning one.
        raise ProviderUnsupportedError(
            "OpenAddresses provides no live address records; the source is only "
            "a bulk download (https://batch.openaddresses.io/data)."
        )
