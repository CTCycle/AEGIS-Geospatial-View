from __future__ import annotations

from server.common.typing import is_json_array, is_json_object, json_array, json_object

from collections import OrderedDict
from collections.abc import Iterator
import asyncio
import logging
from time import monotonic
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

from server.contracts.geospatial import (
    GeospatialProviderLayersResponse,
)
from server.domain.geospatial.registry import GeospatialManifestSnapshot
from server.services.geospatial.catalog import GeospatialCatalogService
from server.services.geospatial.credential_resolver import (
    GeospatialCredentialResolutionError,
    GeospatialCredentialResolver,
)
from server.services.geospatial.manifest_loader import GeospatialManifestLoader
from server.services.geospatial.provider_registry import (
    ProviderNotRegisteredError,
    ProviderRegistryError,
    ProviderRegistry,
)
from server.services.geospatial.providers.base import (
    ProviderAuthError,
    ProviderCircuitOpenError,
    ProviderError,
    ProviderTimeoutError,
    ProviderUnavailableError,
)
from server.services.geospatial.providers.http import (
    RasterHttpError,
    fetch_raster_image_url,
    raster_diagnostic_scope,
)
from server.services.geospatial.rainviewer import (
    RainViewerRequestError,
    RainViewerService,
)
from server.services.geospatial.providers.tomtom import build_tomtom_tile_url
from server.services.geospatial.raster_sampling import (
    DEFAULT_TILE_SIZE,
    RasterSamplingError,
    compile_legend,
    lonlat_to_tile_pixel,
    sample_tile,
)
from server.services.geospatial.raster_tiles import (
    MAX_TILE_ZOOM,
    RasterTileTemplateError,
    build_backend_raster_proxy_template,
    build_wms_get_map_url,
    build_wmts_get_tile_url,
    materialize_tile_template,
    validate_tile_coordinates,
)
from server.services.geospatial.runtime_registry import RuntimeRegistry

LOGGER = logging.getLogger(__name__)

_SENSITIVE_TILE_QUERY_MARKERS = (
    "api_key",
    "apikey",
    "authorization",
    "credential",
    "password",
    "secret",
    "token",
)

_FEMA_RELAY_HOST = "hazards-fema.maps.arcgis.com"
_FEMA_RELAY_PATH = "/sharing/proxy"
# Tile fetches get a bounded retry on transient failures only. The official
# FEMA relay intermittently answers 5xx/timeouts for valid tiles, so it gets more.
_RELAY_MAX_ATTEMPTS = 4
_TILE_MAX_ATTEMPTS = 2
_TILE_RETRY_BACKOFF_SECONDS = 0.5
# Sampled tiles kept in process so hover and point queries on one map area
# do not refetch the same tile. Bounded by count and age (latest-time layers).
# NASA layers the catalog replaced when their satellites stopped. NASA still
# serves the archives, and maps saved in conversations still point at them.
_RETIRED_GIBS_LAYERS = frozenset(
    {
        "MODIS_Terra_Aerosol",
        "MODIS_Terra_Land_Surface_Temp_Day",
        "MODIS_Terra_Land_Surface_Temp_Night",
        "MODIS_Terra_NDVI_8Day",
        "VIIRS_SNPP_CorrectedReflectance_TrueColor",
        "VIIRS_SNPP_DayNightBand_ENCC",
    }
)
_SAMPLE_TILE_CACHE_SIZE = 128
_SAMPLE_TILE_CACHE_TTL_SECONDS = 300.0
_TILE_TRANSIENT_CATEGORIES = frozenset(
    {
        "upstream_http_5xx",
        "connect_timeout",
        "read_timeout",
        "timeout",
        "remote_protocol_failure",
    }
)


###############################################################################
class GeospatialApiServiceError(Exception):
    """Base exception for geospatial API service failures."""


###############################################################################
class GeospatialCapabilityNotFoundError(GeospatialApiServiceError):
    """Raised when a requested manifest capability does not exist."""


###############################################################################
class GeospatialInvalidRequestError(GeospatialApiServiceError):
    """Raised when query parameters cannot be parsed safely."""


###############################################################################
class GeospatialTileCredentialError(GeospatialApiServiceError):
    """Raised when a tile provider credential is missing or rejected."""


###############################################################################
class GeospatialTileRequestError(GeospatialApiServiceError):
    """Raised when a tile provider request fails."""


###############################################################################
class GeospatialTileNoDataError(GeospatialApiServiceError):
    """Raised when the provider has no tile for the requested time or area."""


###############################################################################
class GeospatialUnsupportedTileError(GeospatialApiServiceError):
    """Raised when a tile kind is not supported."""


