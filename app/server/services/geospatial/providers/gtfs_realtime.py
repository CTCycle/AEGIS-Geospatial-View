from __future__ import annotations

from server.common.typing import is_json_object, json_array, json_object

import os
from datetime import UTC, datetime
from typing import Any

from google.protobuf.message import DecodeError
from google.transit import gtfs_realtime_pb2

from server.services.geospatial.cache import CacheLookupStatus, GeospatialCache
from server.services.geospatial.providers.base import (
    GeospatialProvider,
    ProviderError,
    ProviderMalformedPayloadError,
    ProviderRequest,
    ProviderResponse,
    ProviderUnsupportedError,
)
from server.services.geospatial.providers.http import (
    BytesFetcher,
    call_bytes_fetcher,
    fetch_bytes_url,
)


FEED_URL_ENV = "AEGIS_GTFS_REALTIME_FEED_URL"


###############################################################################
class GTFSRealtimeProvider(GeospatialProvider):
    provider_id = "gtfs_realtime"

    # -------------------------------------------------------------------------
    def __init__(
        self,
        *,
        fetcher: BytesFetcher | None = None,
        cache: GeospatialCache | None = None,
    ) -> None:
        self.fetcher = fetcher or fetch_bytes_url
        self.cache = cache or GeospatialCache()

    # -------------------------------------------------------------------------
    async def fetch(self, request: ProviderRequest) -> ProviderResponse:
        decoded_feed = request.params.get("decoded_feed")
        # The operator's configured feed is the default when none is passed.
        feed_url = str(
            request.params.get("feed_url") or os.getenv(FEED_URL_ENV) or ""
        ).strip()
        feed_bytes = request.params.get("feed_bytes")
        if is_json_object(decoded_feed):
            payload = self._normalize_decoded_feed(decoded_feed, request=request)
        elif isinstance(feed_bytes, bytes):
            payload = self._parse_protobuf(feed_bytes, request=request)
        elif feed_url:
            payload = await self._fetch_and_parse_feed(feed_url, request=request)
        else:
            raise ProviderUnsupportedError(
                "No GTFS Realtime feed is configured; set "
                f"{FEED_URL_ENV} or pass feed_url."
            )
        warnings = [str(item) for item in json_array(payload.get("warnings"))]
        if (
            payload["summary"]["vehicleCount"]
            and not payload["vehicleRenderingAllowed"]
        ):
            warnings.append(
                "The feed is older than the freshness limit; vehicle positions "
                "were withheld."
            )
        has_content = bool(
            payload["features"] or payload["alerts"] or payload["tripUpdates"]
        )
        return ProviderResponse(
            capability_id=request.capability_id,
            provider_id=self.provider_id,
            payload=payload,
            attribution=["GTFS Realtime feed publisher"],
            result_type="features" if payload["features"] else "metadata",
            result_status="ok" if has_content else "valid_empty",
            stale=bool(payload.get("stale")),
            warnings=warnings,
            source_url=payload.get("feedUrl"),
        )

    # -------------------------------------------------------------------------
    async def _fetch_and_parse_feed(
        self, feed_url: str, *, request: ProviderRequest
    ) -> dict[str, Any]:
        cache_key = f"{self.provider_id}:{feed_url}"
        try:
            feed_bytes = await call_bytes_fetcher(self.fetcher, feed_url, None)
            payload = self._parse_protobuf(feed_bytes, request=request)
            payload["feedUrl"] = feed_url
            self.cache.set(
                cache_key,
                payload,
                ttl_seconds=60,
                stale_while_revalidate_seconds=300,
            )
            return payload
        except ProviderError:
            cached = self.cache.get(cache_key)
            if cached.status == CacheLookupStatus.STALE and is_json_object(
                cached.value
            ):
                stale_payload = json_object(cached.value)
                stale_payload["stale"] = True
                warnings = json_array(stale_payload.get("warnings"))
                warnings.append(
                    "GTFS Realtime feed fetch failed; serving stale parsed feed."
                )
                stale_payload["warnings"] = warnings
                return stale_payload
            raise

    # -------------------------------------------------------------------------
    def _parse_protobuf(
        self, feed_bytes: bytes, *, request: ProviderRequest | None = None
    ) -> dict[str, Any]:
        feed = gtfs_realtime_pb2.FeedMessage()
        try:
            feed.ParseFromString(feed_bytes)
        except DecodeError as exc:
            raise ProviderMalformedPayloadError(
                "The feed is not a valid GTFS Realtime protobuf message."
            ) from exc
        if not feed.HasField("header"):
            raise ProviderMalformedPayloadError(
                "The feed is missing the required GTFS Realtime header."
            )
        entities: list[dict[str, Any]] = []
        for entity in feed.entity:
            entities.append(
                {
                    "id": entity.id,
                    "vehicle": self._vehicle_from_entity(entity),
                    "alert": self._alert_from_entity(entity),
                    "tripUpdate": self._trip_update_from_entity(entity),
                }
            )
        return self._normalize_decoded_feed(
            {
                "header": {
                    "timestamp": int(feed.header.timestamp),
                    "incrementality": int(feed.header.incrementality),
                },
                "entities": entities,
            },
            request=request,
        )

    # -------------------------------------------------------------------------
    def _normalize_decoded_feed(
        self, feed: dict[str, Any], *, request: ProviderRequest | None = None
    ) -> dict[str, Any]:
        entities = [
            entity
            for entity in json_array(feed.get("entities"))
            if is_json_object(entity)
        ]
        vehicles = [
            entity["vehicle"]
            for entity in entities
            if is_json_object(entity.get("vehicle"))
        ]
        alerts = [
            self._alert_feature(entity["alert"])
            for entity in entities
            if is_json_object(entity.get("alert"))
        ]
        trip_updates = [
            self._trip_update_feature(entity["tripUpdate"])
            for entity in entities
            if is_json_object(entity.get("tripUpdate"))
        ]
        feed_timestamp = self._feed_timestamp(feed.get("header"))
        vehicle_rendering_allowed = self._vehicle_rendering_allowed(
            feed_timestamp,
            request=request,
        )
        vehicle_features = [
            feature
            for vehicle in vehicles
            if vehicle_rendering_allowed
            and (feature := self._vehicle_feature(vehicle)) is not None
        ]
        return {
            "renderingMode": "clustered-points",
            "features": vehicle_features,
            "alerts": alerts,
            "tripUpdates": trip_updates,
            "summary": {
                "vehicleCount": len(vehicles),
                "renderedVehicleCount": len(vehicle_features),
                "alertCount": len(alerts),
                "tripUpdateCount": len(trip_updates),
            },
            "feedTimestamp": feed_timestamp,
            "vehicleRenderingAllowed": vehicle_rendering_allowed,
        }

    # -------------------------------------------------------------------------
    def _vehicle_feature(self, vehicle: dict[str, Any]) -> dict[str, Any] | None:
        position = json_object(vehicle.get("position"))
        latitude = position.get("latitude")
        longitude = position.get("longitude")
        if not isinstance(latitude, int | float) or not isinstance(
            longitude, int | float
        ):
            return None
        # float32 on the wire: 5 decimals (~1 m) drops the representation noise.
        coordinates = [round(float(longitude), 5), round(float(latitude), 5)]
        identifier = (
            vehicle.get("id") or vehicle.get("vehicleId") or vehicle.get("label")
        )
        return {
            "type": "Feature",
            "id": identifier,
            "geometry": {"type": "Point", "coordinates": coordinates},
            "properties": {
                "kind": "vehicle",
                "label": vehicle.get("label"),
                "tripId": vehicle.get("tripId"),
                "routeId": vehicle.get("routeId"),
                "bearing": position.get("bearing"),
                "speed": position.get("speed"),
                "timestamp": vehicle.get("timestamp"),
            },
        }

    # -------------------------------------------------------------------------
    def _feed_timestamp(self, header: Any) -> str | None:
        if not is_json_object(header):
            return None
        value = header.get("timestamp")
        if not isinstance(value, (int, float)) or value <= 0:
            return None
        return datetime.fromtimestamp(value, tz=UTC).isoformat()

    # -------------------------------------------------------------------------
    def _vehicle_rendering_allowed(
        self, feed_timestamp: str | None, *, request: ProviderRequest | None
    ) -> bool:
        params = request.params if request is not None else {}
        if params.get("allow_vehicle_rendering") is False:
            return False
        if not feed_timestamp:
            return False
        freshness_seconds = params.get("feed_freshness_seconds", 120)
        try:
            max_age = float(freshness_seconds)
            timestamp = datetime.fromisoformat(feed_timestamp)
        except TypeError, ValueError:
            return False
        return (datetime.now(UTC) - timestamp).total_seconds() <= max_age

    # -------------------------------------------------------------------------
    def _trip_update_feature(self, trip_update: dict[str, Any]) -> dict[str, Any]:
        return {
            "tripId": trip_update.get("tripId") or trip_update.get("trip_id"),
            "routeId": trip_update.get("routeId") or trip_update.get("route_id"),
            "delay": trip_update.get("delay"),
            "stopTimeUpdates": trip_update.get("stopTimeUpdates")
            or trip_update.get("stop_time_updates")
            or [],
        }

    # -------------------------------------------------------------------------
    def _alert_feature(self, alert: dict[str, Any]) -> dict[str, Any]:
        return {
            "cause": alert.get("cause"),
            "effect": alert.get("effect"),
            "header": alert.get("header") or alert.get("headerText"),
            "description": alert.get("description") or alert.get("descriptionText"),
            "informedEntities": alert.get("informedEntities") or [],
            "activePeriodCount": alert.get("activePeriodCount")
            or len(alert.get("activePeriods") or []),
        }

    # -------------------------------------------------------------------------
    def _vehicle_from_entity(self, entity: Any) -> dict[str, Any] | None:
        if not entity.HasField("vehicle"):
            return None
        vehicle = entity.vehicle
        position: dict[str, float] = {}
        # An absent position must not read as 0,0.
        if vehicle.HasField("position"):
            position = {
                "latitude": float(vehicle.position.latitude),
                "longitude": float(vehicle.position.longitude),
                "bearing": float(vehicle.position.bearing),
                "speed": float(vehicle.position.speed),
            }
        return {
            "id": vehicle.vehicle.id,
            "label": vehicle.vehicle.label,
            "tripId": vehicle.trip.trip_id,
            "routeId": vehicle.trip.route_id,
            "timestamp": int(vehicle.timestamp),
            "position": position,
        }

    # -------------------------------------------------------------------------
    def _trip_update_from_entity(self, entity: Any) -> dict[str, Any] | None:
        if not entity.HasField("trip_update"):
            return None
        update = entity.trip_update
        return {
            "tripId": update.trip.trip_id,
            "routeId": update.trip.route_id,
            "delay": update.delay if update.HasField("delay") else None,
            "stopTimeUpdates": [
                {
                    "stopId": item.stop_id,
                    "stopSequence": item.stop_sequence,
                    "arrivalDelay": item.arrival.delay
                    if item.arrival.HasField("delay")
                    else None,
                    "arrivalTime": item.arrival.time or None,
                    "departureDelay": item.departure.delay
                    if item.departure.HasField("delay")
                    else None,
                    "departureTime": item.departure.time or None,
                }
                for item in update.stop_time_update
            ],
        }

    # -------------------------------------------------------------------------
    def _alert_from_entity(self, entity: Any) -> dict[str, Any] | None:
        if not entity.HasField("alert"):
            return None
        alert = entity.alert
        return {
            "cause": gtfs_realtime_pb2.Alert.Cause.Name(alert.cause),
            "effect": gtfs_realtime_pb2.Alert.Effect.Name(alert.effect),
            "header": _translated_text(alert.header_text),
            "description": _translated_text(alert.description_text),
            "informedEntities": [
                {
                    key: value
                    for key, value in (
                        ("agencyId", item.agency_id),
                        ("routeId", item.route_id),
                        ("stopId", item.stop_id),
                        ("tripId", item.trip.trip_id),
                    )
                    if value
                }
                for item in alert.informed_entity
            ],
            "activePeriodCount": len(alert.active_period),
        }


###############################################################################
def _translated_text(text: Any) -> str | None:
    """First translation, preferring English, of a GTFS-RT TranslatedString."""

    translations = list(text.translation)
    preferred = next(
        (item for item in translations if item.language.casefold().startswith("en")),
        translations[0] if translations else None,
    )
    return preferred.text if preferred is not None else None
