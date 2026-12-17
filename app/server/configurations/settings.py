from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator

from server.common.constants import DEFAULT_SQLITE_LOCK_TIMEOUT_SECONDS


###############################################################################
@dataclass(frozen=True)
class DatabaseSettings:
    database_path: str
    sqlite_lock_timeout_seconds: int = DEFAULT_SQLITE_LOCK_TIMEOUT_SECONDS
    backend: Literal["sqlite"] = "sqlite"


###############################################################################
class RuntimeSettingsBlock(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


###############################################################################
class NominatimSettings(RuntimeSettingsBlock):
    base_url: str = "https://nominatim.openstreetmap.org/search"
    user_agent: str = (
        "AEGIS-Geographics/1.0 "
        "(contact: https://github.com/CTCycle/AEGIS-Geospatial-View)"
    )
    timeout: float = Field(default=10.0, ge=1.0)


###############################################################################
class MapSettings(RuntimeSettingsBlock):
    # Basemap of a new map when the request names none.
    default_basemap_id: str = Field(default="osm_default", min_length=1, max_length=120)


###############################################################################
class ChatRuntimeSettings(RuntimeSettingsBlock):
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
class AgentExecutionSettings(RuntimeSettingsBlock):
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
class OpenMeteoSettings(RuntimeSettingsBlock):
    weather_base_url: str = "https://api.open-meteo.com/v1/forecast"
    air_quality_base_url: str = "https://air-quality-api.open-meteo.com/v1/air-quality"
    user_agent: str = "AEGIS-OpenMeteo/1.0"
    timeout: float = Field(default=15.0, ge=1.0)
    cache_ttl_s: float = Field(default=600.0, ge=30.0)
    min_call_interval_s: float = Field(default=0.15, ge=0.05)


###############################################################################
class OverpassSettings(RuntimeSettingsBlock):
    base_url: str = "https://overpass-api.de/api/interpreter"
    # Public instances tried in order when the main one is down or saturated.
    fallback_urls: tuple[str, ...] = (
        "https://overpass.kumi.systems/api/interpreter",
        "https://overpass.private.coffee/api/interpreter",
    )
    user_agent: str = "AEGIS-Overpass/1.0"
    timeout: float = Field(default=60.0, ge=1.0)
    cache_ttl_s: float = Field(default=600.0, ge=30.0)
    min_call_interval_s: float = Field(default=0.2, ge=0.05)
    default_radius_m: float = Field(default=2500.0, ge=100.0)
    default_limit: int = Field(default=30, ge=1, le=200)


###############################################################################
class RainViewerSettings(RuntimeSettingsBlock):
    metadata_url: str = "https://api.rainviewer.com/public/weather-maps.json"
    user_agent: str = "AEGIS-RainViewer/1.0"
    timeout: float = Field(default=15.0, ge=1.0)
    cache_ttl_s: float = Field(default=300.0, ge=30.0)
    min_call_interval_s: float = Field(default=0.2, ge=0.05)
    tile_smooth: int = Field(default=1, ge=0, le=1)
    tile_snow: int = Field(default=1, ge=0, le=1)


###############################################################################
class GIBSSettings(RuntimeSettingsBlock):
    timeout: float = Field(default=30.0, ge=1.0)
    capabilities_ttl_s: int = Field(default=3600, ge=60)


###############################################################################
class AppSettings(RuntimeSettingsBlock):
    """Application-editable settings, stored as one validated record."""

    nominatim: NominatimSettings = Field(default_factory=NominatimSettings)
    map: MapSettings = Field(default_factory=MapSettings)
    chat: ChatRuntimeSettings = Field(default_factory=ChatRuntimeSettings)
    openmeteo: OpenMeteoSettings = Field(default_factory=OpenMeteoSettings)
    overpass: OverpassSettings = Field(default_factory=OverpassSettings)
    rainviewer: RainViewerSettings = Field(default_factory=RainViewerSettings)
    gibs: GIBSSettings = Field(default_factory=GIBSSettings)
    agent_execution: AgentExecutionSettings = Field(
        default_factory=AgentExecutionSettings
    )

    # -------------------------------------------------------------------------
    def runtime_payload(self) -> dict[str, dict[str, Any]]:
        return self.model_dump(mode="json")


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