###############################################################################
class GeospatialSampleUnavailableError(GeospatialApiServiceError):
    """Raised when a raster capability has no legend to read values from."""


###############################################################################
class GeospatialApiService:
    # -------------------------------------------------------------------------
    def __init__(
        self,
        *,
        catalog_service: GeospatialCatalogService,
        catalog_snapshot: GeospatialManifestSnapshot | None = None,
        manifest_loader: GeospatialManifestLoader | None = None,
        runtime_registry: RuntimeRegistry,
        provider_registry: ProviderRegistry,
        credential_resolver: GeospatialCredentialResolver | None = None,
        rainviewer_service: RainViewerService | None = None,
    ) -> None:
        self.catalog_service = catalog_service
        loader = manifest_loader or GeospatialManifestLoader()
        self.catalog_snapshot = (
            catalog_snapshot
            or GeospatialManifestSnapshot.from_payload(loader.load_all())
        )
        self.runtime_registry = runtime_registry
        self.provider_registry = provider_registry
        self.credential_resolver = (
            credential_resolver or runtime_registry.credential_resolver
        )
        self.rainviewer_service = rainviewer_service or RainViewerService()
        self._sample_tiles: OrderedDict[
            tuple[str, int, int, int, str | None], tuple[float, bytes]
        ] = OrderedDict()

    # -------------------------------------------------------------------------
    def list_capabilities(self) -> dict[str, list[dict[str, Any]]]:
        return self.catalog_service.list_catalog()

    # -------------------------------------------------------------------------
    async def list_provider_layers(
        self,
        provider_id: str,
        *,
        query: str | None,
        limit: int,
        refresh: bool,
    ) -> GeospatialProviderLayersResponse:
        try:
            layers = await self.provider_registry.list_layers(
                provider_id,
                query=query,
                limit=limit,
                refresh=refresh,
            )
        except ProviderNotRegisteredError as exc:
            raise GeospatialCapabilityNotFoundError(str(exc)) from exc
        except (
            ProviderUnavailableError,
            ProviderTimeoutError,
            ProviderCircuitOpenError,
            ProviderError,
        ) as exc:
            raise GeospatialTileRequestError(str(exc)) from exc
        return GeospatialProviderLayersResponse(provider=provider_id, layers=layers)

    # -------------------------------------------------------------------------
    async def fetch_tomtom_tile(self, kind: str, z: int, x: int, y: int) -> bytes:
        if kind != "traffic-flow":
            raise GeospatialUnsupportedTileError("Unsupported TomTom tile type.")
        try:
            api_key = self.credential_resolver.resolve("tomtom", mark_used=True)
        except GeospatialCredentialResolutionError as exc:
            raise GeospatialTileCredentialError(
                "TomTom credentials are saved but cannot be used."
            ) from exc
        if not api_key:
            raise GeospatialTileCredentialError("TomTom API key is required.")
        url = build_tomtom_tile_url(z, x, y, api_key)
        try:
            return await self._fetch_binary_url(url)
        except ProviderAuthError as exc:
            raise GeospatialTileCredentialError(
                "TomTom rejected the configured API key."
            ) from exc
        except RasterHttpError as exc:
            if exc.diagnostic.category == "authentication_rejected":
                raise GeospatialTileCredentialError(
                    "TomTom rejected the configured API key."
                ) from exc
            raise GeospatialTileRequestError("TomTom tile request failed.") from exc
        except (ProviderTimeoutError, ProviderUnavailableError) as exc:
            raise GeospatialTileRequestError("TomTom tile request failed.") from exc

    # -------------------------------------------------------------------------
    def _tile_rejection(
        self, manifest: dict[str, Any], provider: str
    ) -> GeospatialTileCredentialError | GeospatialTileRequestError:
        name = self._humanize_provider(provider)
        if json_object(manifest.get("auth")).get("required"):
            return GeospatialTileCredentialError(
                f"{name} rejected the configured credentials."
            )
        # There is no credential to correct for a keyless source.
        return GeospatialTileRequestError(f"{name} refused the tile request.")

    # -------------------------------------------------------------------------
    async def fetch_capability_tile(
        self,
        capability_id: str,
        z: int,
        x: int,
        y: int,
        time: str | None = None,
    ) -> bytes:
        try:
            validate_tile_coordinates(z, x, y)
        except RasterTileTemplateError as exc:
            raise GeospatialInvalidRequestError(str(exc)) from exc

        manifest = self._tile_manifest_by_id(capability_id)
        metadata = json_object(manifest.get("metadata"))
        provider = str(manifest.get("provider") or "").strip().lower()
        requested_time = self._normalize_tile_time(time)
        try:
            upstream_url = await self._resolve_capability_tile_url(
                manifest=manifest,
                metadata=metadata,
                provider=provider,
                capability_id=capability_id,
                z=z,
                x=x,
                y=y,
                requested_time=requested_time,
            )
        except RasterTileTemplateError as exc:
            raise GeospatialUnsupportedTileError(
                f"Capability '{capability_id}' does not expose a complete tile request."
            ) from exc
        relay = self._relay_config(metadata)
        fetch_headers: dict[str, str] | None = None
        if relay is not None:
            upstream_url = f"{relay['base_url']}?{upstream_url}"
            fetch_headers = relay["required_headers"]
        LOGGER.debug(
            "geospatial_tile_proxy provider=%s capability=%s upstream=%s relay=%s",
            provider or "unknown",
            capability_id,
            self._sanitize_tile_url(upstream_url),
            "yes" if relay is not None else "no",
        )
        try:
            with raster_diagnostic_scope(
                provider_id=provider or "unknown",
                capability_id=capability_id,
            ):
                return await self._fetch_tile_with_retry(
                    upstream_url,
                    fetch_headers,
                    attempts=_RELAY_MAX_ATTEMPTS
                    if relay is not None
                    else _TILE_MAX_ATTEMPTS,
                )
        except ProviderAuthError as exc:
            raise self._tile_rejection(manifest, provider) from exc
        except RasterHttpError as exc:
            self._log_raster_failure(exc)
            if exc.diagnostic.category == "authentication_rejected":
                raise self._tile_rejection(manifest, provider) from exc
            if exc.diagnostic.status_code == 404:
                # The provider answered normally: nothing is published for this
                # time or place. That is not a provider fault.
                raise GeospatialTileNoDataError(
                    f"{self._humanize_provider(provider)} has no imagery for the "
                    "requested date or area (not yet published or no data)."
                ) from exc
            raise GeospatialTileRequestError(
                f"{self._humanize_provider(provider)} tile request failed."
            ) from exc
        except ProviderError as exc:
            raise GeospatialTileRequestError(
                f"{self._humanize_provider(provider)} tile request failed."
            ) from exc

    # -------------------------------------------------------------------------
    async def sample_capability(
        self,
        capability_id: str,
        lon: float,
        lat: float,
        z: int,
        time: str | None = None,
        *,
        legend: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Read the legend value of a proxied raster overlay at one coordinate.

        ``legend`` overrides the manifest legend when a descriptor carries one.
        """

        manifest = self._tile_manifest_by_id(capability_id)
        metadata = json_object(manifest.get("metadata"))
        provider = str(manifest.get("provider") or "").strip().lower()
        rendering_mode = str(
            manifest.get("renderingMode") or manifest.get("type") or ""
        )
        if (
            build_backend_raster_proxy_template(
                capability_id,
                provider=provider,
                render={"rendering_mode": rendering_mode},
            )
            is None
        ):
            raise GeospatialUnsupportedTileError(
                f"Capability '{capability_id}' is not served through the raster tile proxy."
            )
        raw_legend = legend if legend is not None else metadata.get("legend")
        compiled = compile_legend(raw_legend) if is_json_object(raw_legend) else None
        if compiled is None:
            raise GeospatialSampleUnavailableError(
                f"Capability '{capability_id}' has no legend that values can be read from."
            )
        zoom = max(0, min(int(z), self._sample_max_zoom(metadata)))
        tile_size = metadata.get("tile_size")
        try:
            pixel = lonlat_to_tile_pixel(
                lon,
                lat,
                zoom,
                tile_size=(
                    int(tile_size)
                    if isinstance(tile_size, int) and tile_size > 0
                    else DEFAULT_TILE_SIZE
                ),
            )
        except RasterSamplingError as exc:
            raise GeospatialInvalidRequestError(str(exc)) from exc
        requested_time = self._normalize_tile_time(time)
        png = await self._sample_tile_bytes(
            capability_id, pixel.z, pixel.x, pixel.y, requested_time
        )
        try:
            sample = sample_tile(png, pixel, compiled)
        except RasterSamplingError as exc:
            raise GeospatialTileRequestError(
                f"{self._humanize_provider(provider)} returned an unreadable tile."
            ) from exc
        return {
            "capability_id": capability_id,
            "lon": lon,
            "lat": lat,
            "z": zoom,
            "time": requested_time,
            "legend_title": compiled.title,
            "units": compiled.units,
            "kind": compiled.kind,
            "sample": sample,
        }

    # -------------------------------------------------------------------------
    async def _sample_tile_bytes(
        self, capability_id: str, z: int, x: int, y: int, time: str | None
    ) -> bytes:
        key = (capability_id, z, x, y, time)
        now = monotonic()
        cached = self._sample_tiles.get(key)
        if cached is not None and now - cached[0] < _SAMPLE_TILE_CACHE_TTL_SECONDS:
            self._sample_tiles.move_to_end(key)
            return cached[1]
        body = await self.fetch_capability_tile(capability_id, z, x, y, time=time)
        self._sample_tiles[key] = (now, body)
        self._sample_tiles.move_to_end(key)
        while len(self._sample_tiles) > _SAMPLE_TILE_CACHE_SIZE:
            self._sample_tiles.popitem(last=False)
        return body

    # -------------------------------------------------------------------------
    @staticmethod
    def _sample_max_zoom(metadata: dict[str, Any]) -> int:
        max_zoom = metadata.get("max_zoom")
        if isinstance(max_zoom, int | float) and not isinstance(max_zoom, bool):
            return max(0, min(int(max_zoom), MAX_TILE_ZOOM))
        return MAX_TILE_ZOOM

    # -------------------------------------------------------------------------
    def list_provider_account_setup(self) -> dict[str, list[dict[str, Any]]]:
        records = [
            record
            for payload in self._iter_manifest_payloads_for_account_setup()
            if (record := self._extract_account_setup_record(payload)) is not None
        ]
        providers = self._dedupe_account_setup_records(records)
        providers.sort(
            key=lambda item: str(item.get("name") or item.get("provider_id"))
        )
        return {"providers": providers}

    # -------------------------------------------------------------------------
    def _manifest_by_id(self, capability_id: str) -> dict[str, Any]:
        collection_names = (
            "basemaps",
            "overlays",
            "cameras",
            "transit",
            "tools",
            "providers",
        )
        for collection_name in collection_names:
            for item in getattr(self.catalog_snapshot, collection_name):
                if str(item.get("id") or "") == capability_id:
                    return dict(item)
        raise GeospatialCapabilityNotFoundError(
            f"Geospatial capability '{capability_id}' was not found."
        )

    # -------------------------------------------------------------------------
    def _tile_manifest_by_id(self, capability_id: str) -> dict[str, Any]:
        try:
            return self._manifest_by_id(capability_id)
        except GeospatialCapabilityNotFoundError:
            prefix = "gibs:"
            if capability_id in _RETIRED_GIBS_LAYERS:
                layer_id = capability_id
            else:
                layer_id = (
                    capability_id[len(prefix) :]
                    if capability_id.startswith(prefix)
                    else ""
                )
            if not layer_id or not all(
                character.isalnum() or character in "_-." for character in layer_id
            ):
                raise
            return {
                "id": capability_id,
                "provider": "gibs",
                "type": "provider-layer",
                "renderingMode": "provider",
                "metadata": {"layer_id": layer_id},
            }

    # -------------------------------------------------------------------------
    async def _resolve_capability_tile_url(
        self,
        *,
        manifest: dict[str, Any],
        metadata: dict[str, Any],
        provider: str,
        capability_id: str,
        z: int,
        x: int,
        y: int,
        requested_time: str | None,
    ) -> str:
        if provider == "gibs":
            layer_id = str(
                metadata.get("layer_id")
                or metadata.get("layers")
                or capability_id.removeprefix("gibs:")
            ).strip()
            return await self._resolve_gibs_tile_url(
                layer_id=layer_id,
                z=z,
                x=x,
                y=y,
                requested_time=requested_time,
            )

        if provider == "rainviewer":
            if requested_time is not None:
                raise GeospatialUnsupportedTileError(
                    "RainViewer exposes the latest observed radar frame only."
                )
            if z > RainViewerService.MAX_TILE_ZOOM:
                raise GeospatialUnsupportedTileError(
                    "RainViewer public tiles are limited to zoom 7."
                )
            try:
                radar_metadata = (
                    await self.rainviewer_service.get_latest_radar_metadata()
                )
            except RainViewerRequestError as exc:
                raise GeospatialTileRequestError(
                    "RainViewer radar metadata is unavailable."
                ) from exc
            tile_template = str(radar_metadata.get("tile_url_template") or "").strip()
            if not tile_template:
                raise GeospatialUnsupportedTileError(
                    "RainViewer radar metadata has no tile URL."
                )
            return materialize_tile_template(tile_template, z, x, y)

        template = str(
            metadata.get("tile_url_template")
            or metadata.get("url_template")
            or metadata.get("tile_url")
            or metadata.get("url")
            or ""
        ).strip()
        if not template:
            raise GeospatialUnsupportedTileError(
                "Tile URL is missing from provider metadata."
            )

        rendering_mode = (
            str(manifest.get("renderingMode") or manifest.get("type") or "")
            .strip()
            .lower()
        )
        source_protocol = str(metadata.get("source_protocol") or "").strip().lower()
        if rendering_mode in {"wmts"} or source_protocol == "wmts":
            return build_wmts_get_tile_url(
                url=template,
                layer_id=str(
                    metadata.get("layer_id") or metadata.get("layers") or capability_id
                ),
                style=str(
                    metadata.get("style") or metadata.get("wmts_style") or "default"
                ),
                image_format=str(
                    metadata.get("format") or metadata.get("wmts_format") or "image/png"
                ),
                tile_matrix_set=str(metadata.get("tile_matrix_set") or "EPSG:3857"),
                z=z,
                x=x,
                y=y,
                time=requested_time
                or self._optional_tile_time(
                    metadata.get("time") or metadata.get("default_time")
                ),
            )
        if rendering_mode == "wms" or source_protocol == "wms":
            return build_wms_get_map_url(
                url=template,
                layer_id=str(
                    metadata.get("layer_id") or metadata.get("layers") or capability_id
                ),
                crs=str(metadata.get("crs") or "EPSG:3857"),
                image_format=str(
                    metadata.get("format") or metadata.get("wms_format") or "image/png"
                ),
                style=str(metadata.get("style") or ""),
                version=str(metadata.get("wms_version") or "1.1.1"),
                exceptions=str(
                    metadata.get("wms_exceptions") or "application/vnd.ogc.se_inimage"
                ),
                z=z,
                x=x,
                y=y,
                time=requested_time
                or self._optional_tile_time(
                    metadata.get("time") or metadata.get("default_time")
                ),
            )
        return self._resolve_credentialed_tile_template(
            template=template,
            provider=provider,
            capability_id=capability_id,
            z=z,
            x=x,
            y=y,
        )

    # -------------------------------------------------------------------------
    async def _resolve_gibs_tile_url(
        self,
        *,
        layer_id: str,
        z: int,
        x: int,
        y: int,
        requested_time: str | None,
    ) -> str:
        if not layer_id or not all(
            character.isalnum() or character in "_-." for character in layer_id
        ):
            raise GeospatialUnsupportedTileError("NASA GIBS layer id is invalid.")
        try:
            layer = await self.provider_registry.describe_layer("gibs", layer_id)
        except (
            ProviderNotRegisteredError,
            ProviderRegistryError,
            ProviderError,
        ) as exc:
            raise GeospatialTileRequestError(
                "NASA GIBS layer description is unavailable."
            ) from exc
        render = layer.render
        if render is None:
            raise GeospatialUnsupportedTileError(
                f"NASA GIBS layer '{layer_id}' is not renderable."
            )

        effective_time = requested_time or render.time or render.default_time
        rendering_mode = str(render.rendering_mode).strip().lower()
        if rendering_mode == "wmts" and self._is_web_mercator_render(render):
            if render.tile_url_template:
                replacements = {"time": effective_time} if effective_time else {}
                return materialize_tile_template(
                    render.tile_url_template,
                    z,
                    x,
                    y,
                    replacements=replacements,
                )
            if render.url:
                return build_wmts_get_tile_url(
                    url=render.url,
                    layer_id=render.layer_id,
                    style=render.style or "default",
                    image_format=render.format or "image/png",
                    tile_matrix_set=render.tile_matrix_set or "EPSG:3857",
                    z=z,
                    x=x,
                    y=y,
                    time=effective_time,
                )
        if rendering_mode == "wms" and render.url:
            return build_wms_get_map_url(
                url=render.url,
                layer_id=render.layer_id,
                crs=render.crs or "EPSG:3857",
                image_format=render.format or "image/png",
                style=render.style or "",
                version="1.3.0",
                # 1.3.0 exception formats are XML/INIMAGE/BLANK.  XML keeps an
                # upstream error from passing as a rendered PNG tile.
                exceptions="XML",
                z=z,
                x=x,
                y=y,
                time=effective_time,
            )
        raise GeospatialUnsupportedTileError(
            f"NASA GIBS layer '{layer_id}' has no compatible raster render descriptor."
        )

    # -------------------------------------------------------------------------
    @staticmethod
    def _is_web_mercator_render(render: Any) -> bool:
        matrix_set = str(getattr(render, "tile_matrix_set", "") or "").upper()
        crs = str(getattr(render, "crs", "") or "").upper()
        return (
            crs in {"EPSG:3857", "EPSG:900913"}
            or matrix_set in {"EPSG:3857", "EPSG:900913"}
            or "GOOGLEMAPSCOMPATIBLE" in matrix_set
        )

    # -------------------------------------------------------------------------
    @staticmethod
    def _normalize_tile_time(value: str | None) -> str | None:
        if value is None:
            return None
        normalized = str(value).strip()
        if not normalized:
            return None
        if len(normalized) > 64 or not all(
            character.isalnum() or character in "-:TZ+./_" for character in normalized
        ):
            raise GeospatialInvalidRequestError("Raster time is invalid.")
        return normalized

    # -------------------------------------------------------------------------
    @staticmethod
    def _optional_tile_time(value: object) -> str | None:
        return value.strip() if isinstance(value, str) and value.strip() else None

    # -------------------------------------------------------------------------
    @staticmethod
    def _sanitize_tile_url(url: str) -> str:
        parsed = urlsplit(url)
        query: list[tuple[str, str]] = []
        for key, value in parse_qsl(parsed.query, keep_blank_values=True):
            if any(
                marker in key.casefold() for marker in _SENSITIVE_TILE_QUERY_MARKERS
            ):
                value = "[REDACTED]"
            query.append((key, value))
        return urlunsplit(
            (
                parsed.scheme,
                parsed.netloc,
                parsed.path,
                urlencode(query, doseq=True),
                "",
            )
        )

    # -------------------------------------------------------------------------
    def _iter_manifest_payloads_for_account_setup(self) -> Iterator[dict[str, Any]]:
        for collection_name in ("providers", "overlays", "transit", "cameras"):
            yield from getattr(self.catalog_snapshot, collection_name)

    # -------------------------------------------------------------------------
    def _extract_account_setup_record(
        self, payload: dict[str, Any]
    ) -> dict[str, Any] | None:
        auth = json_object(payload.get("auth"))
        requires_credentials = bool(auth.get("required"))
        provider_key = str(
            auth.get("providerKey")
            or payload.get("provider")
            or payload.get("id")
            or ""
        ).strip()
        access_provider_id = str(
            auth.get("accessPageProviderId") or provider_key
        ).strip()
        account_setup = json_object(payload.get("account_setup"))
        has_account_setup = is_json_object(account_setup.get("automation"))
        if (
            (not requires_credentials and not has_account_setup)
            or not provider_key
            or not access_provider_id
        ):
            return None
        if provider_key in {"openaip", "sentinel_hub"}:
            return None

        docs_url = self._extract_docs_url(payload)
        automation = self._build_account_setup_automation(
            provider_key=provider_key,
            docs_url=docs_url,
            account_setup=account_setup,
        )
        instructions = self._build_account_setup_instructions(
            provider_id=provider_key,
            docs_url=docs_url,
            required=True,
        )
        metadata = json_object(payload.get("metadata"))
        return {
            "provider_id": provider_key,
            "name": str(metadata.get("label") or payload.get("name") or provider_key),
            "requires_credentials": True,
            "auth_mode": str(auth.get("type") or "api-key"),
            "docs_url": docs_url,
            "configured": self.credential_resolver.is_configured(provider_key),
            "instructions": instructions,
            "automation": automation,
            "credential_storage_key": provider_key,
            "credential_label": "api_key",
            "key_format_hint": self._key_format_hint(provider_key),
            "validation_supported": provider_key
            in {"tomtom", "windy_webcams", "openaq", "nasa_firms"},
        }

    # -------------------------------------------------------------------------
    def _dedupe_account_setup_records(
        self, records: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        deduped: dict[str, dict[str, Any]] = {}
        for record in records:
            key = str(record.get("provider_id") or "")
            if not key:
                continue
            current = deduped.get(key)
            if current is None or self._account_setup_specificity(
                record
            ) > self._account_setup_specificity(current):
                deduped[key] = record
        return list(deduped.values())

    # -------------------------------------------------------------------------
    @staticmethod
    def _account_setup_specificity(record: dict[str, Any]) -> int:
        automation = json_object(record.get("automation"))
        return (
            sum(
                1
                for field in ("signup_url", "developer_portal_url", "docs_url")
                if automation.get(field)
            )
            + len(automation.get("user_action_notes") or [])
            + len(automation.get("safety_notes") or [])
        )

    # -------------------------------------------------------------------------
    def _build_account_setup_automation(
        self,
        *,
        provider_key: str,
        docs_url: str | None,
        account_setup: dict[str, Any],
    ) -> dict[str, Any]:
        raw = json_object(account_setup.get("automation"))
        support = str(
            raw.get("support") or self._default_automation_support(provider_key)
        )
        signup_url = raw.get("signup_url") or account_setup.get("account_url")
        portal_url = (
            raw.get("developer_portal_url")
            or account_setup.get("dashboard_url")
            or signup_url
        )
        automation_docs_url = (
            raw.get("docs_url") or account_setup.get("documentation_url") or docs_url
        )
        return {
            "support": support,
            "signup_url": signup_url if isinstance(signup_url, str) else None,
            "developer_portal_url": portal_url if isinstance(portal_url, str) else None,
            "docs_url": automation_docs_url
            if isinstance(automation_docs_url, str)
            else None,
            "required_fields": [
                field
                for field in json_array(raw.get("required_fields"))
                if is_json_object(field) and not field.get("sensitive")
            ],
            "user_action_notes": self._string_list(raw.get("user_action_notes"))
            or self._default_user_action_notes(provider_key, support),
            "safety_notes": self._string_list(raw.get("safety_notes"))
            or self._default_safety_notes(provider_key, support),
            "experimental": bool(raw.get("experimental", True)),
            "experimental_label": str(
                raw.get("experimental_label") or "Experimental guided setup"
            ),
        }

    # -------------------------------------------------------------------------
    @staticmethod
    def _default_automation_support(provider_key: str) -> str:
        if provider_key == "opentripmap":
            return "unsupported"
        if provider_key == "google_maps":
            return "manual_only"
        return "agent_assisted"

    # -------------------------------------------------------------------------
    @staticmethod
    def _default_user_action_notes(provider_key: str, support: str) -> list[str]:
        if support == "unsupported":
            return [
                "Open the official documentation and complete provider setup manually."
            ]
        notes = [
            "Open the provider portal from AEGIS and complete account-controlled steps in the provider site.",
            "Pause for any CAPTCHA, login, email verification, 2FA, billing, consent, or key-generation prompts.",
            "Paste the generated API key back into AEGIS when the provider flow is complete.",
        ]
        if provider_key == "google_maps":
            notes.insert(
                1,
                "Create or select a Google Cloud project, enable required APIs, configure billing, and restrict the key in Google Cloud.",
            )
        return notes

    # -------------------------------------------------------------------------
    @staticmethod
    def _default_safety_notes(provider_key: str, support: str) -> list[str]:
        notes = [
            "AEGIS does not collect provider passwords, CAPTCHA responses, 2FA codes, recovery codes, or billing credentials.",
            "Guided setup is experimental and best-effort; manual provider instructions remain the fallback.",
        ]
        if provider_key == "google_maps":
            notes.append(
                "Google Maps Platform production API-key setup requires the user to complete Google Cloud account, project, API, and billing setup manually."
            )
        if support == "unsupported":
            notes.append(
                "Automation support is not currently verified for this provider."
            )
        return notes

    # -------------------------------------------------------------------------
    @staticmethod
    def _key_format_hint(provider_key: str) -> str | None:
        return {
            "nasa_firms": "NASA FIRMS MAP_KEY value",
            "openaq": "OpenAQ API key sent with the X-API-Key header",
            "windy_webcams": "Windy Webcams API key",
        }.get(provider_key)

    # -------------------------------------------------------------------------
    @staticmethod
    def _string_list(value: Any) -> list[str]:
        return (
            [item for item in value if isinstance(item, str) and item.strip()]
            if is_json_array(value)
            else []
        )

    # -------------------------------------------------------------------------
    @staticmethod
    def _extract_docs_url(provider: dict[str, Any]) -> str | None:
        metadata = json_object(provider.get("metadata"))
        for value in (
            metadata.get("official_docs_url"),
            provider.get("official_docs_url"),
            provider.get("source"),
        ):
            if isinstance(value, str) and value.strip():
                return value.strip()
        docs = json_array(provider.get("sourceOfficialDocs"))
        for item in docs:
            if isinstance(item, str) and item.strip():
                return item.strip()
        return None

    # -------------------------------------------------------------------------
    @staticmethod
    def _build_account_setup_instructions(
        *,
        provider_id: str,
        docs_url: str | None,
        required: bool,
    ) -> list[str]:
        if not required:
            return ["No account setup is required for public access."]
        instructions: list[str] = []
        if docs_url:
            instructions.append(
                f"Create or sign in to a provider account using {docs_url}."
            )
        else:
            instructions.append("Create or sign in to the provider account.")
        instructions.append(
            "Generate an API key or access token with map/data read permissions."
        )
        instructions.append(
            f"Store the key using the encrypted Access settings for {provider_id}."
        )
        instructions.append("Refresh AEGIS so the runtime can detect the credential.")
        return instructions

    # -------------------------------------------------------------------------
    def _resolve_credentialed_tile_template(
        self,
        *,
        template: str,
        provider: str,
        capability_id: str,
        z: int,
        x: int,
        y: int,
    ) -> str:
        if "{api_key}" in template:
            try:
                api_key = self.credential_resolver.resolve(provider, mark_used=True)
            except GeospatialCredentialResolutionError as exc:
                raise GeospatialTileCredentialError(
                    f"{self._humanize_provider(provider)} credentials cannot be used."
                ) from exc
            if not api_key:
                raise GeospatialTileCredentialError(
                    f"{self._humanize_provider(provider)} credentials are required."
                )
            template = template.replace("{api_key}", quote(api_key, safe=""))
        if not any(
            token in template for token in ("{z}", "{x}", "{y}", "{bbox-epsg-3857}")
        ):
            raise GeospatialUnsupportedTileError(
                f"Capability '{capability_id}' does not expose a tile template."
            )
        return materialize_tile_template(template, z, x, y)

    # -------------------------------------------------------------------------
    @staticmethod
    def _humanize_provider(provider: str) -> str:
        lookup = {
            "tomtom": "TomTom",
            "google_maps": "Google Maps",
            "openaq": "OpenAQ",
            "arcgis": "ArcGIS",
            "fema": "FEMA",
            "esa": "ESA WorldCover",
            "gibs": "NASA GIBS",
            "rainviewer": "RainViewer",
        }
        return lookup.get(provider, provider or "Provider")

    # -------------------------------------------------------------------------
    @staticmethod
    def _relay_config(metadata: dict[str, Any]) -> dict[str, Any] | None:
        """Return a validated relay transport for a manifest, when declared.

        Some public upstreams (for example FEMA hazards.fema.gov) are restricted
        to specific egress networks and must be reached through an official relay
        that is internationally reachable. The relay is declared in manifest
        metadata and applied at fetch time so the canonical source URL remains
        the recorded provenance.
        """

        relay = metadata.get("relay")
        if not is_json_object(relay):
            return None
        base_url = str(relay.get("base_url") or "").strip().rstrip("?")
        if not base_url.startswith("https://"):
            return None
        parsed = urlsplit(base_url)
        if (
            parsed.hostname != _FEMA_RELAY_HOST
            or parsed.path.rstrip("/") != _FEMA_RELAY_PATH
        ):
            return None
        required_headers = relay.get("required_headers")
        if not is_json_object(required_headers):
            return None
        headers = {
            str(key).strip(): str(value).strip()
            for key, value in required_headers.items()
            if str(value).strip()
        }
        if not headers:
            return None
        return {"base_url": base_url, "required_headers": headers}

    # -------------------------------------------------------------------------
    async def _fetch_tile_with_retry(
        self,
        url: str,
        headers: dict[str, str] | None,
        *,
        attempts: int,
    ) -> bytes:
        for attempt in range(1, attempts + 1):
            try:
                return await self._fetch_binary_url(url, headers=headers)
            except RasterHttpError as exc:
                if (
                    attempt == attempts
                    or exc.diagnostic.category not in _TILE_TRANSIENT_CATEGORIES
                ):
                    raise
                await asyncio.sleep(_TILE_RETRY_BACKOFF_SECONDS * attempt)
        raise AssertionError("unreachable")

    # -------------------------------------------------------------------------
    async def _fetch_binary_url(
        self,
        url: str,
        headers: dict[str, str] | None = None,
    ) -> bytes:
        fetch_headers = {"User-Agent": "AEGIS/1.0"}
        if headers:
            fetch_headers.update(headers)
        body = await fetch_raster_image_url(url, fetch_headers)
        if not body:
            raise ProviderUnavailableError("Provider returned an empty tile body.")
        # Keep the service boundary defensive for test doubles and future helpers.
        if not body.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"RIFF")):
            raise ProviderUnavailableError("Provider returned a non-image tile body.")
        return body

    # -------------------------------------------------------------------------
    @staticmethod
    def _log_raster_failure(error: RasterHttpError) -> None:
        diagnostic = error.diagnostic
        LOGGER.warning(
            "geospatial_tile_proxy_failure category=%s provider=%s capability=%s "
            "status=%s content_type=%s content_length=%s phase=%s upstream=%s",
            diagnostic.category,
            diagnostic.provider_id or "unknown",
            diagnostic.capability_id or "unknown",
            diagnostic.status_code,
            diagnostic.content_type or "unknown",
            diagnostic.content_length,
            diagnostic.failure_phase,
            diagnostic.upstream,
        )
