from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from server.common.time import utc_now
from server.domain.agent.capability_domains import CapabilityDomain
from server.domain.agent.decision import ResolvedLocation

TimeMode = Literal["current", "historical", "forecast"]
InspectionAssociation = Literal[
    "feature",
    "location",
    "overlay",
    "non_spatial",
]


###############################################################################
class ViewportIntent(BaseModel):
    """Presentation hint for the map viewport selected by the harness."""

    model_config = ConfigDict(extra="forbid")

    scope: Literal[
        "preserve_current",
        "building",
        "street",
        "neighborhood",
        "district",
        "city",
        "region",
        "country",
        "auto",
    ] = "auto"
    tighten_relative_to_active: bool = False
    radius_hint_m: float | None = Field(default=None, gt=0.0)
    reason: str | None = None


GeospatialProviderAutomationSupport = Literal[
    "manual_only", "guided_playwright", "agent_assisted", "unsupported"
]
GeospatialProviderSignupFieldType = Literal["text", "email", "textarea", "select"]


###############################################################################
class CapabilityKind(str, Enum):
    BASEMAP = "basemap"
    RASTER_OVERLAY = "raster-overlay"
    VECTOR_OVERLAY = "vector-overlay"
    SEARCH_INDEX = "search-index"
    CAMERA_NETWORK = "camera-network"
    DATASET_INGESTION = "dataset-ingestion"
    ANALYSIS_TOOL = "analysis-tool"
    METADATA_ONLY = "metadata-only"


###############################################################################
class ThresholdFilter(BaseModel):
    """A numeric bound the provider accepts as a filter ("magnitude 5 or higher")."""

    model_config = ConfigDict(extra="forbid")

    filter: str = Field(min_length=1)
    bound: Literal["minimum", "maximum"]
    # Words users write for the filtered quantity.
    terms: list[str] = Field(min_length=1)


###############################################################################
class CapabilityExecutionContract(BaseModel):
    """Provider-neutral execution facts used by deterministic planning."""

    model_config = ConfigDict(extra="forbid")

    supported_operations: list[str] = Field(default_factory=lambda: list[str]())
    supported_scope_kinds: list[str] = Field(default_factory=lambda: list[str]())
    temporal_modes: list[str] = Field(default_factory=lambda: list[str]())
    temporal_windows: list[str] = Field(default_factory=lambda: list[str]())
    supported_aggregations: list[str] = Field(default_factory=lambda: list[str]())
    required_inputs: list[str] = Field(default_factory=lambda: list[str]())
    output_geometry_type: str | None = None
    render_support: Literal["vector", "raster", "metadata_only", "none"] = "none"
    # Result shape and quantitative eligibility; derived from render_support
    # and the legend when omitted (see normalized_execution_contract).
    result_kind: Literal["vector", "raster", "time_series", "metadata"] | None = None
    numeric_query: Literal["numeric", "legend_sampled", "render_only"] | None = None
    crs: str | None = None
    spatial_resolution: str | None = None
    temporal_coverage: str | None = None
    units: dict[str, str] = Field(default_factory=lambda: dict[str, str]())
    coverage: str | None = None
    # [west, south, east, north] where this source ranks above global equivalents.
    preferred_bbox: tuple[float, float, float, float] | None = None
    limitations: list[str] = Field(default_factory=lambda: list[str]())
    fallback_ids: list[str] = Field(default_factory=lambda: list[str]())
    threshold_filters: list[ThresholdFilter] = Field(
        default_factory=lambda: list[ThresholdFilter]()
    )
    # Metrics a capped query can be ordered by, largest first, for a ranking.
    rank_orderings: list[str] = Field(default_factory=lambda: list[str]())


