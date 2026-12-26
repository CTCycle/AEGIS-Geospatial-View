"""Build renderer-safe map candidates from typed agent actions."""

from __future__ import annotations

from datetime import UTC, datetime
from math import cos, isfinite, radians
from collections.abc import Callable, Sequence
from typing import Any, cast
from urllib.parse import urlparse
from uuid import uuid4

import shapely

from server.common.identifiers import normalize_target_key
from server.common.typing import is_json_object, json_array, json_object
from server.contracts.geospatial import (
    MapSession,
    OverlayCollectionState,
    OverlayInstance,
    ViewportPolicy,
)
from server.domain.agent.evidence import AgentEvidenceEnvelope
from server.domain.agent.map_plan import (
    AddEvidenceLayerAction,
    PLACE_BUFFER_CAPABILITY_ID,
    PLACE_MARKERS_INSTANCE_ID,
    PLACE_MARKERS_RENDERING_MODE,
    KeepOnlyLayersAction,
    MapAction,
    MarkLocationsAction,
    RemoveLayerAction,
    SetBasemapAction,
    SetLayerOpacityAction,
    SetLayerVisibilityAction,
    SetViewportAction,
)
from server.domain.agent.decision import ResolvedLocation
from server.domain.agent.presentation_contract import (
    FINE_PLACE_FRAME_DEGREES,
    is_fine_place,
)
from server.services.agent.overlay_collection import OverlayCollectionService
from server.services.geospatial.capability_registry import CapabilityRegistry
from server.services.geospatial.land_mask import country_at, country_shapes
from server.services.geospatial.raster_tiles import (
    build_backend_raster_proxy_template,
)


###############################################################################
def _bbox_of_area(location: ResolvedLocation, area_km2: float) -> list[float]:
    """Return a square bbox of about ``area_km2`` centred on ``location``."""

    half_side_km = area_km2**0.5 / 2
    half_lat = min(half_side_km / 111.32, 85.0)
    half_lon = min(
        half_side_km / (111.32 * max(cos(radians(location.latitude)), 0.01)), 179.0
    )
    return [
        location.longitude - half_lon,
        max(location.latitude - half_lat, -85.0),
        location.longitude + half_lon,
        min(location.latitude + half_lat, 85.0),
    ]


###############################################################################
MAX_CITY_VIEWPORT_SPAN_DEGREES = 5.0
MIN_LOCATION_VIEWPORT_SPAN_DEGREES = 0.001
# A country is framed on its main landmasses: parts under this fraction of the
# largest part's area (Azores, Madeira, Canaries, French Guiana) are left out
# of the frame, while comparable landmasses (Alaska, Sicily, Sardinia) stay.
COUNTRY_FRAME_MIN_PART_AREA_RATIO = 0.25
# A single point fits to about city scale, not street level.
MIN_EVIDENCE_VIEWPORT_SPAN_DEGREES = 0.25
# Margin around the places of a multi-place location-only view, per side.
LOCATION_UNION_PADDING = 0.15
# Marked places are framed at neighbourhood scale at most.
MARKER_VIEWPORT_MIN_SPAN_DEGREES = 0.02
# Web Mercator renders latitudes up to about 85.05 degrees.
_MAX_VIEW_LATITUDE = 85.0
_GEOJSON_RENDERING_MODES = frozenset(
    {
        "geojson",
        "arcgis-geojson",
        "clustered-points",
        "choropleth",
        "camera-points",
        "circles",
        PLACE_MARKERS_RENDERING_MODE,
    }
)
_GEOJSON_GEOMETRY_TYPES = frozenset(
    {
        "Point",
        "MultiPoint",
        "LineString",
        "MultiLineString",
        "Polygon",
        "MultiPolygon",
        "GeometryCollection",
    }
)
_RASTER_RENDERING_MODES = frozenset({"xyz", "raster-tile", "wmts", "wms", "tile"})
# Applied only to a descriptor that carries features, so a source without a layer
# of its own still draws the places it returned.
_RENDERING_MODE_ALIASES = {
    "vector": "geojson",
    "feature-collection": "geojson",
    "metadata-only": "geojson",
    "metadata_only": "geojson",
}


###############################################################################
class MapPlanBuildError(ValueError):
    # -------------------------------------------------------------------------
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


