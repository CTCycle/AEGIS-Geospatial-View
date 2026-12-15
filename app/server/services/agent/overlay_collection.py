"""Deterministic operations over the active map's overlay collection."""

from __future__ import annotations

from hashlib import sha256
from typing import Any, Iterable, cast
import unicodedata

from server.common.typing import json_object
from server.contracts.geospatial import (
    MapSession,
    MapInspection,
    OverlayCollectionState,
    OverlayInstance,
    ViewportPolicy,
)
from server.domain.agent.decision import ResolvedLocation


###############################################################################
class OverlayCollectionService:
    """Build and merge overlay collections without refetching the map.

    The service is intentionally pure: callers provide the current collection
    and receive a new one with an advanced revision when anything changed.
    """

    # -------------------------------------------------------------------------
    @staticmethod
    def _norm(value: object) -> str:
        text = unicodedata.normalize("NFKC", str(value or "")).casefold()
        return " ".join(
            "".join(
                character if character.isalnum() else " " for character in text
            ).split()
        )

    # -------------------------------------------------------------------------
    @classmethod
    def _stable_id(
        cls, capability_id: str, scope_key: str, variant: dict[str, str | None]
    ) -> str:
        seed = "|".join(
            [
                capability_id,
                scope_key,
                *(f"{key}={variant.get(key) or ''}" for key in sorted(variant)),
            ]
        )
        return f"overlay-{sha256(seed.encode('utf-8')).hexdigest()[:16]}"

    # -------------------------------------------------------------------------
    @classmethod
    def from_rendered_descriptors(
        cls,
        descriptors: Iterable[dict[str, object]],
        *,
        resolved_location: ResolvedLocation,
        viewport: ViewportPolicy,
        revision: int = 0,
    ) -> OverlayCollectionState:
        """Create the authoritative collection for a newly rendered map."""
        location_label = resolved_location.label.strip() or "map"
        session_scope_key = (
            f"location:{cls._norm(location_label)}:"
            f"{resolved_location.latitude:.4f}:{resolved_location.longitude:.4f}"
        )
        instances: list[OverlayInstance] = []
        for raw_descriptor in descriptors:
            descriptor = dict(raw_descriptor)
            overlay_id = str(descriptor.get("id") or descriptor.get("layer_id") or "")
            if not overlay_id:
                continue
            capability_id = str(descriptor.get("capability_id") or overlay_id)
            render_payload = json_object(descriptor.get("render"))
            variant = {
                key: (
                    str(descriptor[key])
                    if descriptor.get(key) is not None
                    else (
                        str(render_payload[key])
                        if render_payload.get(key) is not None
                        else None
                    )
                )
                for key in ("time", "style", "format")
            }
            instance_id = str(
                descriptor.get("instance_id")
                or cls._stable_id(capability_id, session_scope_key, variant)
            )
            descriptor["id"] = instance_id
            descriptor["instance_id"] = instance_id
            descriptor["capability_id"] = capability_id
            label = str(descriptor.get("label") or overlay_id)
            provider = str(descriptor.get("provider") or "unknown")
            overlay_type = str(descriptor.get("type") or "overlay")
            rendering_mode = str(
                descriptor.get("rendering_mode")
                or render_payload.get("rendering_mode")
                or overlay_type
                or "metadata-only"
            )
            raw_inspections = descriptor.get("inspections")
            inspections: list[MapInspection] = []
            if isinstance(raw_inspections, list):
                for raw_inspection in cast(list[Any], raw_inspections):
                    if not isinstance(raw_inspection, dict):
                        continue
                    try:
                        inspections.append(MapInspection.model_validate(raw_inspection))
                    except Exception:  # noqa: BLE001
                        continue
            raw_opacity = descriptor.get("default_opacity")
            opacity = (
                float(raw_opacity) if isinstance(raw_opacity, (int, float)) else 1.0
            )
            instances.append(
                OverlayInstance(
                    instance_id=instance_id,
                    capability_id=capability_id,
                    label=label,
                    provider=provider,
                    overlay_type=overlay_type,
                    rendering_mode=rendering_mode,
                    scope_key=session_scope_key,
                    scope={"kind": "location", "label": location_label},
                    resolved_location=resolved_location,
                    viewport=viewport.model_dump(mode="json"),
                    visible=descriptor.get("visible") is not False,
                    opacity=opacity,
                    render_variant=variant,
                    descriptor=descriptor,
                    inspections=inspections,
                )
            )
        return OverlayCollectionState(revision=revision, instances=instances)

    # -------------------------------------------------------------------------
    @classmethod
    def merge_instances(
        cls,
        base: OverlayCollectionState,
        additions: Iterable[OverlayInstance],
    ) -> OverlayCollectionState:
        """Union rendered instances by identity and scoped location."""

        instances = [item.model_copy(deep=True) for item in base.instances]
        changed = False
        for addition in additions:
            matching_index = next(
                (
                    index
                    for index, current in enumerate(instances)
                    if current.instance_id == addition.instance_id
                    or (
                        current.capability_id == addition.capability_id
                        and cls._same_overlay_location(current, addition)
                    )
                ),
                None,
            )
            if matching_index is None:
                instances.append(addition.model_copy(deep=True))
                changed = True
            elif instances[matching_index] != addition:
                # A later provider result is authoritative for the same
                # capability and scoped location.
                instances[matching_index] = addition.model_copy(deep=True)
                changed = True
        next_revision = base.revision + 1 if changed else base.revision
        return base.model_copy(
            update={"instances": instances, "revision": next_revision},
            deep=True,
        )

    # -------------------------------------------------------------------------
    @classmethod
    def merge_into_map_session(
        cls,
        session: MapSession,
        collection: OverlayCollectionState,
    ) -> MapSession:
        """Replace only the authoritative collection in the map session."""
        return session.model_copy(
            update={"overlay_collection": collection},
            deep=True,
        )

    # -------------------------------------------------------------------------
    @staticmethod
    def _same_overlay_location(
        left: OverlayInstance,
        right: OverlayInstance,
    ) -> bool:
        left_extent = left.descriptor.get("evidence_bbox")
        right_extent = right.descriptor.get("evidence_bbox")
        if left_extent and right_extent and left_extent != right_extent:
            # Results for different places share the session location but
            # not their extent; only a refresh of the same place replaces.
            return False
        left_location = left.resolved_location
        right_location = right.resolved_location
        if left_location is None or right_location is None:
            return left.scope_key == right.scope_key
        return (
            abs(left_location.latitude - right_location.latitude) <= 1e-6
            and abs(left_location.longitude - right_location.longitude) <= 1e-6
        )
