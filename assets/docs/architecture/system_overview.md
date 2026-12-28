# System Overview

Last updated: 2026-12-16

## Scope

This branch describes the implemented system across `app/` and `settings/`.

## Application Shape

AEGIS Geospatial View is a two-tier application:

- Frontend: Angular 22 standalone SPA in `app/client/src`
- Backend: FastAPI application in `app/server`

The backend exposes `/api` routes for conversations and runs, chat models and
settings, geospatial capabilities, and application settings. The frontend consumes those routes and
renders the chat-and-map workspace. Chat turns start and stream through the
versioned WebSocket at `/api/conversations/{conversation_id}/realtime`; run
state can also be read by run ID. Durable run events
are replayed by sequence after reconnect.

## Runtime Composition

```mermaid
flowchart TD
    A[app_lifespan] --> G[GeospatialRuntime]
    G --> C[CapabilityRegistry]
    G --> P[ProviderRegistry]
    G --> R[RuntimeRegistry]
    G --> K[CredentialResolver]
    G --> X[GeospatialApiService]
    A --> H[ChatRuntime]
    H -->|shared| G
    X --> K
```

The composition root builds one shared geospatial runtime per process. Chat,
provider discovery, and rendering receive the same capability registry,
provider registry, runtime registry, API service, and database-backed
credential resolver.

## Entry Points

- Backend import/runtime entry: `app/server/app.py`
- Backend ASGI app object: `create_app()`
- Frontend bootstrap: `app/client/src/main.ts`
- Frontend root component: `app/client/src/app/app.component.ts`
- Frontend routes: `app/client/src/app/app.routes.ts`
- Windows application launch wrapper: start_on_windows.bat; setup and maintenance menu: setup_and_maintenance.ps1

## Backend Startup Behavior

`app_lifespan` composes the server runtime and:

- synchronizes the relational schema and seeds required local data
- loads typed application runtime settings
- builds one shared geospatial runtime, including its validated catalog snapshot
- composes the chat runtime
- validates persisted model settings, canonical provider and credential fields,
  and credential decryptability without requesting live model metadata
- runs capability validation against the shared geospatial catalog snapshot

The composition root also wires the durable conversation/run lifecycle,
steering, and event replay. A runtime dependency is not constructed ad hoc
inside a request handler.

`create_app()` mounts API routers under `/api`, serves the built SPA when `app/client/dist/browser/index.html` exists, and otherwise redirects `/` to `/docs`.

## External Integrations

Implemented service integrations include:

- OpenStreetMap and Nominatim
- Wikipedia page titles, for place names the geocoder does not know
- Overpass
- Overture Maps, OpenAddresses, OurAirports, Natural Earth, and local open-data snapshots
- NASA GIBS
- NASA FIRMS, NOAA, USGS, EMSC, GDACS, FEMA, Census, Eurostat, EEA, and ESA
- geoBoundaries, JRC Global Surface Water, and ArcGIS REST
- GBIF, SoilGrids, Wikidata, and OpenTripMap
- OpenAQ
- Open-Meteo
- PVGIS
- RainViewer
- TomTom
- OpenChargeMap
- OpenFreeMap and other public basemap styles
- GTFS, GTFS-Realtime, and Mobility Database feed catalogs
- Windy Webcams and configured local camera networks
- Ollama
- OpenAI-compatible providers
- Google-compatible providers
- DeepSeek and OpenCode Zen/OpenCode Go