###############################################################################
class MapSessionBuilder:
    """Turn catalog descriptors and evidence references into a MapSession."""

    # -------------------------------------------------------------------------
    def __init__(self, *, capability_registry: CapabilityRegistry) -> None:
        self.capability_registry = capability_registry

    # -------------------------------------------------------------------------
    async def build(
        self,
        *,
        location: ResolvedLocation,
        evidence: list[AgentEvidenceEnvelope],
        active_session: MapSession | None,
        actions: list[MapAction],
        current_view_bounds: object = None,
        marked_locations: dict[str, ResolvedLocation] | None = None,
    ) -> MapSession:
        evidence_by_ref = {
            item.evidence_ref: item for item in evidence if item.evidence_ref
        }
        candidate = self._initial_session(location, active_session, actions)
        for action in actions:
            if isinstance(action, MarkLocationsAction):
                candidate = self._mark_locations(
                    candidate,
                    action,
                    marked_locations or {},
                    current_view_bounds=current_view_bounds,
                )
                continue
            candidate = self._apply_action(
                candidate,
                action,
                evidence_by_ref=evidence_by_ref,
                current_view_bounds=current_view_bounds,
            )
        return candidate.model_copy(
            update={"session_id": f"candidate-{uuid4().hex}"},
            deep=True,
        )

    # -------------------------------------------------------------------------
    def _initial_session(
        self,
        location: ResolvedLocation,
        active_session: MapSession | None,
        actions: list[MapAction],
    ) -> MapSession:
        if active_session is not None:
            candidate = active_session.model_copy(deep=True)
            if candidate.resolved_location != location:
                viewport = _viewport_for_location(location)
                return candidate.model_copy(
                    update={
                        "resolved_location": location,
                        "viewport": viewport,
                        "center": {
                            "latitude": viewport.center_latitude,
                            "longitude": viewport.center_longitude,
                        },
                        "bounds": viewport.bbox,
                    },
                    deep=True,
                )
            return candidate
        basemap_action = next(
            (action for action in actions if isinstance(action, SetBasemapAction)),
            None,
        )
        if basemap_action is None:
            raise MapPlanBuildError(
                "missing_basemap",
                "A new map candidate requires a set_basemap action.",
            )
        basemap = self._capability_descriptor(basemap_action.capability_id)
        viewport = _viewport_for_location(location)
        return MapSession(
            session_id=f"candidate-{uuid4().hex}",
            resolved_location=location,
            basemap_id=basemap_action.capability_id,
            viewport=viewport,
            generated_at=datetime.now(UTC),
            payload={"map_candidate": True},
            center={
                "latitude": viewport.center_latitude,
                "longitude": viewport.center_longitude,
            },
            bounds=viewport.bbox,
            basemap=basemap,
            overlay_collection=OverlayCollectionState(),
        )

    # -------------------------------------------------------------------------
    def _apply_action(
        self,
        session: MapSession,
        action: MapAction,
        *,
        evidence_by_ref: dict[str, AgentEvidenceEnvelope],
        current_view_bounds: object = None,
    ) -> MapSession:
        if isinstance(action, SetBasemapAction):
            return session.model_copy(
                update={
                    "basemap_id": action.capability_id,
                    "basemap": self._capability_descriptor(action.capability_id),
                },
                deep=True,
            )
        if isinstance(action, AddEvidenceLayerAction):
            evidence = evidence_by_ref.get(action.evidence_ref)
            if evidence is None:
                raise MapPlanBuildError(
                    "unknown_evidence",
                    f"Evidence '{action.evidence_ref}' is not available to the map plan.",
                )
            if evidence.status == "failed":
                raise MapPlanBuildError(
                    "failed_evidence",
                    f"Evidence '{action.evidence_ref}' failed and cannot be rendered.",
                )
            # Resolved-place buffers have no upstream data layer. Never
            # borrow a model-selected provider's style or attribution.
            if evidence.provenance.get("capability_id") == PLACE_BUFFER_CAPABILITY_ID:
                capability_id = PLACE_BUFFER_CAPABILITY_ID
                descriptor: dict[str, Any] = {
                    "label": "Place buffer",
                    "provider": "aegis",
                    "type": "geojson",
                    "rendering_mode": "geojson",
                    "geometry_type": "Polygon",
                }
            else:
                capability_id = action.capability_id
                descriptor = self._capability_descriptor(capability_id)
            instance_id = f"evidence:{action.evidence_ref}:{capability_id}"
            descriptor.update(
                {
                    "id": instance_id,
                    "instance_id": instance_id,
                    "capability_id": capability_id,
                    "evidence_ref": action.evidence_ref,
                    "evidence_status": evidence.status,
                    "visible": action.visible,
                    "default_opacity": action.opacity,
                }
            )
            # Every layer carries the session location, so its own extent is
            # what distinguishes one compared place from another.
            evidence_extent = _single_evidence_bbox(evidence)
            if evidence_extent is not None:
                descriptor["evidence_bbox"] = evidence_extent
            evidence_payload = json_object(evidence.payload)
            for key in (
                "url",
                "tileUrl",
                "tile_url_template",
                "serviceUrl",
                "service_url",
                "source_url",
                "layers",
                "layerId",
                "layer_id",
                "source_layer",
                "tileMatrixSet",
                "tile_matrix_set",
                "format",
                "version",
                "style",
            ):
                if key in evidence_payload and key not in descriptor:
                    descriptor[key] = evidence_payload[key]
            if "tile_url_template" not in descriptor and isinstance(
                descriptor.get("tileUrl"), str
            ):
                descriptor["tile_url_template"] = descriptor["tileUrl"]
            if "url" not in descriptor and isinstance(
                descriptor.get("serviceUrl"), str
            ):
                descriptor["url"] = descriptor["serviceUrl"]
            render_payload = json_object(evidence_payload.get("render"))
            if render_payload:
                descriptor["render"] = render_payload
            self._apply_backend_raster_proxy(descriptor)
            render_data = _geojson_render_data(evidence.payload)
            if render_data is not None:
                descriptor["data"] = render_data
                descriptor["result_status"] = evidence.summary.get(
                    "result_status", evidence.status
                )
                descriptor["result_type"] = evidence.summary.get(
                    "result_type", "features"
                )
                _match_geometry(descriptor, render_data)
            if action.value_encoding is not None:
                field = action.value_encoding.field
                features: list[dict[str, Any]] = (
                    render_data.get("features", []) if render_data else []
                )
                values = [
                    feature.get("properties", {}).get(field) for feature in features
                ]
                numbers = [
                    float(value)
                    for value in values
                    if isinstance(value, (int, float))
                    and not isinstance(value, bool)
                    and isfinite(value)
                ]
                if not numbers:
                    raise MapPlanBuildError(
                        "invalid_value_field",
                        f"Field '{field}' has no numeric values; choose a numeric evidence field.",
                    )
                low, high = min(numbers), max(numbers)
                # Areas (per-region counts) are shaded; points are sized circles.
                polygonal = any(
                    json_object(feature.get("geometry")).get("type")
                    in {"Polygon", "MultiPolygon"}
                    for feature in features
                )
                if polygonal and action.value_encoding.mode == "heatmap":
                    raise MapPlanBuildError(
                        "invalid_value_encoding",
                        "A heatmap needs point records; shade these areas with mode 'graduated'.",
                    )
                descriptor["value_encoding"] = {
                    "mode": action.value_encoding.mode,
                    "field": field,
                    "min": low,
                    "max": high,
                }
                descriptor["legend"] = _value_encoding_legend(
                    field, low, high, evidence.provenance
                )
                # In a mixed layer the points carry the values, not the buffer.
                shaded = polygonal and descriptor.get("geometry_type") != "Mixed"
                descriptor["rendering_mode"] = "choropleth" if shaded else "circles"
                if shaded:
                    descriptor["geometry_type"] = "Polygon"
                descriptor.pop("render", None)
            self._validate_render_descriptor(descriptor)
            additions = OverlayCollectionService.from_rendered_descriptors(
                [descriptor],
                resolved_location=session.resolved_location,
                viewport=session.viewport,
                revision=session.overlay_collection.revision,
            )
            collection = OverlayCollectionService.merge_instances(
                session.overlay_collection,
                additions.instances,
            )
            return OverlayCollectionService.merge_into_map_session(session, collection)
        if isinstance(action, SetLayerVisibilityAction):
            return self._update_instance(
                session,
                action.instance_id,
                lambda instance: instance.model_copy(
                    update={"visible": action.visible}, deep=True
                ),
            )
        if isinstance(action, SetLayerOpacityAction):
            return self._update_instance(
                session,
                action.instance_id,
                lambda instance: instance.model_copy(
                    update={"opacity": action.opacity}, deep=True
                ),
            )
        if isinstance(action, RemoveLayerAction):
            instances = session.overlay_collection.instances
            if not any(item.instance_id == action.instance_id for item in instances):
                raise _unknown_layer(session, action.instance_id)
            collection = session.overlay_collection.model_copy(
                update={
                    "instances": [
                        item
                        for item in instances
                        if item.instance_id != action.instance_id
                    ],
                    "revision": session.overlay_collection.revision + 1,
                },
                deep=True,
            )
            return OverlayCollectionService.merge_into_map_session(session, collection)
        if isinstance(action, KeepOnlyLayersAction):
            current_ids = {
                item.instance_id for item in session.overlay_collection.instances
            }
            missing = sorted(set(action.instance_ids) - current_ids)
            if missing:
                raise _unknown_layer(session, missing[0])
            kept = [
                item
                for item in session.overlay_collection.instances
                if item.instance_id in set(action.instance_ids)
            ]
            if len(kept) == len(session.overlay_collection.instances):
                return session
            collection = session.overlay_collection.model_copy(
                update={
                    "instances": kept,
                    "revision": session.overlay_collection.revision + 1,
                },
                deep=True,
            )
            return OverlayCollectionService.merge_into_map_session(session, collection)
        if isinstance(action, MarkLocationsAction):
            # Markers need resolved locations; build() applies them.
            raise MapPlanBuildError(
                "missing_location", "Place markers require resolved location refs."
            )
        if action.strategy == "preserve_current":
            return session
        if action.strategy in {"zoom_in", "zoom_out", "pan"}:
            return _with_viewport(
                session, _moved_viewport(session, action, current_view_bounds)
            )
        evidence = [
            evidence_by_ref[ref]
            for ref in (action.evidence_refs or list(evidence_by_ref))
            if ref in evidence_by_ref
        ]
        if action.strategy == "fit_evidence":
            bbox = _evidence_bbox(evidence)
            if bbox is not None:
                distinct_results = (
                    0
                    < max(bbox[2] - bbox[0], bbox[3] - bbox[1])
                    < MIN_EVIDENCE_VIEWPORT_SPAN_DEGREES
                ) and any(
                    isinstance(count := item.summary.get("located_record_count"), int)
                    and count > 1
                    for item in evidence
                )
                # A ranked set of nearby results must remain distinguishable.
                # This changes presentation only; provider query extents and
                # the broad single-point viewport safeguard remain unchanged.
                min_span = (
                    MIN_LOCATION_VIEWPORT_SPAN_DEGREES
                    if distinct_results
                    else MIN_EVIDENCE_VIEWPORT_SPAN_DEGREES
                )
                viewport = _viewport_for_bbox(
                    _with_min_span(bbox, min_span),
                    session.viewport,
                )
                return _with_viewport(session, viewport)
        # Raster evidence carries no bbox; the target place is the validated
        # frame for it, so fit that instead of rejecting the action.
        if action.strategy in {"fit_location", "fit_evidence"}:
            if action.strategy == "fit_location" and action.target_area_km2 is not None:
                return _with_viewport(
                    session,
                    _viewport_for_bbox(
                        _bbox_of_area(
                            session.resolved_location, action.target_area_km2
                        ),
                        session.viewport,
                    ),
                )
            return _with_viewport(
                session,
                _viewport_for_location(session.resolved_location),
            )
        raise MapPlanBuildError(
            "viewport_bounds_unavailable",
            "The requested viewport cannot be derived from validated state.",
        )

    # -------------------------------------------------------------------------
    def _mark_locations(
        self,
        session: MapSession,
        action: MarkLocationsAction,
        marked_locations: dict[str, ResolvedLocation],
        *,
        current_view_bounds: object = None,
    ) -> MapSession:
        """Pin resolved places as one labelled point layer on the current map.

        The map keeps its subject and the view the user is looking at; the
        view only moves when a marker would fall outside it. A move that leaves
        the subject out of frame makes the first marked place the new subject.
        """

        missing = [ref for ref in action.location_refs if ref not in marked_locations]
        if missing:
            raise MapPlanBuildError(
                "missing_location",
                f"'{missing[0]}' is not a resolved location ref. Resolve it with "
                "resolve_geospatial_location and pass the returned ref.",
            )
        points = [
            (location.longitude, location.latitude)
            for location in (marked_locations[ref] for ref in action.location_refs)
        ]
        west, south, east, north = _valid_bbox(
            current_view_bounds
        ) or session_view_bbox(session)
        view = [west, south, east, north]
        if not all(
            west <= lon <= east and south <= lat <= north for lon, lat in points
        ):
            # Frame the markers themselves: the old view does not show them all.
            lons = [lon for lon, _ in points]
            lats = [lat for _, lat in points]
            pad = (
                max(max(lons) - min(lons), max(lats) - min(lats))
                * LOCATION_UNION_PADDING
            )
            view = _with_min_span(
                [min(lons) - pad, min(lats) - pad, max(lons) + pad, max(lats) + pad],
                MARKER_VIEWPORT_MIN_SPAN_DEGREES,
            )
            subject = session.resolved_location
            if not (
                view[0] <= subject.longitude <= view[2]
                and view[1] <= subject.latitude <= view[3]
            ):
                session = session.model_copy(
                    update={
                        "resolved_location": marked_locations[action.location_refs[0]]
                    },
                    deep=True,
                )
        features: list[dict[str, Any]] = []
        for ref in dict.fromkeys(action.location_refs):
            location = marked_locations[ref]
            annotation = action.annotations.get(ref, "").strip()
            name = _marker_name(ref, location.label)
            features.append(
                {
                    "type": "Feature",
                    "geometry": {
                        "type": "Point",
                        "coordinates": [location.longitude, location.latitude],
                    },
                    "properties": {
                        "name": f"{name}: {annotation}" if annotation else name,
                        "label": location.label,
                        "location_ref": ref,
                        "source": "resolved_location",
                        **({"annotation": annotation} if annotation else {}),
                    },
                }
            )
        descriptor: dict[str, Any] = {
            "id": PLACE_MARKERS_INSTANCE_ID,
            "instance_id": PLACE_MARKERS_INSTANCE_ID,
            "capability_id": PLACE_MARKERS_INSTANCE_ID,
            "label": "Marked places",
            "provider": "aegis",
            "type": "geojson",
            "rendering_mode": PLACE_MARKERS_RENDERING_MODE,
            "geometry_type": "point",
            "visible": True,
            "default_opacity": 1.0,
            "data": {"type": "FeatureCollection", "features": features},
            "result_status": "success",
            "result_type": "features",
        }
        self._validate_render_descriptor(descriptor)
        additions = OverlayCollectionService.from_rendered_descriptors(
            [descriptor],
            resolved_location=session.resolved_location,
            viewport=session.viewport,
            revision=session.overlay_collection.revision,
        )
        session = OverlayCollectionService.merge_into_map_session(
            session,
            OverlayCollectionService.merge_instances(
                session.overlay_collection, additions.instances
            ),
        )
        return _with_viewport(session, _viewport_for_bbox(view, session.viewport))

    # -------------------------------------------------------------------------
    def _update_instance(
        self,
        session: MapSession,
        instance_id: str,
        update: Callable[[OverlayInstance], OverlayInstance],
    ) -> MapSession:
        instances = list(session.overlay_collection.instances)
        for index, instance in enumerate(instances):
            if instance.instance_id == instance_id:
                updated = update(instance)
                if updated == instance:
                    return session
                instances[index] = updated
                collection = session.overlay_collection.model_copy(
                    update={
                        "instances": instances,
                        "revision": session.overlay_collection.revision + 1,
                    },
                    deep=True,
                )
                return OverlayCollectionService.merge_into_map_session(
                    session, collection
                )
        raise _unknown_layer(session, instance_id)

    # -------------------------------------------------------------------------
    def _capability_descriptor(self, capability_id: str) -> dict[str, Any]:
        capability = self.capability_registry.get_capability(capability_id)
        if capability is None:
            raise MapPlanBuildError(
                "unknown_capability",
                f"Capability '{capability_id}' is not in the validated catalog.",
            )
        metadata = json_object(capability.get("metadata"))
        descriptor = dict(metadata)
        descriptor.update(
            {
                "id": capability_id,
                "capability_id": capability_id,
                "label": str(
                    metadata.get("label") or capability.get("name") or capability_id
                ),
                "provider": str(capability.get("provider") or "unknown"),
                "type": str(
                    capability.get("type")
                    or capability.get("capabilityKind")
                    or "overlay"
                ),
                "rendering_mode": str(
                    capability.get("renderingMode") or "metadata-only"
                ),
            }
        )
        return descriptor

    # -------------------------------------------------------------------------
    @staticmethod
    def _apply_backend_raster_proxy(descriptor: dict[str, Any]) -> None:
        """Keep public raster URLs server-side in the native map-plan path."""

        render_value = descriptor.get("render")
        render = json_object(render_value)
        rendering_mode = str(
            render.get("rendering_mode")
            or descriptor.get("rendering_mode")
            or descriptor.get("renderingMode")
            or descriptor.get("type")
            or ""
        )
        provider = str(render.get("provider") or descriptor.get("provider") or "")
        proxy_template = build_backend_raster_proxy_template(
            str(descriptor.get("capability_id") or descriptor.get("id") or ""),
            provider=provider,
            render={
                "rendering_mode": rendering_mode,
                "time": render.get("time") or descriptor.get("time"),
                "default_time": render.get("default_time")
                or descriptor.get("default_time"),
            },
        )
        if proxy_template is None:
            return

        source_url = _first_non_proxy_url(
            descriptor.get("source_url"),
            render.get("url"),
            render.get("tile_url_template"),
            descriptor.get("tileUrl"),
            descriptor.get("serviceUrl"),
            descriptor.get("service_url"),
            descriptor.get("url_template"),
            descriptor.get("url"),
            descriptor.get("tile_url_template"),
        )
        if source_url is not None:
            descriptor["source_url"] = source_url
        descriptor["url"] = proxy_template
        descriptor["tile_url_template"] = proxy_template
        if render:
            # The client only accepts a nested render descriptor when its
            # identity fields are complete. Preserve the provider selected
            # for the proxy route so temporal and zoom metadata are retained.
            render.setdefault("provider", provider)
            render.setdefault(
                "layer_id",
                descriptor.get("layer_id")
                or descriptor.get("layerId")
                or descriptor.get("capability_id"),
            )
            render.setdefault("rendering_mode", rendering_mode)
            render["tile_url_template"] = proxy_template
            descriptor["render"] = render
            for key in (
                "time",
                "default_time",
                "min_zoom",
                "max_zoom",
                "tile_size",
                "crs",
                "source_protocol",
                "format",
                "style",
                "tile_matrix_set",
                "attribution",
                "attribution_url",
            ):
                if key not in descriptor and render.get(key) is not None:
                    descriptor[key] = render[key]

    # -------------------------------------------------------------------------
    @staticmethod
    def _validate_render_descriptor(descriptor: dict[str, Any]) -> None:
        """Reject candidates the browser renderer cannot consume safely."""

        mode = (
            str(
                descriptor.get("rendering_mode")
                or descriptor.get("renderingMode")
                or descriptor.get("type")
                or ""
            )
            .strip()
            .casefold()
        )
        if mode in _RENDERING_MODE_ALIASES and descriptor.get("data") is not None:
            mode = _RENDERING_MODE_ALIASES[mode]
            descriptor["rendering_mode"] = mode
        if mode in {"metadata-only", "metadata_only", ""}:
            raise MapPlanBuildError(
                "render_descriptor_unavailable",
                "The selected evidence has no browser-renderable layer descriptor.",
            )
        if mode in _GEOJSON_RENDERING_MODES:
            data = descriptor.get("data")
            has_feature_collection = _valid_geojson_feature_collection(data)
            if data is not None and not has_feature_collection:
                raise MapPlanBuildError(
                    "render_descriptor_invalid",
                    "The GeoJSON layer contains invalid feature data.",
                )
            has_url = _usable_render_url(descriptor.get("url"))
            if not has_feature_collection and not has_url:
                raise MapPlanBuildError(
                    "render_descriptor_unavailable",
                    "The GeoJSON layer is missing feature data or a source URL.",
                )
            return
        if mode in _RASTER_RENDERING_MODES:
            if mode in {"wms", "wmts"} and not descriptor.get("url"):
                service_url = descriptor.get("service_url") or descriptor.get(
                    "serviceUrl"
                )
                if service_url:
                    descriptor["url"] = service_url
            has_source = bool(
                _usable_render_url(
                    descriptor.get("tile_url_template") or descriptor.get("url")
                )
            )
            if not has_source:
                raise MapPlanBuildError(
                    "render_descriptor_unavailable",
                    f"The {mode} layer is missing a tile or service URL.",
                )
            return
        if mode == "vector-tile":
            if not _usable_render_url(
                descriptor.get("tile_url_template") or descriptor.get("url")
            ):
                raise MapPlanBuildError(
                    "render_descriptor_unavailable",
                    "The vector-tile layer is missing a tile URL template.",
                )
            if not str(
                descriptor.get("source_layer") or descriptor.get("layer_id") or ""
            ).strip():
                raise MapPlanBuildError(
                    "render_descriptor_invalid",
                    "The vector-tile layer is missing source_layer metadata.",
                )
            return
        raise MapPlanBuildError(
            "render_descriptor_invalid",
            f"Unsupported browser rendering mode '{mode}'.",
        )


