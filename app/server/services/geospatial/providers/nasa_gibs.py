from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
import re
from typing import Literal
from xml.etree import ElementTree

from server.common.constants import NASA_ATTRIBUTION
from server.common.typing import is_json_object
from server.contracts.geospatial import (
    GeospatialLayerRenderDescriptor,
    GeospatialProviderLayerDescriptor,
)
from server.services.geospatial.cache import CacheLookupStatus, GeospatialCache
from server.services.geospatial.providers.base import (
    GeospatialProvider,
    ProviderInvalidQueryError,
    ProviderRequest,
    ProviderResponse,
    ProviderUnavailableError,
)
from server.services.geospatial.providers.http import (
    TextFetcher,
    call_text_fetcher,
    fetch_text_url,
)

GIBS_WMTS_CAPABILITIES_URL = (
    "https://gibs.earthdata.nasa.gov/wmts/epsg3857/best/1.0.0/WMTSCapabilities.xml"
)
GIBS_WMS_CAPABILITIES_URL = (
    "https://gibs.earthdata.nasa.gov/wms/epsg3857/best/wms.cgi?"
    "service=WMS&request=GetCapabilities&version=1.3.0"
)
GIBS_WMTS_REST_BASE_URL = "https://gibs.earthdata.nasa.gov/wmts/epsg3857/best"
GIBS_WMS_BASE_URL = "https://gibs.earthdata.nasa.gov/wms/epsg3857/best/wms.cgi"
GIBS_USER_AGENT = {"User-Agent": "AEGIS/1.0"}
# How long one failed capabilities download answers for the requests behind it, so
# a map full of tiles does not wait out the same outage tile by tile.
CAPABILITIES_FAILURE_TTL_SECONDS = 30
# A daily layer whose newest image is older than this has stopped publishing
# current imagery; near-real-time products lag by about a day.
STALE_DAILY_LAYER_DAYS = 3
# GIBS publishes a rolling composite such as "NDVI_8Day" as a daily extent; its
# newest image may lag by the length of its period on top of the daily limit.
_COMPOSITE_LAYER_ID = re.compile(r"_(\d+)Day(?:_|$)")
PARTIAL_LATEST_DAY_NOTE = (
    "The newest published day is often only partly filled and can render mostly "
    "empty; an earlier day is more complete."
)


###############################################################################
@dataclass
class ParsedGIBSLayer:
    layer_id: str
    title: str
    abstract: str | None = None
    protocols: set[str] = field(default_factory=lambda: set[str]())
    crs: set[str] = field(default_factory=lambda: set[str]())
    formats: set[str] = field(default_factory=lambda: set[str]())
    styles: set[str] = field(default_factory=lambda: set[str]())
    time_extent: str | None = None
    default_time: str | None = None
    tile_matrix_sets: set[str] = field(default_factory=lambda: set[str]())


ParsedLayers = dict[str, ParsedGIBSLayer]
NO_LAYERS: ParsedLayers = {}


###############################################################################
def _query_words(query: str | None) -> list[str]:
    """Split a free-text layer query into lowercase words; underscores separate."""

    return [word for word in re.split(r"[\W_]+", str(query or "").casefold()) if word]


###############################################################################
def _rank_layers(
    layers: list[GeospatialProviderLayerDescriptor], words: list[str]
) -> list[GeospatialProviderLayerDescriptor]:
    """Keep layers containing every query word, best matches first.

    A word found in the identifier or title counts more than one found only in
    the abstract; an exact identifier match always leads.
    """

    scored: list[tuple[int, GeospatialProviderLayerDescriptor]] = []
    joined = " ".join(words)
    for layer in layers:
        head = " ".join(_query_words(f"{layer.layer_id} {layer.title}"))
        text = f"{head} {' '.join(_query_words(layer.abstract))}"
        if not all(word in text for word in words):
            continue
        score = sum(2 for word in words if word in head) + len(words)
        if " ".join(_query_words(layer.layer_id)) == joined:
            score += 1000
        scored.append((score, layer))
    scored.sort(key=lambda item: -item[0])
    return [layer for _, layer in scored]


