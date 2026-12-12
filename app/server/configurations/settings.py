from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from server.common.constants import (
    DEFAULT_SQLITE_LOCK_TIMEOUT_SECONDS,
    GIBS_MAX_IMAGE_DIMENSION,
    GIBS_MIN_IMAGE_DIMENSION,
    NASA_ATTRIBUTION,
)


###############################################################################
@dataclass(frozen=True)
class DatabaseSettings:
    database_path: str
    sqlite_lock_timeout_seconds: int = DEFAULT_SQLITE_LOCK_TIMEOUT_SECONDS
    backend: Literal["sqlite"] = "sqlite"


###############################################################################
@dataclass(frozen=True)
class NominatimSettings:
    base_url: str
    user_agent: str
    timeout: float


###############################################################################
@dataclass(frozen=True)
class GeospatialSettings:
    min_timeline_year: int
    max_lat: float
    min_lat: float
    max_lon: float
    min_lon: float
    max_mercator_extent: float


###############################################################################
@dataclass(frozen=True)
class MapSettings:
    default_size_m: float
    render_delay_s: float
    tiles: str


###############################################################################
@dataclass(frozen=True)
class ChatRuntimeSettings:
    max_history_messages: int
    application_timezone: str = "UTC"


###############################################################################
@dataclass(frozen=True)
class AgentExecutionSettings:
    initial_run_seconds: float = 300.0
    simple_seconds: float = 450.0
    complex_seconds: float = 600.0
    context_assembly_seconds: float = 5.0
    native_model_call_seconds: float = 120.0
    tool_execution_seconds: float = 90.0
    tool_absolute_seconds: float = 120.0
    map_assembly_seconds: float = 20.0
    persistence_seconds: float = 5.0
    render_ack_seconds: float = 120.0
    max_tool_result_chars: int = 16384
    max_iterations: int = 40
    max_render_attempts: int = 5
    max_discovery_attempts: int = 4
    max_no_progress_corrections: int = 3
    max_unproductive_steps: int = 5
    simple_max_model_calls: int = 12
    complex_max_model_calls: int = 30
    simple_max_tool_calls: int = 20
    complex_max_tool_calls: int = 60
    simple_max_state_transitions: int = 100
    complex_max_state_transitions: int = 200
    max_parallel_tool_calls: int = 8
    max_consecutive_tool_failures: int = 5
    max_same_failed_fingerprint: int = 3
    max_route_corrections: int = 2
    max_validation_corrections: int = 4
    model_max_attempts: int = 3
    provider_max_attempts: int = 3
    retry_backoff_base_seconds: float = 0.25
    retry_backoff_max_seconds: float = 2.0
    provider_request_seconds: float = 30.0
    vision_policy: str = "disabled"
    vision_max_calls: int = 2
    max_output_tokens: int = 32768


###############################################################################
@dataclass(frozen=True)
class OpenMeteoSettings:
    weather_base_url: str
    air_quality_base_url: str
    user_agent: str
    timeout: float
    cache_ttl_s: float
    min_call_interval_s: float


###############################################################################
@dataclass(frozen=True)
class OverpassSettings:
    base_url: str
    fallback_urls: tuple[str, ...]
    user_agent: str
    timeout: float
    cache_ttl_s: float
    min_call_interval_s: float
    default_radius_m: float
    default_limit: int


###############################################################################
@dataclass(frozen=True)
class RainViewerSettings:
    metadata_url: str
    user_agent: str
    timeout: float
    cache_ttl_s: float
    min_call_interval_s: float
    tile_color_scheme: int
    tile_smooth: int
    tile_snow: int


###############################################################################
@dataclass(frozen=True)
class GIBSSettings:
    user_agent: str
    timeout: float
    capabilities_ttl_s: float
    max_cache_entries: int
    bbox_precision: int
    wms_base_endpoints: dict[str, str]
    nasa_attribution: str
    retry_backoff_s: float
    min_visual_radius_m: float
    image_width: int
    image_height: int
    default_layer: str
    capabilities_endpoints: dict[str, str]
    ows_namespaces: dict[str, str]
    layer_sync_user_agent: str
    layer_sync_timeout: float