###############################################################################
def _usable_render_url(value: object) -> bool:
    if not isinstance(value, str):
        return False
    candidate = value.strip()
    if not candidate or candidate.startswith("//"):
        return False
    try:
        parsed = urlparse(candidate)
    except ValueError:
        return False
    if parsed.scheme in {"http", "https"}:
        return bool(parsed.netloc)
    return candidate.startswith("/")


###############################################################################
def _first_non_proxy_url(*values: object) -> str | None:
    for value in values:
        if not isinstance(value, str):
            continue
        candidate = value.strip()
        if candidate and not candidate.startswith("/api/geospatial/tiles/"):
            return candidate
    return None


###############################################################################
def _valid_geojson_feature_collection(value: object) -> bool:
    data = json_object(value)
    features = data.get("features")
    if data.get("type") != "FeatureCollection" or not isinstance(features, list):
        return False
    feature_items = cast(list[object], features)
    return bool(feature_items) and all(
        _valid_geojson_feature(feature) for feature in feature_items
    )


###############################################################################
def _valid_geojson_feature(value: object) -> bool:
    feature = json_object(value)
    return feature.get("type") == "Feature" and _valid_geojson_geometry(
        feature.get("geometry")
    )


###############################################################################
def _valid_geojson_geometry(value: object) -> bool:
    geometry = json_object(value)
    geometry_type = geometry.get("type")
    if (
        not isinstance(geometry_type, str)
        or geometry_type not in _GEOJSON_GEOMETRY_TYPES
    ):
        return False
    if geometry_type == "GeometryCollection":
        geometries = geometry.get("geometries")
        if not isinstance(geometries, list):
            return False
        geometry_items = cast(list[object], geometries)
        return bool(geometry_items) and all(
            _valid_geojson_geometry(item) for item in geometry_items
        )
    coordinates = geometry.get("coordinates")
    if geometry_type == "Point":
        return _valid_geojson_position(coordinates)
    if geometry_type == "MultiPoint":
        return _valid_geojson_sequence(coordinates, _valid_geojson_position)
    if geometry_type == "LineString":
        return _valid_geojson_sequence(coordinates, _valid_geojson_position, minimum=2)
    if geometry_type == "MultiLineString":
        return _valid_geojson_sequence(
            coordinates,
            lambda value: _valid_geojson_sequence(
                value, _valid_geojson_position, minimum=2
            ),
        )
    if geometry_type == "Polygon":
        return _valid_geojson_sequence(
            coordinates,
            lambda value: _valid_geojson_sequence(
                value, _valid_geojson_position, minimum=4
            ),
        )
    return _valid_geojson_sequence(
        coordinates,
        lambda value: _valid_geojson_sequence(
            value,
            lambda ring: _valid_geojson_sequence(
                ring, _valid_geojson_position, minimum=4
            ),
        ),
    )