###############################################################################
class ExecutionExtent(BaseModel):
    """Concrete, provider-facing extent lowered from semantic route scope.

    ``AgentSpatialScope`` remains the intent vocabulary.  This contract is the
    only representation allowed at the provider execution boundary, so a
    semantic value such as ``administrative_geometry`` cannot leak into a
    manifest or adapter that expects a bounded bbox/point/radius.
    """

    model_config = ConfigDict(extra="forbid")

    kind: Literal["point", "bbox", "radius", "viewport"]
    latitude: float | None = Field(default=None, ge=-90.0, le=90.0)
    longitude: float | None = Field(default=None, ge=-180.0, le=180.0)
    bbox: list[float] | None = Field(default=None, min_length=4, max_length=4)
    radius_m: float | None = Field(default=None, gt=0.0)
    provenance_scope_kind: str | None = None
    target_ref: str | None = None


###############################################################################
class ProviderAuthType(str, Enum):
    NONE = "none"
    API_KEY = "api-key"
    OAUTH = "oauth"
    TOKEN_HEADER = "token-header"
    PAID_OR_GATED = "paid-or-gated"


###############################################################################
class LayerHealthStatus(str, Enum):
    FUNCTIONAL = "functional"
    PARTIAL = "partial"
    BROKEN = "broken"
    DISABLED = "disabled"
    UNKNOWN = "unknown"


###############################################################################
class RenderingMode(str, Enum):
    XYZ = "xyz"
    WMTS = "wmts"
    WMS = "wms"
    GEOJSON = "geojson"
    VECTOR_TILE = "vector-tile"
    RASTER_TILE = "raster-tile"
    CLUSTERED_POINTS = "clustered-points"
    CHOROPLETH = "choropleth"
    CAMERA_POINTS = "camera-points"
    METADATA_ONLY = "metadata-only"


###############################################################################
class CommercialUse(str, Enum):
    ALLOWED = "allowed"
    RESTRICTED = "restricted"
    UNKNOWN = "unknown"


###############################################################################
class EmbeddingAllowed(str, Enum):
    YES = "yes"
    NO = "no"
    METADATA_ONLY = "metadata-only"
    UNKNOWN = "unknown"


###############################################################################
class CacheMode(str, Enum):
    NONE = "none"
    MEMORY = "memory"
    DISK = "disk"
    DATABASE = "database"
    PREPROCESSED = "preprocessed"


###############################################################################
class LicensePolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    url: str
    attribution_required: bool = Field(alias="attributionRequired")
    commercial_use: CommercialUse = Field(alias="commercialUse")
    embedding_allowed: EmbeddingAllowed = Field(alias="embeddingAllowed")


###############################################################################
class ProviderAuthPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: ProviderAuthType
    required: bool = False
    provider_key: str | None = Field(default=None, alias="providerKey")
    access_page_provider_id: str | None = Field(
        default=None, alias="accessPageProviderId"
    )


###############################################################################
class GeospatialLayersResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    basemaps: list[dict[str, Any]] = Field(
        default_factory=lambda: list[dict[str, Any]]()
    )
    overlays: list[dict[str, Any]] = Field(
        default_factory=lambda: list[dict[str, Any]]()
    )
    cameras: list[dict[str, Any]] = Field(
        default_factory=lambda: list[dict[str, Any]]()
    )
    transit: list[dict[str, Any]] = Field(
        default_factory=lambda: list[dict[str, Any]]()
    )


###############################################################################
class GeospatialProviderPayloadResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: str
    provider: str
    message: str | None = None
    payload: Any = None
    attribution: list[str] = Field(default_factory=lambda: list[str]())
    warnings: list[str] = Field(default_factory=lambda: list[str]())
    stale: bool = False
    result_status: str | None = None
    result_type: str | None = None
    fetched_at: str | None = None
    observation_time: str | None = None
    coverage: dict[str, Any] | None = None
    spatial_resolution: str | None = None
    units: dict[str, str] = Field(default_factory=lambda: dict[str, str]())
    source_url: str | None = None
    partial: bool = False
    error_code: str | None = None


###############################################################################
class GeospatialRasterSampleValue(BaseModel):
    model_config = ConfigDict(extra="forbid")

    value: float | None = None
    label: str
    units: str | None = None
    kind: Literal["continuous", "categorical"]
    matched_color: str