###############################################################################
@dataclass(frozen=True)
class ServerSettings:
    database: DatabaseSettings
    nominatim: NominatimSettings
    geospatial: GeospatialSettings
    map: MapSettings
    chat: ChatRuntimeSettings
    openmeteo: OpenMeteoSettings
    overpass: OverpassSettings
    rainviewer: RainViewerSettings
    gibs: GIBSSettings
    agent_execution: AgentExecutionSettings = AgentExecutionSettings()


###############################################################################
class StrictJsonSettings(BaseModel):
    model_config = SettingsConfigDict(extra="forbid")


###############################################################################
class JsonNominatimSettings(StrictJsonSettings):
    base_url: str = "https://nominatim.openstreetmap.org/search"
    user_agent: str = "AEGIS-Geographics/1.0 (contact: support@aegis-geographics.local)"
    timeout: float = Field(default=10.0, ge=1.0)


###############################################################################
class JsonGeospatialSettings(StrictJsonSettings):
    min_timeline_year: int = Field(default=1900, ge=1, le=9999)
    max_lat: float = Field(default=90.0, ge=-90.0, le=90.0)
    min_lat: float = Field(default=-90.0, ge=-90.0, le=90.0)
    max_lon: float = Field(default=180.0, ge=-180.0, le=180.0)
    min_lon: float = Field(default=-180.0, ge=-180.0, le=180.0)
    max_mercator_extent: float = Field(default=20037508.3427892, gt=0.0)

    # -------------------------------------------------------------------------
    @model_validator(mode="after")
    def validate_ranges(self) -> "JsonGeospatialSettings":
        if self.min_lat > self.max_lat:
            raise ValueError("min_lat must not exceed max_lat")
        if self.min_lon > self.max_lon:
            raise ValueError("min_lon must not exceed max_lon")
        return self


###############################################################################
class JsonMapSettings(StrictJsonSettings):
    default_size_m: float = Field(default=500.0, ge=1.0)
    render_delay_s: float = Field(default=1.0, ge=0.0)
    tiles: str = "OpenStreetMap"


###############################################################################
class JsonChatRuntimeSettings(StrictJsonSettings):
    max_history_messages: int = Field(default=24, ge=1, le=500)
    application_timezone: str = "UTC"

    # -------------------------------------------------------------------------
    @field_validator("application_timezone")
    @classmethod
    def validate_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ValueError, ZoneInfoNotFoundError) as exc:
            raise ValueError(
                "Enter a valid IANA timezone such as Europe/Rome."
            ) from exc
        return value