###############################################################################
def _valid_geojson_position(value: object) -> bool:
    if not isinstance(value, list):
        return False
    position = cast(list[object], value)
    return len(position) >= 2 and all(_finite_number(item) for item in position)


###############################################################################
def _finite_number(value: object) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return isfinite(float(value))
    except OverflowError, ValueError:
        return False


###############################################################################
def _valid_geojson_sequence(
    value: object,
    validator: Callable[[object], bool],
    *,
    minimum: int = 1,
) -> bool:
    if not isinstance(value, list):
        return False
    items = cast(list[object], value)
    return len(items) >= minimum and all(validator(item) for item in items)


###############################################################################
def session_view_bbox(session: MapSession) -> list[float]:
    """Return the [west, south, east, north] area the session's view frames."""

    viewport = session.viewport
    lat_span = viewport.radius_m / 111_320
    lon_span = viewport.radius_m / (
        111_320 * max(abs(cos(radians(viewport.center_latitude))), 0.01)
    )
    return (
        _valid_bbox(viewport.bbox)
        or _valid_bbox(session.bounds)
        or [
            viewport.center_longitude - lon_span,
            viewport.center_latitude - lat_span,
            viewport.center_longitude + lon_span,
            viewport.center_latitude + lat_span,
        ]
    )


###############################################################################
def viewport_covering_evidence(
    session: MapSession, evidence: list[AgentEvidenceEnvelope]
) -> MapSession:
    """Widen the viewport until every evidence extent is inside it.

    A comparison map fitted to one of its places hides the others, and the
    browser then rightly reports the required features as not visible.
    """

    extent = _evidence_bbox(evidence)
    current = session_view_bbox(session)
    if extent is None:
        return session
    if extent[2] > 180.0 and current[2] < 0.0:
        current = [current[0] + 360.0, current[1], current[2] + 360.0, current[3]]
    if (
        current[0] <= extent[0]
        and current[1] <= extent[1]
        and current[2] >= extent[2]
        and current[3] >= extent[3]
    ):
        return session
    union = [
        min(current[0], extent[0]),
        min(current[1], extent[1]),
        max(current[2], extent[2]),
        max(current[3], extent[3]),
    ]
    return _with_viewport(session, _viewport_for_bbox(union, session.viewport))


