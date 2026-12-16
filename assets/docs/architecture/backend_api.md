# Backend API

Last updated: 2026-12-16

## Mounting

All routers are mounted with `/api` prefix in `app/server/app.py`.

`GET /api/health` returns `{"status": "ok"}` for launcher readiness checks.
It is intentionally excluded from the generated OpenAPI schema.

## Geospatial Routes

Defined in `app/server/api/geospatial.py`:

- `GET /api/geospatial/capabilities`
  Returns `GeospatialCatalogResponse`.
- `GET /api/geospatial/tiles/{capability_id}/{z}/{x}/{y}.png`
  Proxies manifest-backed raster tiles. An optional `time` query selects the
  frame of a dated layer.
- `GET /api/geospatial/sample/{capability_id}?lon&lat&z&time`
  Returns `GeospatialRasterSampleResponse`: the `metadata.legend` entry whose
  colour is nearest to the proxied tile pixel at the coordinate (zoom clamped
  to the layer's `max_zoom`). `sample` is null for transparent, no-data, or
  out-of-tolerance pixels. A layer without a legend returns `422`; one not
  served through the tile proxy returns `404`. Sampled tiles are kept in a
  small bounded in-process LRU.
- `GET /api/geospatial/proxy/tomtom/{kind}/{z}/{x}/{y}.png`
  Proxies TomTom tiles.
- `GET /api/geospatial/providers/account-setup`
  Returns provider account-setup metadata.
- `POST /api/geospatial/render-captures`
  Stores a browser map screenshot for vision inspection of a run.

Capability availability and provider execution use the same
`GeospatialCredentialResolver`. It reads the active encrypted SQLite credential,
decrypts and validates it, and reports a saved but undecryptable credential as
unconfigured or as a structured credential-resolution error. There is no
environment-variable fallback.

## Chat And Model Routes

Defined in `app/server/api/chat.py`:

- `GET /api/chat/models`
  Returns available cloud and local models.
  Optional query: `provider=deepseek`, `provider=opencode`, or
  `provider=opencode-go` fetches the selected live catalog using the saved
  provider API key. The response includes per-source `ok`, reachability, error,
  and model-count status; a provider catalog failure is not converted into a
  usable empty catalog. `reachable` means catalogue transport success only;
  it is not inference or structured-output proof. Tool-calling readiness uses
  the model capability field. Settings sends no test inference; missing
  capability metadata remains unverified.
- `GET /api/chat/settings`
  Reads persisted settings.
- `PATCH /api/chat/settings`
  Updates settings and credentials.
- `POST /api/chat/attachments`
  Uploads an image for a conversation's next message.
- `POST /api/chat/models/ollama/refresh`
  Refreshes local Ollama models.
- `POST /api/chat/models/ollama/pull`
  Pulls an Ollama model.
- `GET /api/chat/models/ollama/health`
  Checks Ollama availability.

### Chat Turn Response

Chat turns run over the `/api/conversations/{conversation_id}/realtime`
WebSocket. A finished run carries a `ChatTurnResponse`.

High-level fields:

- `request_id`
- `conversation_id`
- `assistant_message`
- `operation`
- `tool_payload`
- `map_session`
- `memory_snapshot`
- `context_usage`
- `execution_trace`
- `route`
- `goal`
- `completion_contract`
- `conversation_state`

`map_session.overlay_collection` is the required, revisioned authoritative
overlay collection. Its `instances` contain the render descriptor, stable
capability/scope/variant identity, visibility, and opacity. Render-entry arrays and separate overlay-ID projections are not
part of the map-session wire contract; clients derive those views from the
collection. The native `apply_map_plan` tool describes deterministic
add/remove/keep-only/show/hide/update operations against the revisioned
collection and returns the resulting map candidate. Browser render
acknowledgement is the only promotion path for a realtime map run.

Feature details are not part of the wire contract: the client builds them from
feature properties and must not expose credentials or unsafe links.

`operation` is the stable frontend-facing summary of verified backend outcome.

Supported `operation.kind` values:

- `map_session`
- `direct_answer`
- `capability_catalog`
- `clarification`
- `rejection`
- `error`

Supported `operation.status` values:

- `success`
- `partial`
- `pending`
- `failed`

A run can also be read over HTTP:

- `GET /api/conversations/{conversation_id}/runs/{run_id}`
  Returns the typed `AgentRunSnapshot`. For a terminal run, `response` contains
  the serialized `ChatTurnResponse`. The snapshot remains the source of truth when realtime events
  arrive out of order or a websocket reconnects.

Dynamic model catalog requests return `400` for an unsupported provider and `502` when the upstream catalog
cannot be loaded. Provider request failures are normalized into safe provider,
stage, code, HTTP-status, and retryability metadata without exposing response
bodies or credentials.

Native runs start at the configured initial deadline and promote once to
the simple or complex profile after route validation. Traces contain bounded
stage observations, model/tool/transition counters, context usage, recovery,
and terminal reasons; prompts, credentials, and provider payloads are
excluded.

### Intentional limitation contract

- Antimeridian handling remains provider-dependent.
- Point or metadata-only weather sampling cannot claim an area overlay.
- Flood comparisons require verified comparable measures, units, and time
  windows; otherwise the existing clarification operation asks for separate
  layers or a comparable data contract.
- FIRMS and other provider credential failures remain structured limitations;
  provider fallback is not implied.
- Valid empty results are distinct from unavailable providers and produce an
  explicit no-results state.
- Browser acknowledgment is client-reported rendering evidence; backend
  semantic validation remains authoritative.

Native tool execution, evidence persistence, progress events, and final
response construction are owned by `NativeAgentOrchestrator`, `AgentLoop`,
and the typed tool registry/executor.

## Application Settings Routes

Defined in `app/server/api/settings.py`:

- `GET /api/settings/runtime` and `PATCH /api/settings/runtime`
  Read and update the typed runtime-settings blocks.
- `GET /api/settings/database` and `PUT /api/settings/database`
  Read and switch the active SQLite database.
- `POST /api/settings/database/test`
  Checks a candidate database file without activating it.

## Conversation Run Routes

Defined in `app/server/api/conversations.py`:

- `POST /api/conversations`
  Creates a durable conversation shell.
- `GET /api/conversations`
  Lists conversations with their latest run. Optional `query`, `limit`
  (1-50, default 20), and `cursor`.
- `GET /api/conversations/{conversation_id}`
  Returns the public conversation snapshot.
- `GET /api/conversations/{conversation_id}/runs/{run_id}/trace`
  Returns a paged run trace (`after_sequence`, `cursor`, `limit` up to 200,
  `run_version`, `include_internal`).
- `GET /api/conversations/{conversation_id}/realtime` (WebSocket)
  Opens the interactive `aegis.realtime.v1` protocol. The client sends
  `session.resume`, `run.start`, `run.steer`, and `run.cancel` envelopes; the
  server returns acknowledgements and ordered durable `run.event` envelopes.
  `client_request_id` and `client_mutation_id` make retries idempotent.
- `GET /api/realtime/metrics`
  Loopback-only JSON counters for active sockets, protocol errors, delivered
  events, and command latency. It is intentionally process-local in the
  supported single-replica deployment.

The v1 run stream emits concise user-visible events only: progress labels,
assistant text completion, request updates from steering, terminal errors,
completion, cancellation, and clarification-needed. Internal diagnostics can be
persisted with internal visibility and are not replayed on the normal user
stream.

Clarifications use the terminal `clarification_needed` event and may carry a
partial map session plus a visualization delta.