###############################################################################
class JsonAgentExecutionSettings(StrictJsonSettings):
    initial_run_seconds: float = Field(default=300.0, ge=1.0, le=3600.0)
    simple_seconds: float = Field(default=450.0, ge=1.0, le=3600.0)
    complex_seconds: float = Field(default=600.0, ge=1.0, le=3600.0)
    context_assembly_seconds: float = Field(default=5.0, ge=0.1)
    native_model_call_seconds: float = Field(default=120.0, ge=0.1, le=600.0)
    tool_execution_seconds: float = Field(default=90.0, ge=0.1, le=600.0)
    tool_absolute_seconds: float = Field(default=120.0, ge=0.1, le=600.0)
    map_assembly_seconds: float = Field(default=20.0, ge=0.1)
    persistence_seconds: float = Field(default=5.0, ge=0.1)
    render_ack_seconds: float = Field(default=120.0, ge=0.1, le=600.0)
    max_tool_result_chars: int = Field(default=16384, ge=128, le=500000)
    max_iterations: int = Field(default=40, ge=1, le=1000)
    max_render_attempts: int = Field(default=5, ge=1, le=100)
    max_discovery_attempts: int = Field(default=4, ge=1, le=100)
    max_no_progress_corrections: int = Field(default=3, ge=0, le=20)
    max_unproductive_steps: int = Field(default=5, ge=1, le=50)
    simple_max_model_calls: int = Field(default=12, ge=1, le=1000)
    complex_max_model_calls: int = Field(default=30, ge=1, le=1000)
    simple_max_tool_calls: int = Field(default=20, ge=1, le=2000)
    complex_max_tool_calls: int = Field(default=60, ge=1, le=2000)
    simple_max_state_transitions: int = Field(default=100, ge=1, le=5000)
    complex_max_state_transitions: int = Field(default=200, ge=1, le=5000)
    max_parallel_tool_calls: int = Field(default=8, ge=1, le=64)
    max_consecutive_tool_failures: int = Field(default=5, ge=1, le=50)
    max_same_failed_fingerprint: int = Field(default=3, ge=1, le=50)
    max_route_corrections: int = Field(default=2, ge=0, le=20)
    max_validation_corrections: int = Field(default=4, ge=0, le=50)
    model_max_attempts: int = Field(default=3, ge=1, le=20)
    provider_max_attempts: int = Field(default=3, ge=1, le=20)
    retry_backoff_base_seconds: float = Field(default=0.25, ge=0.0, le=60.0)
    retry_backoff_max_seconds: float = Field(default=2.0, ge=0.0, le=120.0)
    provider_request_seconds: float = Field(default=30.0, ge=0.1, le=300.0)
    vision_policy: Literal["disabled", "always", "on_failure", "final_check"] = (
        "disabled"
    )
    vision_max_calls: int = Field(default=2, ge=1, le=8)
    max_output_tokens: int = Field(default=32768, ge=1024, le=262144)


###############################################################################
class JsonOpenMeteoSettings(StrictJsonSettings):
    weather_base_url: str = "https://api.open-meteo.com/v1/forecast"
    air_quality_base_url: str = "https://air-quality-api.open-meteo.com/v1/air-quality"
    user_agent: str = "AEGIS-OpenMeteo/1.0"
    timeout: float = Field(default=15.0, ge=1.0)
    cache_ttl_s: float = Field(default=600.0, ge=30.0)
    min_call_interval_s: float = Field(default=0.15, ge=0.05)


###############################################################################
class JsonOverpassSettings(StrictJsonSettings):
    base_url: str = "https://overpass-api.de/api/interpreter"
    # Public instances tried in order when the main one is down or saturated.
    fallback_urls: list[str] = Field(
        default_factory=lambda: [
            "https://overpass.kumi.systems/api/interpreter",
            "https://overpass.private.coffee/api/interpreter",
        ]
    )
    user_agent: str = "AEGIS-Overpass/1.0"
    timeout: float = Field(default=20.0, ge=1.0)
    cache_ttl_s: float = Field(default=600.0, ge=30.0)
    min_call_interval_s: float = Field(default=0.2, ge=0.05)
    default_radius_m: float = Field(default=2500.0, ge=100.0)
    default_limit: int = Field(default=30, ge=1, le=200)


###############################################################################
class JsonRainViewerSettings(StrictJsonSettings):
    metadata_url: str = "https://api.rainviewer.com/public/weather-maps.json"
    user_agent: str = "AEGIS-RainViewer/1.0"
    timeout: float = Field(default=15.0, ge=1.0)
    cache_ttl_s: float = Field(default=300.0, ge=30.0)
    min_call_interval_s: float = Field(default=0.2, ge=0.05)
    tile_color_scheme: int = Field(default=2, ge=0, le=6)
    tile_smooth: int = Field(default=1, ge=0, le=1)
    tile_snow: int = Field(default=1, ge=0, le=1)