###############################################################################
def location_frame_points(location: ResolvedLocation) -> list[tuple[float, float]]:
    """Points a view must contain to frame this place: an area's extent, else its centre."""

    bbox = (
        None
        if location.location_type in {"city", "municipality"}
        else _usable_location_bbox(location)
    )
    if bbox is None:
        return [(location.longitude, location.latitude)]
    return [(bbox[0], bbox[1]), (bbox[2], bbox[3])]


###############################################################################
def viewport_covering_points(
    session: MapSession, points: list[tuple[float, float]]
) -> MapSession:
    """Widen a location-only view so every (longitude, latitude) point is framed.

    One fit_location frames one place; several requested places need the union
    of their positions, padded so none sits on the edge of the view.
    """

    if not points:
        return session
    west, south, east, north = session_view_bbox(session)
    if all(west <= lon <= east and south <= lat <= north for lon, lat in points):
        return session
    lons = [lon for lon, _ in points] + [west, east]
    lats = [lat for _, lat in points] + [south, north]
    union = [min(lons), min(lats), max(lons), max(lats)]
    pad_lon = (union[2] - union[0]) * LOCATION_UNION_PADDING
    pad_lat = (union[3] - union[1]) * LOCATION_UNION_PADDING
    padded = [
        max(-180.0, union[0] - pad_lon),
        max(-_MAX_VIEW_LATITUDE, union[1] - pad_lat),
        min(180.0, union[2] + pad_lon),
        min(_MAX_VIEW_LATITUDE, union[3] + pad_lat),
    ]
    return _with_viewport(session, _viewport_for_bbox(padded, session.viewport))