###############################################################################
class GeospatialRasterSampleResponse(BaseModel):
    """Legend value of a colour-mapped raster overlay at one coordinate.

    ``sample`` is null where the tile is transparent, shows a no-data colour,
    or shows no legend colour within tolerance.
    """

    model_config = ConfigDict(extra="forbid")

    capability_id: str
    lon: float
    lat: float
    z: int
    time: str | None = None
    legend_title: str | None = None
    units: str | None = None
    kind: Literal["continuous", "categorical"]
    sample: GeospatialRasterSampleValue | None = None


###############################################################################
class GeospatialLayerRenderDescriptor(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: str
    layer_id: str
    rendering_mode: str
    source_protocol: str
    url: str | None = None
    tile_url_template: str | None = None
    crs: str | None = None
    format: str | None = None
    style: str | None = None
    time: str | None = None
    default_time: str | None = None
    tile_matrix_set: str | None = None
    tile_size: int | None = None
    min_zoom: int | None = None
    max_zoom: int | None = None
    attribution: list[str] = Field(default_factory=lambda: list[str]())
    attribution_url: str | None = None
    warnings: list[str] = Field(default_factory=lambda: list[str]())


###############################################################################
class GeospatialProviderLayerDescriptor(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: str
    layer_id: str
    title: str
    abstract: str | None = None
    rendering_mode: str
    source_protocol: str
    data_format: str
    geometry_type: str
    queryable: bool = False
    crs: list[str] = Field(default_factory=lambda: list[str]())
    formats: list[str] = Field(default_factory=lambda: list[str]())
    styles: list[str] = Field(default_factory=lambda: list[str]())
    time_extent: str | None = None
    default_time: str | None = None
    tile_matrix_sets: list[str] = Field(default_factory=lambda: list[str]())
    render: GeospatialLayerRenderDescriptor | None = None
    attribution: list[str] = Field(default_factory=lambda: list[str]())
    warnings: list[str] = Field(default_factory=lambda: list[str]())


###############################################################################
class GeospatialProviderLayersResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: str
    layers: list[GeospatialProviderLayerDescriptor]
    warnings: list[str] = Field(default_factory=lambda: list[str]())


###############################################################################
class GeospatialCredentialStatusResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: str
    required: bool
    configured: bool


###############################################################################
class GeospatialProviderSignupField(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str
    label: str
    field_type: GeospatialProviderSignupFieldType = "text"
    required: bool = True
    sensitive: bool = False
    help_text: str | None = None


###############################################################################
class GeospatialProviderSignupAutomation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    support: GeospatialProviderAutomationSupport
    signup_url: str | None = None
    developer_portal_url: str | None = None
    docs_url: str | None = None
    required_fields: list[GeospatialProviderSignupField] = Field(
        default_factory=lambda: list[GeospatialProviderSignupField]()
    )
    user_action_notes: list[str] = Field(default_factory=lambda: list[str]())
    safety_notes: list[str] = Field(default_factory=lambda: list[str]())
    experimental: bool = True
    experimental_label: str = "Experimental guided setup"


###############################################################################
class GeospatialProviderAccountSetupResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider_id: str
    name: str
    requires_credentials: bool
    auth_mode: str
    docs_url: str | None = None
    configured: bool = False
    instructions: list[str] = Field(default_factory=lambda: list[str]())
    automation: GeospatialProviderSignupAutomation
    credential_storage_key: str
    credential_label: str
    key_format_hint: str | None = None
    validation_supported: bool = False


###############################################################################
class GeospatialProviderAccountSetupListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    providers: list[GeospatialProviderAccountSetupResponse] = Field(
        default_factory=lambda: list[GeospatialProviderAccountSetupResponse]()
    )


###############################################################################
class ProviderCredentialValidationResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider_id: str
    valid: bool
    status: Literal["valid", "invalid", "unsupported", "error"]
    message: str


###############################################################################
class LayerAuditIssue(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str
    manifest_id: str | None = None
    severity: str
    message: str


###############################################################################
class CapabilityImplementationStatus(BaseModel):
    model_config = ConfigDict(extra="forbid")

    capability_id: str
    provider_id: str
    schema_valid: bool = True
    runtime_registered: bool
    provider_fetch_implemented: bool
    normalizer_implemented: bool
    cache_implemented: bool
    api_endpoint_covered: bool
    client_renderer_covered: bool
    unit_tested: bool
    visual_tested: bool
    placeholder_statuses: list[str] = Field(default_factory=lambda: list[str]())


###############################################################################
class LayerAuditReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    manifest_count: int = 0
    error_count: int = 0
    warning_count: int = 0
    schema_coverage: dict[str, int] = Field(default_factory=lambda: dict[str, int]())
    provider_coverage: dict[str, int] = Field(default_factory=lambda: dict[str, int]())
    renderer_coverage: dict[str, int] = Field(default_factory=lambda: dict[str, int]())
    auth_coverage: dict[str, int] = Field(default_factory=lambda: dict[str, int]())
    source_doc_coverage: dict[str, int] = Field(
        default_factory=lambda: dict[str, int]()
    )
    issues: list[LayerAuditIssue] = Field(
        default_factory=lambda: list[LayerAuditIssue]()
    )
    implementation_statuses: list[CapabilityImplementationStatus] = Field(
        default_factory=lambda: list[CapabilityImplementationStatus]()
    )

    # -------------------------------------------------------------------------
    @property
    def ok(self) -> bool:
        return self.error_count == 0


###############################################################################
class AgenticUsePolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    default_enabled: bool = Field(alias="defaultEnabled")
    manual_toggle: bool = Field(alias="manualToggle")
    planner_hints: list[str] = Field(
        default_factory=lambda: list[str](), alias="plannerHints"
    )
    domains: list[CapabilityDomain] = Field(
        default_factory=lambda: list[CapabilityDomain]()
    )
    intent_tags: list[str] = Field(
        default_factory=lambda: list[str](), alias="intentTags"
    )
    dependencies: list[str] = Field(default_factory=lambda: list[str]())
    required_user_action: list[str] = Field(
        default_factory=lambda: list[str](), alias="requiredUserAction"
    )
    avoid_when: list[str] = Field(
        default_factory=lambda: list[str](), alias="avoidWhen"
    )


###############################################################################
class ReliabilityPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: LayerHealthStatus
    last_audited: str = Field(alias="lastAudited")
    known_limitations: list[str] = Field(
        default_factory=lambda: list[str](), alias="knownLimitations"
    )


###############################################################################
class CachePolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: CacheMode
    ttl_seconds: int = Field(ge=0, alias="ttlSeconds")
    stale_while_revalidate_seconds: int = Field(
        default=0, ge=0, alias="staleWhileRevalidateSeconds"
    )


###############################################################################
class NormalizationPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    geometry_path: str | None = Field(default=None, alias="geometryPath")
    id_path: str | None = Field(default=None, alias="idPath")
    timestamp_path: str | None = Field(default=None, alias="timestampPath")
    field_map: dict[str, str] = Field(
        default_factory=lambda: dict[str, str](), alias="fieldMap"
    )
    expected_geometry: str = Field(default="not-applicable", alias="expectedGeometry")


###############################################################################
class CapabilityManifestV2(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    name: str
    provider: str
    type: str
    description: str
    capabilities: list[str]
    coverage: str
    version: int
    last_modified: str = Field(alias="last_modified")
    capability_kind: CapabilityKind = Field(alias="capabilityKind")
    rendering_mode: RenderingMode = Field(alias="renderingMode")
    source_official_docs: list[str] = Field(alias="sourceOfficialDocs")
    license: LicensePolicy
    auth: ProviderAuthPolicy
    agentic_use: AgenticUsePolicy = Field(alias="agenticUse")
    reliability: ReliabilityPolicy
    cache_policy: CachePolicy = Field(alias="cachePolicy")
    normalization: NormalizationPolicy
    metadata: dict[str, Any] = Field(default_factory=lambda: dict[str, Any]())
    account_setup: dict[str, Any] = Field(default_factory=lambda: dict[str, Any]())
    storage: dict[str, Any] = Field(default_factory=lambda: dict[str, Any]())
    indexing: dict[str, Any] = Field(default_factory=lambda: dict[str, Any]())
    download: dict[str, Any] = Field(default_factory=lambda: dict[str, Any]())
    validation: dict[str, Any] = Field(default_factory=lambda: dict[str, Any]())
    execution_contract: CapabilityExecutionContract = Field(
        default_factory=CapabilityExecutionContract,
        alias="executionContract",
    )


###############################################################################
class CameraFeature(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    name: str
    provider: str
    camera_type: str
    latitude: float = Field(ge=-90.0, le=90.0)
    longitude: float = Field(ge=-180.0, le=180.0)
    last_update_time: datetime | None
    preview_image_url: str | None
    official_url: str
    embed_url: str | None
    embedding_allowed: bool
    stale: bool
    metadata: dict[str, Any] = Field(default_factory=lambda: dict[str, Any]())


###############################################################################
class PoiFeature(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    name: str | None = None
    category: str
    source: str
    latitude: float = Field(ge=-90.0, le=90.0)
    longitude: float = Field(ge=-180.0, le=180.0)
    address: str | None = None
    opening_hours: str | None = None
    website: str | None = None
    phone: str | None = None
    metadata: dict[str, Any] = Field(default_factory=lambda: dict[str, Any]())


###############################################################################
class ClientMapOverlayState(BaseModel):
    model_config = ConfigDict(extra="forbid")

    instance_id: str = Field(min_length=1, max_length=200)
    visible: bool
    opacity: float = Field(ge=0.0, le=1.0)


###############################################################################
class ClientMapView(BaseModel):
    """The map view the user sees when sending a request (client-reported)."""

    model_config = ConfigDict(extra="forbid")

    # [west, south, east, north] of the visible viewport.
    bounds: list[float] = Field(min_length=4, max_length=4)
    center: list[float] = Field(min_length=2, max_length=2)
    zoom: float = Field(ge=0.0, le=24.0)
    basemap_id: str | None = Field(default=None, max_length=120)
    overlays: list[ClientMapOverlayState] = Field(
        default_factory=lambda: list[ClientMapOverlayState](), max_length=32
    )

    # -------------------------------------------------------------------------
    @model_validator(mode="after")
    def validate_extent(self) -> "ClientMapView":
        west, south, east, north = self.bounds
        longitude, latitude = self.center
        if not (-180.0 <= west < east <= 180.0 and -90.0 <= south < north <= 90.0):
            raise ValueError(
                "bounds must be an ordered [west, south, east, north] box."
            )
        if not (-180.0 <= longitude <= 180.0 and -90.0 <= latitude <= 90.0):
            raise ValueError("center must be a valid [longitude, latitude] point.")
        return self


###############################################################################
class ViewportPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    center_latitude: float = Field(..., ge=-90.0, le=90.0)
    center_longitude: float = Field(..., ge=-180.0, le=180.0)
    radius_m: float = Field(default=2500.0, gt=0)
    bbox: list[float] | None = None


###############################################################################
class PresentationPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    emphasize_overlays: bool = False
    high_contrast: bool = False
    show_legend: bool = True


###############################################################################
class ProviderLayerSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider_id: str
    layer_id: str
    time: str | None = None
    style: str | None = None
    format: str | None = None
    render: dict[str, object] | None = None


###############################################################################
class InspectionField(BaseModel):
    """A bounded, allowlisted scalar exposed by the map inspection UI."""

    model_config = ConfigDict(extra="forbid")

    key: str
    label: str
    value: str | int | float | bool | None
    unit: str | None = None
    category: str = "general"
    source_url: str | None = None
    order: int = 0


###############################################################################
class MapInspection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    inspection_id: str
    title: str
    association: InspectionAssociation
    provider: str | None = None
    feature_id: str | None = None
    fields: list[InspectionField] = Field(
        default_factory=lambda: list[InspectionField]()
    )
    source_url: str | None = None
    freshness: str | None = None
    stale: bool = False
    warnings: list[str] = Field(default_factory=lambda: list[str]())
    geometry: dict[str, Any] | None = None


###############################################################################
class OverlayInstance(BaseModel):
    """Stable capability instance rendered on a map at one scoped location."""

    model_config = ConfigDict(extra="forbid")

    instance_id: str
    capability_id: str
    label: str
    provider: str
    overlay_type: str
    rendering_mode: str
    scope_key: str = "global"
    scope: dict[str, Any] = Field(default_factory=lambda: dict[str, Any]())
    resolved_location: ResolvedLocation | None = None
    viewport: dict[str, Any] | None = None
    visible: bool = True
    opacity: float = Field(default=1.0, ge=0.0, le=1.0)
    render_variant: dict[str, str | None] = Field(
        default_factory=lambda: dict[str, str | None]()
    )
    descriptor: dict[str, Any] = Field(default_factory=lambda: dict[str, Any]())
    inspections: list[MapInspection] = Field(
        default_factory=lambda: list[MapInspection]()
    )


###############################################################################
class OverlayCollectionState(BaseModel):
    model_config = ConfigDict(extra="forbid")

    collection_id: str = "active-map"
    revision: int = Field(default=0, ge=0)
    instances: list[OverlayInstance] = Field(
        default_factory=lambda: list[OverlayInstance]()
    )


###############################################################################
class OverlayMutationResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    collection_id: str = "active-map"
    revision: int
    added_instance_ids: list[str] = Field(default_factory=lambda: list[str]())
    removed_instance_ids: list[str] = Field(default_factory=lambda: list[str]())
    updated_instance_ids: list[str] = Field(default_factory=lambda: list[str]())
    unmatched_selectors: list[str] = Field(default_factory=lambda: list[str]())
    ambiguous_selectors: list[str] = Field(default_factory=lambda: list[str]())
    clarification: str | None = None


###############################################################################
class LocationSearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    resolved_location: ResolvedLocation
    action_id: str
    time_mode: TimeMode = "current"
    start_time_iso: str | None = None
    end_time_iso: str | None = None
    analysis_radius_m: float | None = Field(default=None, gt=0)
    # Canonical execution evidence.  ``viewport`` remains the display extent;
    # these fields identify the requested analysis scope and target so provider
    # adapters and completion checks cannot infer them from a stale viewport.
    analysis_scope: str | None = None
    analysis_bbox: list[float] | None = None
    target_id: str | None = None
    basemap_id: str
    overlay_ids: list[str] = Field(default_factory=lambda: list[str]())
    provider_layer_selections: list[ProviderLayerSelection] = Field(
        default_factory=lambda: list[ProviderLayerSelection]()
    )
    viewport: ViewportPolicy
    presentation: PresentationPolicy = Field(default_factory=PresentationPolicy)
    viewport_intent: ViewportIntent | None = None
    poi_categories: list[str] = Field(default_factory=lambda: list[str]())


###############################################################################
class MapSession(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session_id: str
    resolved_location: ResolvedLocation
    basemap_id: str
    viewport: ViewportPolicy
    generated_at: datetime = Field(default_factory=utc_now)
    payload: dict[str, object] = Field(default_factory=lambda: dict[str, object]())
    center: dict[str, float | None] | None = None
    bounds: list[float] | None = None
    basemap: dict[str, object] | None = None
    compliance_warnings: list[str] = Field(default_factory=lambda: list[str]())
    overlay_collection: OverlayCollectionState


###############################################################################
class GeospatialCatalogResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    capabilities: list[dict[str, object]] = Field(
        default_factory=lambda: list[dict[str, object]]()
    )
    providers: list[dict[str, object]] = Field(
        default_factory=lambda: list[dict[str, object]]()
    )
    basemaps: list[dict[str, object]] = Field(
        default_factory=lambda: list[dict[str, object]]()
    )
    overlays: list[dict[str, object]] = Field(
        default_factory=lambda: list[dict[str, object]]()
    )
    cameras: list[dict[str, object]] = Field(
        default_factory=lambda: list[dict[str, object]]()
    )
    transit: list[dict[str, object]] = Field(
        default_factory=lambda: list[dict[str, object]]()
    )
    tools: list[dict[str, object]] = Field(
        default_factory=lambda: list[dict[str, object]]()
    )