###############################################################################
class JsonGIBSSettings(StrictJsonSettings):
    user_agent: str = "AEGIS-GIBS/1.0"
    timeout: float = Field(default=20.0, ge=1.0)
    capabilities_ttl_s: float = Field(default=21600.0, ge=60.0)
    max_cache_entries: int = Field(default=24, ge=1)
    bbox_precision: int = Field(default=6, ge=0)
    wms_base_endpoints: dict[str, str] = Field(
        default_factory=lambda: {
            "EPSG:3857": "https://gibs.earthdata.nasa.gov/wms/epsg3857/best/wms.cgi",
            "EPSG:4326": "https://gibs.earthdata.nasa.gov/wms/epsg4326/best/wms.cgi",
        },
        min_length=1,
    )
    retry_backoff_s: float = Field(default=2.0, ge=0.1)
    min_visual_radius_m: float = Field(default=20000.0, ge=1000.0)
    image_width: int = Field(
        default=1024,
        ge=GIBS_MIN_IMAGE_DIMENSION,
        le=GIBS_MAX_IMAGE_DIMENSION,
    )
    image_height: int = Field(
        default=1024,
        ge=GIBS_MIN_IMAGE_DIMENSION,
        le=GIBS_MAX_IMAGE_DIMENSION,
    )
    default_layer: str = "VIIRS_SNPP_CorrectedReflectance_TrueColor"
    capabilities_endpoints: dict[str, str] = Field(
        default_factory=lambda: {
            "EPSG:4326": "https://gibs.earthdata.nasa.gov/wmts/epsg4326/best/1.0.0/WMTSCapabilities.xml",
            "EPSG:3857": "https://gibs.earthdata.nasa.gov/wmts/epsg3857/best/1.0.0/WMTSCapabilities.xml",
            "EPSG:3413": "https://gibs.earthdata.nasa.gov/wmts/epsg3413/best/1.0.0/WMTSCapabilities.xml",
            "EPSG:3031": "https://gibs.earthdata.nasa.gov/wmts/epsg3031/best/1.0.0/WMTSCapabilities.xml",
        },
        min_length=1,
    )
    ows_namespaces: dict[str, str] = Field(
        default_factory=lambda: {"ows": "http://www.opengis.net/ows/1.1"},
        min_length=1,
    )
    layer_sync_user_agent: str = "AEGIS-GIBS-LayerSync/1.0"
    layer_sync_timeout: float = Field(default=30.0, ge=1.0)


RUNTIME_SETTING_BLOCKS = (
    "nominatim",
    "geospatial",
    "map",
    "chat",
    "openmeteo",
    "overpass",
    "rainviewer",
    "gibs",
    "agent_execution",
)


###############################################################################
def build_database_settings() -> DatabaseSettings:
    from server.configurations.database_configuration import (
        load_database_configuration,
    )

    configuration = load_database_configuration()
    return DatabaseSettings(
        database_path=configuration.database_path,
        sqlite_lock_timeout_seconds=configuration.sqlite_lock_timeout_seconds,
        backend=configuration.backend,
    )