###############################################################################
def _with_viewport(session: MapSession, viewport: ViewportPolicy) -> MapSession:
    return session.model_copy(
        update={
            "viewport": viewport,
            "center": {
                "latitude": viewport.center_latitude,
                "longitude": viewport.center_longitude,
            },
            "bounds": viewport.bbox,
        },
        deep=True,
    )


###############################################################################
def _moved_viewport(
    session: MapSession,
    action: SetViewportAction,
    current_view_bounds: object,
) -> ViewportPolicy:
    """Zoom or pan the view the user sees (client-reported, else the session's)."""

    bbox = (
        _valid_bbox(current_view_bounds)
        or _valid_bbox(session.bounds)
        or _valid_bbox(session.viewport.bbox)
    )
    if bbox is None:
        raise MapPlanBuildError(
            "viewport_bounds_unavailable",
            "The current map view is unknown, so it cannot be zoomed or panned.",
        )
    min_lon, min_lat, max_lon, max_lat = bbox
    half_width, half_height = (max_lon - min_lon) / 2, (max_lat - min_lat) / 2
    center_lon, center_lat = (min_lon + max_lon) / 2, (min_lat + max_lat) / 2
    if action.strategy == "pan":
        if action.direction is None:
            raise MapPlanBuildError(
                "viewport_direction_required", "pan requires a direction."
            )
        east = {"east": 1, "west": -1}.get(action.direction, 0)
        north = {"north": 1, "south": -1}.get(action.direction, 0)
        center_lon += east * half_width * action.steps
        center_lat += north * half_height * action.steps
    else:
        if action.anchor == "location":
            center_lon = session.resolved_location.longitude
            center_lat = session.resolved_location.latitude
        factor = 2.0 ** (
            -action.steps if action.strategy == "zoom_in" else action.steps
        )
        half_width *= factor
        half_height *= factor
    min_half_span = MIN_LOCATION_VIEWPORT_SPAN_DEGREES / 2
    half_width = min(max(half_width, min_half_span), 180.0)
    half_height = min(max(half_height, min_half_span), _MAX_VIEW_LATITUDE)
    center_lon = min(max(center_lon, -180.0 + half_width), 180.0 - half_width)
    center_lat = min(
        max(center_lat, -_MAX_VIEW_LATITUDE + half_height),
        _MAX_VIEW_LATITUDE - half_height,
    )
    return _viewport_for_bbox(
        [
            center_lon - half_width,
            center_lat - half_height,
            center_lon + half_width,
            center_lat + half_height,
        ],
        session.viewport,
    )


