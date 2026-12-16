# Frontend Architecture

Last updated: 2026-12-16

## Route-Level Pages

- `GeospatialPageComponent` at `/`
  Main chat and map workspace.
- `CapabilitiesPageComponent` at `/geodata`
  Manifest-backed geodata catalog with text search and a category filter.
- `SettingsPageComponent` at `/settings`
  Persistent left navigation for Models, Model Providers, Geospatial Access,
  Application, Map & Search, Data Sources, Agent Runtime, and Database. The public query
  contract remains `tab=<section-id>` for deep links; omitted or invalid values
  resolve to `models`.

## Core Frontend Boundaries

- API client request execution: `app/client/src/app/core/api.ts`
- API response normalization and parsing: `app/client/src/app/core/api-parsers.ts`
- Realtime envelope, run-event, and terminal-payload parsing: `core/realtime-parsers.ts`
- Persisted app/view state: `core/app-state.ts` and store service
- Shared runtime guards: `core/type-guards.ts`
- Shared contracts: `core/types.ts`
- Error presentation: `core/user-facing-error.service.ts`
- Model selection and model list utilities: `core/model-selection.ts`
- Dynamic-provider narrowing and model-library merging: `core/model-library.ts`
- Selected agent readiness checks: `core/agent-readiness.service.ts`
- Credential provider types: `core/chat-settings-update.ts`
- Runtime settings API and typed response parsing: `core/api.ts`,
  `core/api-parsers.ts`, and `core/types.ts`
- Map rendering surface: `components/map-preview.component.*` and `components/map-preview-rendering.ts`
- Map feature details: clicking a feature opens the keyboard-dismissible details
  panel in `components/map-preview.component.*`. `components/map-feature-details.ts`
  builds it in the browser from the clicked feature's own properties (including
  the JSON `metadata` property): readable labels, units from provider metadata,
  formatted times and one http(s) source link. The server sends no separate
  details. Clicking a point cluster zooms into it.

## Agent Run Interaction

`GeospatialPageComponent` uses the conversations API for agent chat. The first message creates a conversation if needed, opens the versioned realtime WebSocket, and sends an idempotent `run.start` command. Additional composer submissions while the run is active are sent as `run.steer` updates and rendered as compact refinements rather than independent tasks.

`RealtimeService` owns the socket lifecycle, subprotocol negotiation, heartbeat,
stale-connection detection, full-jitter exponential backoff, and command replay.
`core/realtime-parsers.ts` validates the wire envelope, run-event discriminator,
sequence/version fields, visibility, and JSON payload boundary before the page
receives a message. The page persists the last durable event sequence and
ignores duplicate event IDs so reconnect replay can be applied without
duplicating assistant or progress output.

Clarification runs terminate with `clarification_needed`. The event may include a
partial validated map update, allowing a basemap or layer correction before the
user answers. Matching assistant/error messages are deduplicated.

When the stored `pending_clarification` is `active` with 2-5 `options`, no run
is active, and its question is the last normal transcript message, the page shows
`clarification-popover.component` above the composer. Visibility is derived from
that state, so a new user message, a completion, or a chat reset hides it. A
clicked option starts a normal run with the option text as the user message.

The agent is presented as continuously ready for the chat session. Per-run
progress begins with request understanding and is separate from the persistent
availability state.

Run events are applied by type: progress labels update one transient status row
at the bottom of the chat transcript until assistant response text begins,
assistant completion updates the transcript, clarification-needed preserves any
partial map update, and completed payloads apply normalized operation, task,
memory, visualization, and context-revision state together. The status row is
derived from active run state and is not persisted as a conversation message.
Invalid optional terminal fields are ignored rather than replacing the last
valid value.
Replayed event IDs are ignored after reconnect.

Assistant message strings are rendered as GitHub-style Markdown through the
shared chat-message component and Angular HTML sanitization. User messages
remain escaped plain text.

## Map Rendering

`MapPreviewComponent` renders only normalized `MapSession` payloads through MapLibre. It does not render embedded HTML map payloads. Raster overlays should prefer `overlay.render` descriptors from the backend, including WMS/WMTS time, format, CRS, style, and tile matrix metadata.

The map preview host and its internal frame are explicit full-size layout surfaces. A `ResizeObserver` resizes MapLibre after grid, sidebar, or viewport changes so the rendered canvas remains aligned with the available canvas.

The backend `overlay_collection.instances` is authoritative for overlay
identity, descriptors, and revisions. The component derives its
render entries from those instances, uses stable instance IDs for
visibility/opacity state, and drops stale presentation entries when instances
disappear. Feature-backed layers bind click listeners only for the current map
instance; listeners are removed when the map or overlay set changes, and only
the topmost layer under the pointer opens its details. The panel closes when its
layer leaves the map. Safe text nodes, bounded scalar fields, http(s)-only links,
credential-like keys left out, focus handoff, and Escape dismissal protect the
details UI.

Basemap changes are prepared in candidate containers. A generation token and
destroyed guard dispose pending candidates and ignore late load/error or queued
callbacks, preserving the active last-known-good map when a replacement fails.

Provider-native layer discovery is rendered through the same normalized overlay
descriptor path as curated catalog capabilities. The frontend does not assemble
provider-specific WMS/WMTS requests or treat provider errors as successful map
layers.

## Component Patterns

Reusable component examples include:

- `map-preview.component.*`
- `chat-message.component.*`
- `settings-modal-shell.component.*`
- `settings-api-key-field.component.*`
- `settings-warning-banner.component.ts` (attribute selector on the existing
  `<section>` host so settings warning markup and CSS remain stable)
- `selected-model-summary.component.*`
- `capability-status-list.component.*`

Settings uses card-level model selection for one selected agent model.
The single Settings page shell owns the authoritative model response and the
typed runtime-settings draft. Credential updates reuse the existing encrypted
repository; runtime blocks use `/api/settings/runtime` and are persisted by
SQLite. Child sections do not create a second settings store.

The Search workspace keeps context usage in a separate compact progress row
below the composer. The chat transcript contains user and assistant
conversation messages plus one transient user-facing run status while no
assistant response text is visible. Tool progress details, run failures,
retries, trace events, and other operational diagnostics are presented outside
the transcript.

A compact full-width workspace footer spans the chat and map panes and exposes
Agent model, Satellite, and Optional Keys. The Tool activity control lives in
the chat panel header because it is bound to the current session. It opens
bounded execution details for the active or latest run,
including sanitized task, tool, timing, error-summary, and trace information.
Raw provider payloads and model reasoning are not rendered there. Optional Keys
opens `/settings?tab=geospatial-access` and Agent model opens `/settings`.

The map has no header row: a location chip overlays the canvas, and History,
Alerts, Map tools, Layers, and Hide/Show map sit in the workspace toolbar rail.
The composer owns the run's Stop control.

## Routing Rule

Unknown routes redirect to the workspace route.