###############################################################################
class AppSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="",
        case_sensitive=False,
        extra="forbid",
    )

    nominatim: JsonNominatimSettings = Field(default_factory=JsonNominatimSettings)
    geospatial: JsonGeospatialSettings = Field(default_factory=JsonGeospatialSettings)
    map: JsonMapSettings = Field(default_factory=JsonMapSettings)
    chat: JsonChatRuntimeSettings = Field(default_factory=JsonChatRuntimeSettings)
    openmeteo: JsonOpenMeteoSettings = Field(default_factory=JsonOpenMeteoSettings)
    overpass: JsonOverpassSettings = Field(default_factory=JsonOverpassSettings)
    rainviewer: JsonRainViewerSettings = Field(default_factory=JsonRainViewerSettings)
    gibs: JsonGIBSSettings = Field(default_factory=JsonGIBSSettings)
    agent_execution: JsonAgentExecutionSettings = Field(
        default_factory=JsonAgentExecutionSettings
    )

    fastapi_host: str = "127.0.0.1"
    fastapi_port: int = Field(default=8000, ge=1, le=65535)
    ui_host: str = "127.0.0.1"
    ui_port: int = Field(default=8001, ge=1, le=65535)
    reload: bool = True
    optional_dependencies: bool = True

    # -------------------------------------------------------------------------
    @field_validator("fastapi_host", "ui_host", mode="before")
    @classmethod
    def normalize_required_strings(cls, value: Any) -> str:
        text = str(value).strip() if value is not None else ""
        return text or "127.0.0.1"

    # -------------------------------------------------------------------------
    def to_server_settings(
        self, database_settings: DatabaseSettings | None = None
    ) -> ServerSettings:
        gibs_wms_base_endpoints = _normalize_upper_key_mapping(
            self.gibs.wms_base_endpoints,
        )
        gibs_capabilities_endpoints = _normalize_upper_key_mapping(
            self.gibs.capabilities_endpoints,
        )
        gibs_namespaces = _normalize_key_mapping(self.gibs.ows_namespaces)

        return ServerSettings(
            database=database_settings or build_database_settings(),
            nominatim=NominatimSettings(
                base_url=self.nominatim.base_url,
                user_agent=self.nominatim.user_agent,
                timeout=self.nominatim.timeout,
            ),
            geospatial=GeospatialSettings(
                min_timeline_year=self.geospatial.min_timeline_year,
                max_lat=self.geospatial.max_lat,
                min_lat=self.geospatial.min_lat,
                max_lon=self.geospatial.max_lon,
                min_lon=self.geospatial.min_lon,
                max_mercator_extent=self.geospatial.max_mercator_extent,
            ),
            map=MapSettings(
                default_size_m=self.map.default_size_m,
                render_delay_s=self.map.render_delay_s,
                tiles=self.map.tiles,
            ),
            chat=ChatRuntimeSettings(
                max_history_messages=self.chat.max_history_messages,
                application_timezone=self.chat.application_timezone,
            ),
            agent_execution=AgentExecutionSettings(
                initial_run_seconds=self.agent_execution.initial_run_seconds,
                simple_seconds=self.agent_execution.simple_seconds,
                complex_seconds=self.agent_execution.complex_seconds,
                context_assembly_seconds=self.agent_execution.context_assembly_seconds,
                native_model_call_seconds=self.agent_execution.native_model_call_seconds,
                tool_execution_seconds=self.agent_execution.tool_execution_seconds,
                tool_absolute_seconds=self.agent_execution.tool_absolute_seconds,
                map_assembly_seconds=self.agent_execution.map_assembly_seconds,
                persistence_seconds=self.agent_execution.persistence_seconds,
                render_ack_seconds=self.agent_execution.render_ack_seconds,
                max_tool_result_chars=self.agent_execution.max_tool_result_chars,
                max_iterations=self.agent_execution.max_iterations,
                max_render_attempts=self.agent_execution.max_render_attempts,
                max_discovery_attempts=self.agent_execution.max_discovery_attempts,
                max_no_progress_corrections=self.agent_execution.max_no_progress_corrections,
                simple_max_model_calls=self.agent_execution.simple_max_model_calls,
                complex_max_model_calls=self.agent_execution.complex_max_model_calls,
                simple_max_tool_calls=self.agent_execution.simple_max_tool_calls,
                complex_max_tool_calls=self.agent_execution.complex_max_tool_calls,
                simple_max_state_transitions=self.agent_execution.simple_max_state_transitions,
                complex_max_state_transitions=self.agent_execution.complex_max_state_transitions,
                max_parallel_tool_calls=self.agent_execution.max_parallel_tool_calls,
                max_consecutive_tool_failures=self.agent_execution.max_consecutive_tool_failures,
                max_same_failed_fingerprint=self.agent_execution.max_same_failed_fingerprint,
                max_route_corrections=self.agent_execution.max_route_corrections,
                max_validation_corrections=self.agent_execution.max_validation_corrections,
                model_max_attempts=self.agent_execution.model_max_attempts,
                provider_max_attempts=self.agent_execution.provider_max_attempts,
                retry_backoff_base_seconds=self.agent_execution.retry_backoff_base_seconds,
                retry_backoff_max_seconds=self.agent_execution.retry_backoff_max_seconds,
                provider_request_seconds=self.agent_execution.provider_request_seconds,
                vision_policy=self.agent_execution.vision_policy,
                vision_max_calls=self.agent_execution.vision_max_calls,
                max_output_tokens=self.agent_execution.max_output_tokens,
            ),
            openmeteo=OpenMeteoSettings(
                weather_base_url=self.openmeteo.weather_base_url,
                air_quality_base_url=self.openmeteo.air_quality_base_url,
                user_agent=self.openmeteo.user_agent,
                timeout=self.openmeteo.timeout,
                cache_ttl_s=self.openmeteo.cache_ttl_s,
                min_call_interval_s=self.openmeteo.min_call_interval_s,
            ),
            overpass=OverpassSettings(
                base_url=self.overpass.base_url,
                fallback_urls=tuple(self.overpass.fallback_urls),
                user_agent=self.overpass.user_agent,
                timeout=self.overpass.timeout,
                cache_ttl_s=self.overpass.cache_ttl_s,
                min_call_interval_s=self.overpass.min_call_interval_s,
                default_radius_m=self.overpass.default_radius_m,
                default_limit=self.overpass.default_limit,
            ),
            rainviewer=RainViewerSettings(
                metadata_url=self.rainviewer.metadata_url,
                user_agent=self.rainviewer.user_agent,
                timeout=self.rainviewer.timeout,
                cache_ttl_s=self.rainviewer.cache_ttl_s,
                min_call_interval_s=self.rainviewer.min_call_interval_s,
                tile_color_scheme=self.rainviewer.tile_color_scheme,
                tile_smooth=self.rainviewer.tile_smooth,
                tile_snow=self.rainviewer.tile_snow,
            ),
            gibs=GIBSSettings(
                user_agent=self.gibs.user_agent,
                timeout=self.gibs.timeout,
                capabilities_ttl_s=self.gibs.capabilities_ttl_s,
                max_cache_entries=self.gibs.max_cache_entries,
                bbox_precision=self.gibs.bbox_precision,
                wms_base_endpoints=gibs_wms_base_endpoints,
                nasa_attribution=NASA_ATTRIBUTION,
                retry_backoff_s=self.gibs.retry_backoff_s,
                min_visual_radius_m=self.gibs.min_visual_radius_m,
                image_width=self.gibs.image_width,
                image_height=self.gibs.image_height,
                default_layer=self.gibs.default_layer,
                capabilities_endpoints=gibs_capabilities_endpoints,
                ows_namespaces=gibs_namespaces,
                layer_sync_user_agent=self.gibs.layer_sync_user_agent,
                layer_sync_timeout=self.gibs.layer_sync_timeout,
            ),
        )

    # -------------------------------------------------------------------------
    def runtime_payload(self) -> dict[str, Any]:
        """Return only application-editable settings, excluding bootstrap values."""

        dumped = self.model_dump(mode="json")
        return {block: dumped[block] for block in RUNTIME_SETTING_BLOCKS}


###############################################################################
def _normalize_upper_key_mapping(
    mapping: dict[str, str],
) -> dict[str, str]:
    normalized: dict[str, str] = {}
    for key, value in mapping.items():
        k = str(key).strip().upper()
        v = str(value).strip()
        if k and v:
            normalized[k] = v
    return normalized


###############################################################################
def _normalize_key_mapping(
    mapping: dict[str, str],
) -> dict[str, str]:
    normalized: dict[str, str] = {}
    for key, value in mapping.items():
        k = str(key).strip()
        v = str(value).strip()
        if k and v:
            normalized[k] = v
    return normalized