###############################################################################
def _marker_name(ref: str, label: str) -> str:
    """Name a marker after the place the user asked for.

    A geocoder can answer a district with a building inside it ("ByWard
    Market" -> "National Gallery of Canada, ..., Byward Market"); the marker
    then keeps the requested name rather than the building's.
    """

    label_name = label.split(",")[0].strip() or label
    requested = ref.split(",")[0].strip()
    requested_key = normalize_target_key(requested)
    if (
        requested_key
        and requested_key != normalize_target_key(label_name)
        and requested_key in normalize_target_key(label)
    ):
        return requested if requested != requested.casefold() else requested.title()
    return label_name


###############################################################################
def _viewport_for_location(location: ResolvedLocation) -> ViewportPolicy:
    bbox = _usable_location_bbox(location)
    own_bbox = _valid_bbox(location.bbox)
    if is_fine_place(location.location_type, own_bbox):
        # A landmark or address is framed at street level by construction: a
        # box-less viewport would fall back to the default city-scale radius.
        bbox = _with_min_span(
            own_bbox or [location.longitude, location.latitude] * 2,
            FINE_PLACE_FRAME_DEGREES,
        )
    return ViewportPolicy(
        center_latitude=location.latitude,
        center_longitude=location.longitude,
        bbox=bbox,
    )


###############################################################################
def _usable_location_bbox(location: ResolvedLocation) -> list[float] | None:
    bbox = _valid_bbox(location.bbox)
    if bbox is None:
        return bbox
    min_lon, min_lat, max_lon, max_lat = bbox
    if max(max_lon - min_lon, max_lat - min_lat) < MIN_LOCATION_VIEWPORT_SPAN_DEGREES:
        return None
    if location.location_type == "country":
        return _country_main_landmass_bbox(location, bbox) or bbox
    if location.location_type not in {"city", "municipality"}:
        return bbox
    if (
        max_lon - min_lon > MAX_CITY_VIEWPORT_SPAN_DEGREES
        or max_lat - min_lat > MAX_CITY_VIEWPORT_SPAN_DEGREES
    ):
        return None
    return bbox


###############################################################################
def _country_main_landmass_bbox(
    location: ResolvedLocation, bbox: list[float]
) -> list[float] | None:
    """Bounds of a country's main landmasses, when distant parts widen the geocoder box.

    Only the viewport uses it: the location's own bbox still scopes data
    queries, so overseas territories stay in "earthquakes in Portugal".
    """

    code = country_at(location.longitude, location.latitude)
    if code is None:
        return None
    parts = list(shapely.get_parts(country_shapes()[code]))  # pyright: ignore[reportUnknownMemberType]
    largest = max(float(part.area) for part in parts)
    kept = [
        part
        for part in parts
        if float(part.area) >= largest * COUNTRY_FRAME_MIN_PART_AREA_RATIO
    ]
    if len(kept) == len(parts):
        return None
    min_lon, min_lat, max_lon, max_lat = (
        float(value)
        for value in shapely.union_all(kept).bounds  # pyright: ignore[reportUnknownMemberType]
    )
    narrower = (max_lon - min_lon < bbox[2] - bbox[0]) or (
        max_lat - min_lat < bbox[3] - bbox[1]
    )
    if not narrower or not (
        min_lon <= location.longitude <= max_lon
        and min_lat <= location.latitude <= max_lat
    ):
        return None
    return [min_lon, min_lat, max_lon, max_lat]


###############################################################################
def _with_min_span(bbox: list[float], span: float) -> list[float]:
    min_lon, min_lat, max_lon, max_lat = bbox
    if min(max_lon - min_lon, max_lat - min_lat) >= span:
        return bbox
    half_lon = max(max_lon - min_lon, span) / 2
    half_lat = max(max_lat - min_lat, span) / 2
    center_lon, center_lat = (min_lon + max_lon) / 2, (min_lat + max_lat) / 2
    return [
        max(-180.0, center_lon - half_lon),
        max(-90.0, center_lat - half_lat),
        min(max(180.0, max_lon), center_lon + half_lon),
        min(90.0, center_lat + half_lat),
    ]


###############################################################################
def _viewport_for_bbox(bbox: list[float], previous: ViewportPolicy) -> ViewportPolicy:
    min_lon, min_lat, max_lon, max_lat = bbox
    if max_lon - min_lon >= 360.0:
        min_lon, max_lon = -180.0, 180.0
    center_latitude = (min_lat + max_lat) / 2
    center_longitude = _wrapped((min_lon + max_lon) / 2)
    lat_radius = max(abs(max_lat - min_lat) * 111_320 / 2, 1.0)
    lon_radius = max(
        abs(max_lon - min_lon)
        * 111_320
        * max(abs(cos(radians(center_latitude))), 0.01)
        / 2,
        1.0,
    )
    return ViewportPolicy(
        center_latitude=center_latitude,
        center_longitude=center_longitude,
        radius_m=max(lat_radius, lon_radius, previous.radius_m * 0.1),
        bbox=[min_lon, min_lat, _wrapped(max_lon), max_lat],
    )


###############################################################################
def _wrapped(longitude: float) -> float:
    return longitude - 360.0 if longitude > 180.0 else longitude


###############################################################################
def _valid_bbox(value: object) -> list[float] | None:
    """A usable box; one across the antimeridian continues east of 180 degrees."""

    if isinstance(value, (list, tuple)):
        items = cast(Sequence[object], value)
    else:
        return None
    if len(items) != 4:
        return None
    result: list[float] = []
    for item in items:
        if not isinstance(item, (str, int, float)) or isinstance(item, bool):
            return None
        try:
            result.append(float(item))
        except ValueError:
            return None
    min_lon, min_lat, max_lon, max_lat = result
    if 0 < min_lon <= 180 and -180 <= max_lon < 0 and min_lon - max_lon > 180:
        max_lon = result[2] = max_lon + 360.0
        return result if -90 <= min_lat <= max_lat <= 90 else None
    if not (-180 <= min_lon <= max_lon <= 180 and -90 <= min_lat <= max_lat <= 90):
        return None
    return result