###############################################################################
class NASAGIBSProvider(GeospatialProvider):
    provider_id = "gibs"

    # -------------------------------------------------------------------------
    def __init__(
        self,
        *,
        fetcher: TextFetcher | None = None,
        cache: GeospatialCache | None = None,
        cache_ttl_seconds: int = 3600,
        stale_while_revalidate_seconds: int = 86400,
    ) -> None:
        self.fetcher = fetcher or fetch_text_url
        self.cache = cache or GeospatialCache()
        self.cache_ttl_seconds = cache_ttl_seconds
        self.stale_while_revalidate_seconds = stale_while_revalidate_seconds
        self._load_lock = asyncio.Lock()
        self._catalog: (
            tuple[
                ParsedLayers, ParsedLayers, dict[str, GeospatialProviderLayerDescriptor]
            ]
            | None
        ) = None

    # -------------------------------------------------------------------------
    async def list_layers(
        self,
        *,
        query: str | None = None,
        limit: int = 100,
        refresh: bool = False,
    ) -> list[GeospatialProviderLayerDescriptor]:
        layers = list((await self._load_catalog(refresh=refresh)).values())
        words = _query_words(query)
        if words:
            layers = _rank_layers(layers, words)
        return layers[: max(1, min(int(limit), 250))]

    # -------------------------------------------------------------------------
    async def describe_layer(
        self,
        layer_id: str,
        *,
        refresh: bool = False,
    ) -> GeospatialProviderLayerDescriptor:
        layer = (await self._load_catalog(refresh=refresh)).get(str(layer_id).strip())
        if layer is None:
            raise ProviderUnavailableError(
                f"NASA GIBS layer '{layer_id}' was not found."
            )
        return layer

    # -------------------------------------------------------------------------
    async def _load_catalog(
        self, *, refresh: bool
    ) -> dict[str, GeospatialProviderLayerDescriptor]:
        """Every published layer by identifier.

        Each map tile looks its layer up here, so the parsed catalog is kept and
        rebuilt only when a capabilities document was downloaded again.
        """

        async with self._load_lock:
            wmts = wms = NO_LAYERS
            error: ProviderUnavailableError | None = None

            # WMTS is preferred for browser tiles, but the public GIBS service can
            # expose WMS while its WMTS capabilities endpoint is unavailable. A
            # failure in one discovery protocol must not hide a valid descriptor
            # from the other protocol.
            try:
                wmts = await self._load_layers(
                    "wmts",
                    GIBS_WMTS_CAPABILITIES_URL,
                    self._parse_wmts_layers,
                    refresh=refresh,
                )
            except ProviderUnavailableError as exc:
                error = exc
            try:
                wms = await self._load_layers(
                    "wms",
                    GIBS_WMS_CAPABILITIES_URL,
                    self._parse_wms_layers,
                    refresh=refresh,
                )
            except ProviderUnavailableError as exc:
                error = error or exc

            if not wmts and not wms:
                raise error or ProviderUnavailableError(
                    "NASA GIBS capabilities could not be fetched."
                )

            known = self._catalog
            if known is not None and known[0] is wmts and known[1] is wms:
                return known[2]
            descriptors = await asyncio.to_thread(
                self._merge_layer_descriptors, wmts, wms
            )
            catalog = {layer.layer_id: layer for layer in descriptors}
            self._catalog = (wmts, wms, catalog)
            return catalog

    # -------------------------------------------------------------------------
    async def fetch(self, request: ProviderRequest) -> ProviderResponse:
        metadata = request.params.get("metadata")
        manifest_layer_id = ""
        if is_json_object(metadata):
            manifest_layer_id = str(
                metadata.get("layer_id") or metadata.get("layers") or ""
            ).strip()
        layer_id = str(
            request.params.get("layer_id")
            or request.params.get("layer")
            or manifest_layer_id
            or request.capability_id
        )
        layer = await self.describe_layer(layer_id)
        render = layer.render
        request_time = request.time
        end_value = request.params.get("end_time_iso")
        if request_time is not None and end_value:
            try:
                end = datetime.fromisoformat(str(end_value).replace("Z", "+00:00"))
            except ValueError as exc:
                raise ProviderInvalidQueryError(
                    "The end time must be ISO-8601."
                ) from exc
            if end.tzinfo is None:
                end = end.replace(tzinfo=UTC)
            start = (
                request_time.replace(tzinfo=UTC)
                if request_time.tzinfo is None
                else request_time
            )
            if end < start:
                raise ProviderInvalidQueryError(
                    "The end time is before the start time; give a start no later "
                    "than the end."
                )
            # One frame stands for a window: show its newest finished day, not
            # its oldest. A midnight end excludes the day it opens, and today
            # is still being collected.
            newest = min(
                (end - timedelta(microseconds=1)).date(),
                datetime.now(UTC).date() - timedelta(days=1),
            )
            if layer.default_time:
                newest = min(newest, date.fromisoformat(layer.default_time[:10]))
            if newest > start.date():
                request_time = datetime(
                    newest.year, newest.month, newest.day, tzinfo=UTC
                )
        # A layer without a time dimension is a static product: a requested date
        # cannot select anything, so it is neither shown nor reported as observed.
        static_layer = not layer.time_extent and not layer.default_time
        if static_layer:
            request_time = None
        elif request_time is None:
            # Today's daily frame is still being collected and renders black
            # where the satellite has not passed, so "current" is yesterday.
            today = datetime.now(UTC).date()
            if (layer.default_time or "")[:10] == today.isoformat() and (
                layer.time_extent or ""
            ).endswith("/P1D"):
                newest = today - timedelta(days=1)
                request_time = datetime(
                    newest.year, newest.month, newest.day, tzinfo=UTC
                )
        if render is not None and request_time is not None:
            render = render.model_copy(update={"time": request_time.date().isoformat()})
        warnings = list(layer.warnings)
        coverage: dict[str, object] | None = None
        result_status: Literal["ok", "valid_empty"] = "ok"
        if static_layer and request.time is not None:
            coverage = {"temporal_scope_satisfied": False}
            warnings.append(
                "This layer is a static product without dates; the requested time "
                "was ignored."
            )
        elif request_time is not None:
            coverage = self._time_coverage(layer, request_time.date())
            if coverage is not None and coverage["temporal_scope_satisfied"] is False:
                # A date the layer does not publish (not yet, or never) has no
                # tiles: an honest empty result, not a map that renders blank.
                result_status = "valid_empty"
                latest = (
                    f"; the latest available date is {layer.default_time}"
                    if layer.default_time
                    else ""
                )
                warnings.append(
                    f"No imagery is published for {coverage['time']}{latest}."
                )
            elif (
                coverage is not None
                and layer.default_time
                and request_time.date().isoformat() == layer.default_time[:10]
                and (layer.time_extent or "").split(",")[-1].strip().endswith("/P1D")
            ):
                warnings.append(PARTIAL_LATEST_DAY_NOTE)
        elif not static_layer:
            coverage = self._staleness(layer, datetime.now(UTC).date())
            if coverage is not None:
                # "Current" imagery from a daily layer weeks behind is not
                # current: say so instead of showing an old day as today's.
                result_status = "valid_empty"
                warnings.append(
                    f"This layer stopped updating: its last image is from "
                    f"{coverage['latest_available_date']}, "
                    f"{coverage['days_behind']} days ago. Other layers may show "
                    f"the same measurement from a current satellite. "
                    f"{PARTIAL_LATEST_DAY_NOTE}"
                )
        return ProviderResponse(
            capability_id=request.capability_id,
            provider_id=self.provider_id,
            payload={
                "layer": layer.model_dump(mode="json"),
                "render": render.model_dump(mode="json") if render else None,
            },
            result_type="raster",
            result_status=result_status,
            attribution=[NASA_ATTRIBUTION],
            warnings=warnings,
            coverage=coverage,
            # The day the imagery shows: the requested one, or the layer's
            # newest when no date was asked for.
            observation_time=(
                request_time.date().isoformat()
                if request_time is not None
                else (layer.default_time or "")[:10] or None
            ),
        )

    # -------------------------------------------------------------------------
    @staticmethod
    def _staleness(
        layer: GeospatialProviderLayerDescriptor, today: date
    ) -> dict[str, object] | None:
        """Coverage verdict for an undated request to a daily layer that stopped.

        Only layers with a daily (``P1D``) extent qualify: monthly and annual
        products are legitimately older than a few days. A rolling composite is
        allowed its period as well.
        """

        extent = (layer.time_extent or "").split(",")[-1].strip()
        if not extent.endswith("/P1D") or not layer.default_time:
            return None
        try:
            latest = date.fromisoformat(layer.default_time[:10])
        except ValueError:
            return None
        behind = (today - latest).days
        composite = _COMPOSITE_LAYER_ID.search(layer.layer_id)
        period_days = int(composite.group(1)) if composite else 0
        if behind <= period_days + STALE_DAILY_LAYER_DAYS:
            return None
        return {
            "time": today.isoformat(),
            "temporal_scope_satisfied": False,
            "latest_available_date": latest.isoformat(),
            "days_behind": behind,
        }

    # -------------------------------------------------------------------------
    @staticmethod
    def _time_coverage(
        layer: GeospatialProviderLayerDescriptor, day: date
    ) -> dict[str, object] | None:
        """Report whether the layer's catalog time extent contains the requested day.

        Without a parsable extent nothing is known, so no verdict is returned.
        """

        satisfied: bool | None = None
        for part in (layer.time_extent or "").split(","):
            bounds = part.strip().split("/")
            try:
                first = date.fromisoformat(bounds[0][:10])
                last = date.fromisoformat(bounds[1][:10]) if len(bounds) > 1 else first
            except ValueError, IndexError:
                continue
            satisfied = bool(satisfied) or first <= day <= last
        if satisfied is None:
            return None
        coverage: dict[str, object] = {
            "time": day.isoformat(),
            "temporal_scope_satisfied": satisfied,
        }
        if layer.default_time:
            coverage["latest_available_date"] = layer.default_time[:10]
        return coverage

    # -------------------------------------------------------------------------
    async def _load_layers(
        self,
        protocol: str,
        url: str,
        parse: Callable[[ElementTree.Element], ParsedLayers],
        *,
        refresh: bool,
    ) -> ParsedLayers:
        cache_key = f"{self.provider_id}:capabilities:{protocol}"
        failure_key = f"{cache_key}:failure"
        cached = self.cache.get(cache_key)
        if cached.value is not None and not refresh:
            return cached.value
        if not refresh and (failure := self.cache.get(failure_key).value):
            raise ProviderUnavailableError(failure)
        try:
            layers = await self._download_layers(url, parse)
        except ProviderUnavailableError as exc:
            if cached.status == CacheLookupStatus.STALE and cached.value is not None:
                return cached.value
            self.cache.set(
                failure_key, str(exc), ttl_seconds=CAPABILITIES_FAILURE_TTL_SECONDS
            )
            raise
        self.cache.set(
            cache_key,
            layers,
            ttl_seconds=self.cache_ttl_seconds,
            stale_while_revalidate_seconds=self.stale_while_revalidate_seconds,
        )
        return layers

    # -------------------------------------------------------------------------
    async def _download_layers(
        self, url: str, parse: Callable[[ElementTree.Element], ParsedLayers]
    ) -> ParsedLayers:
        try:
            xml_text = await call_text_fetcher(self.fetcher, url, GIBS_USER_AGENT)
        except ProviderUnavailableError:
            raise
        except Exception as exc:
            raise ProviderUnavailableError(
                "NASA GIBS capabilities could not be fetched."
            ) from exc
        try:
            # Several megabytes of XML: parsed off the event loop.
            return await asyncio.to_thread(
                lambda: parse(ElementTree.fromstring(xml_text))
            )
        except ElementTree.ParseError as exc:
            raise ProviderUnavailableError(
                "NASA GIBS capabilities returned malformed XML."
            ) from exc

    # -------------------------------------------------------------------------
    def _parse_wmts_layers(self, root: ElementTree.Element) -> ParsedLayers:
        layers: ParsedLayers = {}
        for element in root.findall(".//{*}Contents/{*}Layer"):
            layer_id = self._child_text(element, "Identifier")
            if not layer_id:
                continue
            layer = ParsedGIBSLayer(
                layer_id=layer_id,
                title=self._child_text(element, "Title") or layer_id,
                abstract=self._child_text(element, "Abstract"),
                protocols={"wmts"},
                crs={"EPSG:3857"},
            )
            for fmt in element.findall("{*}Format"):
                if fmt.text and fmt.text.strip():
                    layer.formats.add(fmt.text.strip())
            for style in element.findall("{*}Style"):
                identifier = self._child_text(style, "Identifier")
                if identifier:
                    layer.styles.add(identifier)
            for matrix in element.findall("{*}TileMatrixSetLink/{*}TileMatrixSet"):
                if matrix.text and matrix.text.strip():
                    layer.tile_matrix_sets.add(matrix.text.strip())
            for dimension in element.findall("{*}Dimension"):
                identifier = self._child_text(dimension, "Identifier")
                if identifier and identifier.lower() == "time":
                    default = self._child_text(dimension, "Default")
                    values = [
                        value.text.strip()
                        for value in dimension.findall("{*}Value")
                        if value.text and value.text.strip()
                    ]
                    layer.default_time = default or self._default_time_from_values(
                        values
                    )
                    layer.time_extent = ",".join(values) if values else None
            layers[layer_id] = layer
        return layers

    # -------------------------------------------------------------------------
    def _parse_wms_layers(self, root: ElementTree.Element) -> ParsedLayers:
        layers: ParsedLayers = {}
        request = root.find(".//{*}Request/{*}GetMap")
        get_map_formats = [
            fmt.text.strip()
            for fmt in (request.findall("{*}Format") if request is not None else [])
            if fmt.text and fmt.text.strip()
        ]
        for element in root.findall(".//{*}Layer"):
            layer_id = self._child_text(element, "Name")
            if not layer_id:
                continue
            layer = ParsedGIBSLayer(
                layer_id=layer_id,
                title=self._child_text(element, "Title") or layer_id,
                abstract=self._child_text(element, "Abstract"),
                protocols={"wms"},
            )
            layer.formats.update(get_map_formats)
            for crs in [*element.findall("{*}CRS"), *element.findall("{*}SRS")]:
                if crs.text and crs.text.strip():
                    layer.crs.add(crs.text.strip())
            for style in element.findall("{*}Style"):
                style_name = self._child_text(style, "Name")
                if style_name:
                    layer.styles.add(style_name)
            for dimension in element.findall("{*}Dimension"):
                if str(dimension.attrib.get("name") or "").lower() == "time":
                    value = str(dimension.text or "").strip()
                    layer.time_extent = value or None
                    layer.default_time = str(
                        dimension.attrib.get("default") or ""
                    ).strip() or self._default_time_from_extent(value)
            layers[layer_id] = layer
        return layers

    # -------------------------------------------------------------------------
    def _merge_layer_descriptors(
        self,
        wmts_layers: ParsedLayers,
        wms_layers: ParsedLayers,
    ) -> list[GeospatialProviderLayerDescriptor]:
        descriptors: list[GeospatialProviderLayerDescriptor] = []
        for layer_id in sorted({*wmts_layers, *wms_layers}):
            parsed = wmts_layers.get(layer_id) or wms_layers[layer_id]
            preferred_mode: Literal["wmts", "wms"] = "wmts"
            if layer_id in wmts_layers and layer_id in wms_layers:
                preferred_mode = (
                    "wmts"
                    if self._wmts_supports_raster(wmts_layers[layer_id])
                    else "wms"
                )
                parsed = self._merge_parsed_layers(
                    wmts_layers[layer_id], wms_layers[layer_id]
                )
                # Only the protocol that will serve the tiles decides the image
                # format; the union would advertise PNG for a JPEG-only WMTS layer.
                parsed.formats = set(
                    (
                        wmts_layers[layer_id]
                        if preferred_mode == "wmts"
                        else wms_layers[layer_id]
                    ).formats
                )
            render = self._build_render_descriptor(
                parsed, preferred_mode=preferred_mode
            )
            descriptors.append(
                GeospatialProviderLayerDescriptor(
                    provider=self.provider_id,
                    layer_id=parsed.layer_id,
                    title=parsed.title,
                    abstract=parsed.abstract,
                    rendering_mode=render.rendering_mode if render else "metadata-only",
                    source_protocol=render.source_protocol
                    if render
                    else "provider-api",
                    data_format=(render.format if render else None)
                    or next(iter(sorted(parsed.formats)), "image/png"),
                    geometry_type="raster-grid",
                    queryable=False,
                    crs=sorted(parsed.crs),
                    formats=sorted(parsed.formats),
                    styles=sorted(parsed.styles) or ["default"],
                    time_extent=parsed.time_extent,
                    default_time=parsed.default_time,
                    tile_matrix_sets=sorted(parsed.tile_matrix_sets),
                    render=render,
                    attribution=[NASA_ATTRIBUTION],
                    warnings=[]
                    if render
                    else [
                        "Layer capabilities do not include renderable WMS or WMTS metadata."
                    ],
                )
            )
        return descriptors

    # -------------------------------------------------------------------------
    def _build_render_descriptor(
        self,
        layer: ParsedGIBSLayer,
        *,
        preferred_mode: Literal["wmts", "wms"] = "wmts",
    ) -> GeospatialLayerRenderDescriptor | None:
        formats = sorted(layer.formats)
        image_format = (
            "image/png" if "image/png" in formats else next(iter(formats), "image/png")
        )
        style = (
            "default"
            if "default" in layer.styles
            else next(iter(sorted(layer.styles)), "default")
        )
        matrix_sets = sorted(layer.tile_matrix_sets)
        matrix_set = next(
            (
                item
                for item in matrix_sets
                if "GOOGLEMAPSCOMPATIBLE" in item.upper()
                or item.upper() in {"EPSG:3857", "EPSG:900913"}
            ),
            None,
        )
        if preferred_mode == "wmts" and "wmts" in layer.protocols and matrix_set:
            time_segment = "{time}" if layer.default_time else "default"
            return GeospatialLayerRenderDescriptor(
                provider=self.provider_id,
                layer_id=layer.layer_id,
                rendering_mode="wmts",
                source_protocol="wmts",
                url=GIBS_WMTS_REST_BASE_URL,
                tile_url_template=(
                    f"{GIBS_WMTS_REST_BASE_URL}/{layer.layer_id}/{style}/"
                    f"{time_segment}/{matrix_set}/{{z}}/{{y}}/{{x}}"
                    f".{self._extension_for_format(image_format)}"
                ),
                crs="EPSG:3857",
                format=image_format,
                style=style,
                default_time=layer.default_time,
                tile_matrix_set=matrix_set,
                tile_size=256,
                min_zoom=0,
                max_zoom=self._max_zoom_for_matrix_set(matrix_set),
                attribution=[NASA_ATTRIBUTION],
            )
        if "wms" in layer.protocols:
            crs = (
                "EPSG:3857"
                if "EPSG:3857" in layer.crs
                else next(iter(sorted(layer.crs)), "EPSG:3857")
            )
            return GeospatialLayerRenderDescriptor(
                provider=self.provider_id,
                layer_id=layer.layer_id,
                rendering_mode="wms",
                source_protocol="wms",
                url=GIBS_WMS_BASE_URL,
                crs=crs,
                format=image_format,
                style=style,
                default_time=layer.default_time,
                tile_size=256,
                attribution=[NASA_ATTRIBUTION],
            )
        return None

    # -------------------------------------------------------------------------
    @staticmethod
    def _wmts_supports_raster(layer: ParsedGIBSLayer) -> bool:
        return any(
            str(image_format).strip().lower().startswith("image/")
            for image_format in layer.formats
        )

    # -------------------------------------------------------------------------
    @staticmethod
    def _merge_parsed_layers(
        primary: ParsedGIBSLayer, secondary: ParsedGIBSLayer
    ) -> ParsedGIBSLayer:
        return ParsedGIBSLayer(
            layer_id=primary.layer_id,
            title=primary.title or secondary.title,
            abstract=primary.abstract or secondary.abstract,
            protocols={*primary.protocols, *secondary.protocols},
            crs={*primary.crs, *secondary.crs},
            formats={*primary.formats, *secondary.formats},
            styles={*primary.styles, *secondary.styles},
            time_extent=primary.time_extent or secondary.time_extent,
            default_time=primary.default_time or secondary.default_time,
            tile_matrix_sets={*primary.tile_matrix_sets, *secondary.tile_matrix_sets},
        )

    # -------------------------------------------------------------------------
    @staticmethod
    def _child_text(element: ElementTree.Element, local_name: str) -> str | None:
        child = element.find(f"{{*}}{local_name}")
        if child is None or child.text is None:
            return None
        stripped = child.text.strip()
        return stripped or None

    # -------------------------------------------------------------------------
    @staticmethod
    def _default_time_from_values(values: list[str]) -> str | None:
        if not values:
            return None
        return values[-1].split("/")[-1].split(",")[-1].strip() or None

    # -------------------------------------------------------------------------
    @classmethod
    def _default_time_from_extent(cls, value: str | None) -> str | None:
        if not value:
            return None
        return cls._default_time_from_values(
            [part.strip() for part in value.split(",") if part.strip()]
        )

    # -------------------------------------------------------------------------
    @staticmethod
    def _extension_for_format(image_format: str) -> str:
        return {
            "image/png": "png",
            "image/jpeg": "jpg",
            "image/jpg": "jpg",
        }.get(image_format.lower(), "png")

    # -------------------------------------------------------------------------
    @staticmethod
    def _max_zoom_for_matrix_set(matrix_set: str) -> int:
        match = re.search(r"(?:^|[_:])level(\d+)$", matrix_set, re.IGNORECASE)
        if match is None:
            return 9
        return max(0, min(int(match.group(1)), 24))