###############################################################################
def _evidence_bbox(evidence: list[AgentEvidenceEnvelope]) -> list[float] | None:
    """Return the union of every evidence item's extent."""

    extents = [
        extent
        for extent in (_single_evidence_bbox(item) for item in evidence)
        if extent
    ]
    if not extents:
        return None
    return [
        min(extent[0] for extent in extents),
        min(extent[1] for extent in extents),
        max(extent[2] for extent in extents),
        max(extent[3] for extent in extents),
    ]


###############################################################################
# Colour ramp the client draws for value-encoded circles; keep in sync with
# VALUE_ENCODING_RAMP in app/client/src/app/core/constants.ts.
VALUE_ENCODING_LOW_COLOR = "#38bdf8"
VALUE_ENCODING_HIGH_COLOR = "#ef4444"


###############################################################################
def _value_encoding_legend(
    field: str, low: float, high: float, provenance: dict[str, Any]
) -> dict[str, Any]:
    declared = provenance.get("units")
    units = json_object(declared).get(field) if isinstance(declared, dict) else declared
    unit_text = units if isinstance(units, str) and units.strip() else None
    suffix = f" {unit_text}" if unit_text else ""
    entries = [
        {"color": VALUE_ENCODING_LOW_COLOR, "value": low, "label": f"{low:g}{suffix}"}
    ]
    if high != low:  # a flat domain has no gradient to show
        entries.append(
            {
                "color": VALUE_ENCODING_HIGH_COLOR,
                "value": high,
                "label": f"{high:g}{suffix}",
            }
        )
    return {
        "kind": "continuous",
        "title": field,
        "units": unit_text,
        "entries": entries,
        "nodata_colors": [],
    }


###############################################################################
def _single_evidence_bbox(item: AgentEvidenceEnvelope) -> list[float] | None:
    for source in (item.summary, item.provenance):
        for key in ("bbox", "bounds", "analysis_bbox"):
            bbox = _valid_bbox(source.get(key))
            if bbox is not None:
                return bbox
        coverage = json_object(source.get("coverage"))
        if coverage:
            bbox = _valid_bbox(coverage.get("bbox"))
            if bbox is not None:
                return bbox
    return None


###############################################################################
_POINT_RENDERING_MODES = {
    "clustered-points",
    "circles",
    "camera-points",
    "place-markers",
}


###############################################################################
def _match_geometry(descriptor: dict[str, Any], render_data: dict[str, Any]) -> None:
    """Draw derived areas or lines as such, not with the source's point style.

    A buffer or clip of point evidence keeps the point capability's identity,
    but a clustered-points layer draws nothing for polygons. A buffer joined
    with the records inside it holds both, and both are drawn.
    """

    mode = str(
        descriptor.get("rendering_mode") or descriptor.get("renderingMode") or ""
    )
    kinds = {
        str(json_object(feature.get("geometry")).get("type") or "")
        for feature in json_array(render_data.get("features"))
        if is_json_object(feature)
    } - {""}
    if (
        mode not in _POINT_RENDERING_MODES
        or not kinds
        or kinds <= {"Point", "MultiPoint"}
    ):
        return
    descriptor["rendering_mode"] = "geojson"
    descriptor.pop("renderingMode", None)
    descriptor["geometry_type"] = (
        "Mixed"
        if kinds & {"Point", "MultiPoint"}
        else "Polygon"
        if kinds & {"Polygon", "MultiPolygon"}
        else "LineString"
    )


###############################################################################
def _geojson_render_data(value: object) -> dict[str, Any] | None:
    """Convert a bounded provider feature payload to client GeoJSON."""

    payload = json_object(value)
    raw_features = payload.get("features")
    if not isinstance(raw_features, list):
        return None
    raw_features = cast(list[Any], raw_features)
    normalized_features = [json_object(item) for item in raw_features]
    if all(
        item.get("type") == "Feature"
        and isinstance(item.get("geometry"), dict)
        and isinstance(
            item.get("properties"), dict
        )  # flat derived records are converted below
        for item in normalized_features
    ):
        return {"type": "FeatureCollection", "features": normalized_features}
    features: list[dict[str, Any]] = []
    for item in normalized_features:
        if not item:
            continue
        raw_geometry = item.get("geometry")
        geometry = cast(dict[str, Any], raw_geometry)
        if isinstance(raw_geometry, dict) and geometry.get("type"):
            properties = dict(item)
            properties.pop("latitude", None)
            properties.pop("longitude", None)
            properties.pop("geometry", None)
            properties.pop("type", None)
            properties.pop("id", None)
            feature: dict[str, Any] = {
                "type": "Feature",
                "geometry": geometry,
                "properties": properties,
            }
            if item.get("id") is not None:
                feature["id"] = item["id"]
            features.append(feature)
            continue
        latitude = item.get("latitude")
        longitude = item.get("longitude")
        if not isinstance(latitude, (int, float)) or isinstance(latitude, bool):
            continue
        if not isinstance(longitude, (int, float)) or isinstance(longitude, bool):
            continue
        properties = dict(item)
        properties.pop("latitude", None)
        properties.pop("longitude", None)
        feature: dict[str, Any] = {
            "type": "Feature",
            "geometry": {
                "type": "Point",
                "coordinates": [float(longitude), float(latitude)],
            },
            "properties": properties,
        }
        if item.get("id") is not None:
            feature["id"] = item["id"]
        features.append(feature)
    return {"type": "FeatureCollection", "features": features}


__all__ = ["MapPlanBuildError", "MapSessionBuilder"]


###############################################################################
def _unknown_layer(session: MapSession, instance_id: str) -> MapPlanBuildError:
    """Name the layers that exist so the model can retry with a real id."""

    layers = [
        f"{item.instance_id} ({item.label})" if item.label else item.instance_id
        for item in session.overlay_collection.instances
    ]
    available = (
        f" Layers on the map: {', '.join(layers)}."
        if layers
        else " The map has no layers."
    )
    return MapPlanBuildError(
        "unknown_layer", f"Layer '{instance_id}' is not in the active map.{available}"
    )
